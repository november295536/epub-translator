"""GitHub Copilot backend through the Copilot Python SDK (`microsoft-copilot-sdk`).

The SDK drives a Copilot runtime over JSON-RPC. The runtime is the installed
`copilot` program (found on PATH), started by the SDK as a child process
over stdio; the SDK's own runtime is never downloaded. One SDK client per
Python process (`_Runtime`): its event loop runs in a daemon thread, it is
started on the first call and stopped at interpreter exit. Before every call
`client.start()` runs, which does nothing while the runtime is connected and
starts a new runtime when the last one died.

One request is one fresh session: SYSTEM_PROMPT replaces the system message,
no tools, built-in MCP servers, skills or custom instructions; the reply is
the final assistant message, the usage the session's `assistant.usage`
events. Every session is deleted after its request (`client.delete_session`
removes `~/.copilot/session-state/<id>/`, which holds the prompt and reply).

Timeout and cancel: `send_and_wait`'s own timeout does not stop the turn (it
keeps running and is billed), so a call that times out or is cancelled
aborts the session's turn (`session.abort()`), waits briefly for the session
to go idle, then deletes it. `complete` returns at once and sets the turn's
stop event; the turn is never cancelled from outside, so this cleanup always
runs to its end on the event loop. At interpreter exit the turns still
running are stopped and waited for before the client is stopped.

Authentication: the Copilot CLI's logged-in account (mode `coding-agent`,
default COPILOT_HOME). Mode `empty` or another COPILOT_HOME silently use a
different token (the GitHub CLI's), so neither is set. A runtime that reports
no authenticated user raises AuthError.

Error messages as observed with SDK 2.0.1 and Copilot CLI 1.0.114
(plan/03-acceptance-log.md, Phase 12): an unknown model (`Model "x" is not
available.`) and a refused effort (`Model 'x' does not support reasoning
effort configuration`, `Reasoning effort 'x' is not supported for model
'y'`) are JSON-RPC errors before any model call; a runtime that died fails
the call in flight with ProcessExitedError. Rate limits, expired logins and
refusals were not observed: see the patterns in copilot_models.py. Only error
messages are searched, never a reply, so a translation that mentions a rate
limit is never taken for one.
"""

from __future__ import annotations

import asyncio
import atexit
import base64
import concurrent.futures
import dataclasses
# Imported now so that its exit hook (which shuts the executors down) is
# registered before this module's, and so runs after it
import concurrent.futures.thread  # noqa: F401
import logging
import shutil
import tempfile
import threading
import time
import uuid
from typing import List, Optional

from src.llm.base import (
    AuthError, BackendUnavailableError, CallTimeoutError, CancelledError, Capabilities, LLMError, LLMRequest,
    LLMResponse, ModelInfo, RateLimitError, RefusalError, TransientError, Usage,
)
from src.llm.cli import ERROR_CHARS, POLL_SECONDS, SYSTEM_PROMPT, flatten_prompt
from src.llm.copilot_models import (
    _AUTH_PATTERN, _EFFORT_REJECTED_PATTERN, _RATE_LIMIT_PATTERN, _REFUSAL_PATTERN,
    _UNAVAILABLE_PATTERN, AUTH_HINT, DEFAULT_MODEL, EFFORT_REJECTED_MESSAGE, MODELS, redact,
)

# Bound on the abort and the wait for the session to go idle; it is then
# deleted anyway
ABORT_WAIT_SECONDS = 5
# Bound on the delete, and at exit on the graceful stop and then on the
# forced one: a runtime that no longer answers cannot hold them forever.
# At exit the turns get ABORT_WAIT_SECONDS + CLEANUP_SECONDS (one cleanup),
# so the whole shutdown takes at most ABORT_WAIT_SECONDS + 3 * CLEANUP_SECONDS
CLEANUP_SECONDS = 10

# The built-in MCP servers of the coding-agent mode (as listed by the
# session's `session.mcp_servers_loaded` event), not started
BUILTIN_MCP_SERVERS = ['github-mcp-server', 'githubiq']

MISSING_SDK_MESSAGE = ('找不到 Copilot SDK（Python 套件 microsoft-copilot-sdk），'
                       '請在專案的虛擬環境執行 pip install -r requirements.txt')
MISSING_CLI_MESSAGE = ('找不到 copilot 程式：Copilot SDK 以已安裝的 GitHub Copilot CLI 作為執行環境，'
                       '請先安裝 Copilot CLI 並執行 copilot login')
# The image types sent (PNG measured: scripts/verify/pdf_image_check.py), by
# the file extension of their display name, and the size of one image at most
IMAGE_TYPES = {'image/png': 'png', 'image/jpeg': 'jpeg'}
IMAGE_MAX_BYTES = 10 * 1024 * 1024
IMAGES_REFUSED_MESSAGE = '此模型不接受圖片輸入（或未經測試），請改選模型'
NOT_LOGGED_IN_MESSAGE = f'Copilot SDK 沒有已登入的帳號，{AUTH_HINT}'

# The SDK logs failures it also raises (with tracebacks) and the runtime's
# stderr as warnings; the errors this backend raises carry what matters
logging.getLogger('copilot').setLevel(logging.ERROR)
logger = logging.getLogger(__name__)


def _new_client():
    """A new SDK client on the installed `copilot` program. The only place
    that creates one (tests replace it)."""
    try:
        from copilot import CopilotClient, RuntimeConnection
    except ImportError:
        raise BackendUnavailableError(MISSING_SDK_MESSAGE)
    path = shutil.which('copilot')
    if path is None:
        raise BackendUnavailableError(MISSING_CLI_MESSAGE)
    # A neutral working directory, as for the CLI backends
    return CopilotClient(mode='coding-agent', runtime=RuntimeConnection.for_spawned_stdio(
        path=path, working_directory=tempfile.gettempdir()))


def session_options(request: LLMRequest) -> dict:
    """The keyword arguments of `create_session` for one request."""
    options = dict(
        model=request.model,
        system_message={'mode': 'replace', 'content': SYSTEM_PROMPT},
        tools={'available_tools': []},
        instructions={'skip_custom_instructions': True},
        mcp={'disabled_servers': list(BUILTIN_MCP_SERVERS)},
        skills={'enabled': False},
        enable_config_discovery=False,
        # The cross-session store (`~/.copilot/session-store.db`) would index
        # the prompt and reply outside the session folder
        state={'infinite_sessions': {'enabled': False}, 'enable_cross_session_store': False},
        github={'telemetry_enabled': False},
        working_directory=tempfile.gettempdir(),
    )
    if request.effort:
        options['inference'] = {'reasoning_effort': request.effort}
    return options


def _mime_type(image) -> str:
    """The image's MIME type, normalised (no parameters, lower case);
    ValueError (a caller's mistake: no call could take it) for an empty
    image, one over IMAGE_MAX_BYTES or a type outside IMAGE_TYPES."""
    mime = image.mime_type.split(';')[0].strip().lower()
    if not image.data or len(image.data) > IMAGE_MAX_BYTES or mime not in IMAGE_TYPES:
        raise ValueError(f'not an image this backend sends: {len(image.data)} bytes of '
                         f'{image.mime_type!r} (PNG or JPEG, 1 byte to {IMAGE_MAX_BYTES} bytes)')
    return mime


def _attachments(request: LLMRequest) -> dict:
    """The `attachments` argument of `send_and_wait` for the request's
    images (inline base64 blobs); none without images. ValueError for an
    image `_mime_type` refuses."""
    if not request.images:
        return {}
    types = [_mime_type(image) for image in request.images]
    return {'attachments': [
        {'type': 'blob', 'data': base64.b64encode(image.data).decode('ascii'),
         'mimeType': mime, 'displayName': f"page-{n}.{IMAGE_TYPES[mime]}"}
        for n, (image, mime) in enumerate(zip(request.images, types), 1)]}


def _error(error: Exception, messages: List[str]) -> LLMError:
    """The LLMError a failed call represents; `messages` are the session's
    `session.error` messages."""
    if isinstance(error, LLMError):
        return error
    # Matched in full, shown truncated
    full = redact(' | '.join([str(error)] + messages))
    joined = full[:ERROR_CHARS]
    if isinstance(error, TimeoutError):
        return CallTimeoutError(f'copilot SDK timed out: {joined}')
    if type(error).__name__ == 'ProcessExitedError':
        # The runtime exited (its message can quote its stderr): never a pattern
        return TransientError(f'copilot SDK: {joined}')
    # (pattern, the error it means), the first match wins
    patterns = ((_RATE_LIMIT_PATTERN, lambda: RateLimitError(f'copilot SDK: {joined}')),
                (_AUTH_PATTERN, lambda: AuthError(f'Copilot SDK 認證失敗，{AUTH_HINT}：{joined}')),
                (_EFFORT_REJECTED_PATTERN,
                 lambda: BackendUnavailableError(f'{EFFORT_REJECTED_MESSAGE}：{joined}')),
                (_UNAVAILABLE_PATTERN, lambda: BackendUnavailableError(f'copilot SDK: {joined}')),
                (_REFUSAL_PATTERN, lambda: RefusalError(f'copilot SDK: {joined}')))
    for pattern, make in patterns:
        if pattern.search(full):
            return make()
    # Anything else, also a connection that went away (EOF, "not connected")
    return TransientError(f'copilot SDK: {joined}')


class _Runtime:
    """The SDK client of this process and the event loop it runs on (a
    daemon thread), both created on first use. Everything that touches the
    client runs on that loop."""

    def __init__(self):
        self._guard = threading.Lock()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._client = None
        self._authenticated = False
        self._closed = False
        self._turns = {}  # future of each turn not yet finished -> its stop event

    def submit(self, coro, stop: asyncio.Event):
        """Run the turn `coro` on the loop; a concurrent.futures.Future.
        `stop` tells it to abort (`stop_turn`)."""
        with self._guard:
            if self._closed:
                coro.close()
                raise CancelledError('shutting down')
            if self._loop is None:
                self._loop = asyncio.new_event_loop()
                self._thread = threading.Thread(target=self._loop.run_forever,
                                                name='copilot-sdk', daemon=True)
                self._thread.start()
                # Before concurrent.futures shuts its executors down at
                # interpreter exit (the SDK's stop runs on them; atexit hooks
                # run later, too late); threading's exit hooks run in reverse
                threading._register_atexit(self.close)
            future = asyncio.run_coroutine_threadsafe(coro, self._loop)
            self._turns[future] = stop
        future.add_done_callback(self._finished)
        return future

    def _finished(self, future) -> None:
        with self._guard:
            self._turns.pop(future, None)

    def stop_turn(self, stop: asyncio.Event) -> None:
        """Tell a turn to abort (it then deletes its session itself)."""
        self._loop.call_soon_threadsafe(stop.set)

    async def client(self):
        """The started client (on the loop): a new runtime when the last one
        died; AuthError when it has no logged-in account. Refused once
        closed, so a turn that was waiting cannot start a runtime after it."""
        if self._closed:
            raise CancelledError('shutting down')
        if self._client is None:
            self._client = _new_client()
        client = self._client
        try:
            await client.start()
            if not self._authenticated:
                status = await client.get_auth_status()
                if not status.is_authenticated:
                    raise AuthError(NOT_LOGGED_IN_MESSAGE)
                self._authenticated = True
        except LLMError:
            raise
        except Exception as e:
            raise BackendUnavailableError(
                f'無法啟動 Copilot SDK 的執行環境（copilot）：{redact(str(e))[:ERROR_CHARS]}')
        return client

    def close(self) -> None:
        """At interpreter exit: let no call start, stop the turns still
        running and wait (bounded) until they deleted their sessions, then
        stop the client (and so its runtime). Once only."""
        with self._guard:
            if self._closed:
                return
            self._closed = True
            loop, turns = self._loop, dict(self._turns)
        if loop is None or loop.is_closed():
            return
        for stop in turns.values():
            self.stop_turn(stop)
        concurrent.futures.wait(turns, timeout=ABORT_WAIT_SECONDS + CLEANUP_SECONDS)
        client = self._client  # read now: a first turn may just have made it
        # Bounds the graceful stop (inside _stop) and then the forced one
        if client is None:
            return
        try:
            asyncio.run_coroutine_threadsafe(_stop(client), loop).result(2 * CLEANUP_SECONDS)
        except BaseException:
            pass


async def _stop(client) -> None:
    """A graceful stop, bounded; else a forced one (bounded by close())."""
    try:
        async with asyncio.timeout(CLEANUP_SECONDS):
            await client.stop()
    except Exception:
        await client.force_stop()


async def _until(aw, stop: asyncio.Event):
    """The result of `aw`, unless the turn is stopped first: `aw` is then
    cancelled (CancelledError). The caller always stops a turn when it
    gives up, at its deadline at the latest, so this bounds `aw` too."""
    task = asyncio.ensure_future(aw)
    stopped = asyncio.ensure_future(stop.wait())
    try:
        await asyncio.wait((task, stopped), return_when=asyncio.FIRST_COMPLETED)
    finally:
        stopped.cancel()
    if not task.done():
        task.cancel()
        raise CancelledError('cancelled')
    return task.result()


_runtime = _Runtime()


@atexit.register
def _close_runtime() -> None:
    _runtime.close()


class CopilotSDK:
    name = 'copilot'
    label = 'Copilot'
    default_model = DEFAULT_MODEL
    # images: for the models whose ModelInfo has them
    capabilities = Capabilities(
        separate_system=False, multi_turn=False, reports_usage=True,
        sampling_params=False, suggested_concurrency=1, images=True,
    )

    def list_models(self) -> List[ModelInfo]:
        return list(MODELS)

    def complete(self, request: LLMRequest,
                 cancel: threading.Event) -> LLMResponse:
        deadline = time.monotonic() + request.timeout
        if cancel.is_set():
            raise CancelledError('cancelled')
        if not request.model:
            # None named: the default, also for the session (never the runtime's own)
            request = dataclasses.replace(request, model=self.default_model)
        if request.images and not any(m.images for m in MODELS if m.alias == request.model):
            # Before any call: every call of this model with images would fail alike
            raise BackendUnavailableError(f'{IMAGES_REFUSED_MESSAGE}：{request.model}')
        # Built here, so a bad image fails before any session
        extra = _attachments(request)
        prompt = flatten_prompt(request)
        # After all preparation: a request past its deadline is never submitted
        if time.monotonic() >= deadline:
            raise CallTimeoutError(f'{self.name} timed out after {request.timeout:g} s')
        stop = asyncio.Event()
        future = _runtime.submit(self._turn(request, prompt, stop, cancel, extra), stop)
        try:
            while True:
                try:
                    response = future.result(
                        timeout=max(0.0, min(POLL_SECONDS, deadline - time.monotonic())))
                except TimeoutError:
                    # Still running (the turn raises only LLMErrors)
                    if cancel.is_set():
                        raise CancelledError('cancelled')
                    if time.monotonic() >= deadline:
                        raise CallTimeoutError(f'{self.name} timed out after {request.timeout:g} s')
                    continue
                # Finished: still refuse the reply of a cancelled or late call
                if cancel.is_set():
                    raise CancelledError('cancelled')
                if time.monotonic() > deadline:
                    raise CallTimeoutError(f'{self.name} timed out after {request.timeout:g} s')
                return response
        finally:
            # A turn still running aborts and deletes its session (on the
            # loop, never interrupted); one that finished ignores this
            _runtime.stop_turn(stop)

    async def _turn(self, request: LLMRequest, prompt: str, stop: asyncio.Event,
                    cancel: threading.Event, extra: Optional[dict] = None) -> LLMResponse:
        """One request in a fresh session, deleted afterwards (also when
        `stop` is set: the turn is aborted first). The caller's `cancel` is
        checked too before each step (`stop` follows it only at the caller's
        next poll). `extra`: further arguments of `send_and_wait` (the
        attachments). Raises only LLMErrors."""
        usages, messages = [], []
        idle = asyncio.Event()

        def record(event) -> None:
            kind = event.type.value
            if kind == 'assistant.usage':
                usages.append(event.data)
            elif kind == 'session.error':
                messages.append(f'{event.data.error_type} {event.data.message}')
            elif kind == 'session.idle':
                idle.set()

        def check() -> None:
            if stop.is_set() or cancel.is_set():
                raise CancelledError('cancelled')

        check()
        client = await _until(_runtime.client(), stop)  # raises only LLMErrors
        # The id is chosen here, so a session whose creation failed half-way
        # is deleted too
        session_id = str(uuid.uuid4())
        session = None
        running = False  # the prompt was sent and the turn has not ended
        check()  # before the try: a session never created is not deleted
        try:
            # Not raced against the stop (a creation given up half-way could
            # leave a session behind): bounded, for a runtime that does not answer
            session = await asyncio.wait_for(client.create_session(
                session_id=session_id, **session_options(request)), request.timeout)
            session.on(record)
            check()  # the caller may have given up while the session was created
            running = True
            reply = await _until(session.send_and_wait(
                prompt, timeout=request.timeout, **(extra or {})), stop)
            running = False  # raised: aborted (a timeout leaves the turn running)
        except Exception as e:
            raise _error(e, messages)
        finally:
            await self._clean_up(client, session if running else None, session_id, idle,
                                 created=session is not None)
        text = getattr(getattr(reply, 'data', None), 'content', None) or ''
        # Filtered: refused unless the final call was not and gave a reply
        if any(u.content_filter_triggered for u in usages) and (
                usages[-1].content_filter_triggered or not text):
            raise RefusalError('copilot SDK: the reply was filtered (content filter)')
        truncated = bool(usages) and usages[-1].finish_reason == 'length'
        return LLMResponse(text=text, stop_reason='truncated' if truncated else 'complete',
                           usage=_usage(usages), model=request.model)

    @staticmethod
    async def _clean_up(client, session, session_id: str, idle: asyncio.Event,
                        created: bool) -> None:
        """Abort the turn of `session` if one is given (waiting briefly for
        it to go idle), then delete the session. A failed abort is ignored.
        A failed delete of a session that was `created` is logged (its
        folder, prompt and reply included, stays: e.g. the runtime died);
        one whose creation failed may not exist, so that is not logged."""
        if session is not None:
            try:
                async with asyncio.timeout(ABORT_WAIT_SECONDS):
                    await session.abort()
                    await idle.wait()
            except Exception:
                pass  # deleted all the same
        try:
            async with asyncio.timeout(CLEANUP_SECONDS):
                await client.delete_session(session_id)
        except Exception:
            if created:
                logger.warning('copilot: session %s not deleted; its folder in '
                               '~/.copilot/session-state/ is left', session_id)


def _usage(usages: list) -> Optional[Usage]:
    """The tokens of the session's model calls, summed; None when it reported none."""
    if not usages:
        return None
    return Usage(sum(u.input_tokens or 0 for u in usages),
                 sum(u.output_tokens or 0 for u in usages))
