"""The Claude provider through the Claude Agent SDK (`claude-agent-sdk`).

The SDK starts one Claude Code process per request, the one bundled with the
pinned package (so SDK and program are a tested pair), and talks to it over
stdio. Its calls run on one event loop in a daemon thread (`_Runner`),
started on the first call.

One request is one process and one session: SYSTEM_PROMPT replaces the
system prompt, no tools, MCP servers, settings, CLAUDE.md or memory, no
session file (`call_options`; measured in plan/03-acceptance-log.md, "Claude
SDK (2.6.0)"). `verbatim_prompts`: text of a book is never read as a slash
command or an `@file` mention. The reply is the text of the assistant
messages, the usage the result's (input includes the cache tokens).

Timeout and cancel: `complete` returns at once and sets the call's stop
event; the call then closes the SDK's stream on the event loop, which ends
the process (about 5 s: the SDK first lets it exit by itself). At interpreter
exit the calls still running are stopped and waited for; the SDK's own exit
hook terminates what is left.

Errors: an API error comes as a code on an assistant message whose text is
the error's text, then as a result with `is_error`, then as an exception. The
code decides (`_error`); the text is never a reply. Observed with SDK
0.2.201: `authentication_failed`, `model_not_found`. The other codes come from
the SDK's types and the program itself and were not observed.

Authentication: the user's own Claude login (the program's, shared with an
installed Claude Code) or ANTHROPIC_API_KEY.
"""

from __future__ import annotations

import asyncio
import base64
import concurrent.futures
import contextlib
import dataclasses
# Imported now so that its exit hook is registered before this module's
import concurrent.futures.thread  # noqa: F401
import errno
import logging
import os
import tempfile
import threading
import time
from typing import List, Optional

from src.llm.base import (
    EFFORT_LEVELS, AuthError, BackendUnavailableError, CallTimeoutError, CancelledError,
    Capabilities, LLMError, LLMRequest, LLMResponse, ModelInfo, RateLimitError, RefusalError,
    TransientError, Usage,
)
from src.llm.common import (
    ERROR_CHARS, IMAGES_REFUSED_MESSAGE, POLL_SECONDS, SYSTEM_PROMPT, flatten_prompt,
    image_type, redact,
)

# Aliases: Claude decides which version one runs. The versions named are what
# scripts/verify/claude_sdk_check.py saw answer (it also measures the effort
# levels and the images)
MODELS = [
    ModelInfo('sonnet', 'Sonnet', '快速且高品質，適合大多數翻譯（2026-12 為 Sonnet 5.6，版本由 Claude 決定）',
              EFFORT_LEVELS, images=True),
    ModelInfo('opus', 'Opus', '最高品質，費用較高（2026-12 為 Opus 5.6，版本由 Claude 決定）',
              EFFORT_LEVELS, images=True),
    ModelInfo('haiku', 'Haiku', '最快速度，適合簡單內容（2026-12 為 Haiku 5.5，版本由 Claude 決定）',
              EFFORT_LEVELS, images=True),
]

# Bound on the wait for the stopped calls at exit: the SDK closes a process
# within 5 s (its own exit) + 5 s (SIGTERM) + 5 s (SIGKILL)
EXIT_WAIT_SECONDS = 16

# Claude Code's own retries of a request (by default many, with long waits):
# few, so that a limit or an outage reaches the run, which knows how to wait,
# before the request's timeout
PROGRAM_RETRIES = '2'

# Variables a surrounding Claude Code session sets for its own children: a
# call must not take over its session, effort or limits
ENV_REMOVED = ('CLAUDECODE', 'CLAUDE_EFFORT', 'CLAUDE_PID')
ENV_REMOVED_PREFIX = 'CLAUDE_CODE_'
ENV_KEPT = ('CLAUDE_CODE_OAUTH_TOKEN',)

AUTH_HINT = '請在終端執行 claude auth login 登入（或設定 ANTHROPIC_API_KEY）'
AUTH_MESSAGE = f'Claude 認證失敗或已過期，{AUTH_HINT}'
BILLING_MESSAGE = 'Claude 帳號的付款或額度有問題，請到帳號設定處理後再繼續'
MISSING_SDK_MESSAGE = ('找不到 Claude Agent SDK（Python 套件 claude-agent-sdk），'
                       '請在專案的虛擬環境執行 pip install -r requirements.txt')
MISSING_CLI_MESSAGE = ('Claude Agent SDK 找不到內附的 claude 程式，'
                       '請重新安裝 claude-agent-sdk，或安裝 Claude Code')

# The SDK logs failures it also raises, and every process it stops
logging.getLogger('claude_agent_sdk').setLevel(logging.CRITICAL)


def _sdk():
    """The SDK's module, imported on first use."""
    try:
        import claude_agent_sdk
    except ImportError:
        raise BackendUnavailableError(MISSING_SDK_MESSAGE)
    return claude_agent_sdk


def _query(prompt, options: dict):
    """The SDK's message stream of one call; reading it starts the process.
    The only place that does (tests replace it)."""
    sdk = _sdk()
    # The SDK hands os.environ on to the process and can only add to it
    for name in list(os.environ):
        if name in ENV_REMOVED or (name.startswith(ENV_REMOVED_PREFIX) and name not in ENV_KEPT):
            os.environ.pop(name, None)
    return sdk.query(prompt=prompt, options=sdk.ClaudeAgentOptions(**options))


def call_options(request: LLMRequest) -> dict:
    """The ClaudeAgentOptions of one request."""
    options = dict(
        model=request.model,
        system_prompt=SYSTEM_PROMPT,
        tools=[],
        setting_sources=[],
        strict_mcp_config=True,
        verbatim_prompts=True,
        cwd=tempfile.gettempdir(),
        # Else a transcript of the call stays under the Claude config directory
        extra_args={'no-session-persistence': None},
        env={'CLAUDE_CODE_MAX_RETRIES': PROGRAM_RETRIES},
    )
    if request.effort:
        options['effort'] = request.effort
    return options


def _content(request: LLMRequest) -> list:
    """The blocks of the request's one user message: the images, then the
    text. ValueError for an image `image_type` refuses."""
    types = [image_type(image) for image in request.images]
    return [{'type': 'image', 'source': {'type': 'base64', 'media_type': mime,
                                         'data': base64.b64encode(image.data).decode('ascii')}}
            for image, mime in zip(request.images, types)
            ] + [{'type': 'text', 'text': flatten_prompt(request)}]


async def _user_message(content: list):
    """The prompt stream of a call: one user message."""
    yield {'type': 'user', 'message': {'role': 'user', 'content': content},
           'parent_tool_use_id': None, 'session_id': ''}


class _Outcome:
    """What the messages of one call said."""

    def __init__(self, sdk):
        self._sdk = sdk
        self.text = []            # of the reply
        self.code = None          # of the API error (AssistantMessage.error)
        self.error_text = []
        self.stops = set()        # stop reasons
        self.limited = False      # a usage limit was reached
        self.resets_at = None     # when it ends, if known
        self.result = None

    def add(self, message) -> None:
        sdk = self._sdk
        if isinstance(message, sdk.AssistantMessage):
            self.stops.add(message.stop_reason)
            text = ''.join(b.text for b in message.content if isinstance(b, sdk.TextBlock))
            if message.error:
                self.code = message.error
                self.error_text.append(text)
            else:
                self.text.append(text)
        elif isinstance(message, sdk.RateLimitEvent):
            info = message.rate_limit_info
            if info.status == 'rejected':
                self.limited = True
                self.resets_at = info.resets_at
        elif isinstance(message, sdk.ResultMessage):
            self.result = message
            self.stops.add(message.stop_reason)

    def response(self, request: LLMRequest, exception: Optional[Exception],
                 stderr: List[str]) -> LLMResponse:
        """The reply, or the LLMError raised."""
        if 'refusal' in self.stops:
            raise RefusalError('claude SDK: the model declined to answer')
        # A long reply can be cut off with a result that says it is an error
        truncated = 'max_tokens' in self.stops or self.code == 'max_output_tokens'
        done = self.result is not None and not self.result.is_error and not self.code
        if not done and not truncated:
            raise self._error(exception, stderr)
        return LLMResponse(text=''.join(self.text),
                           stop_reason='truncated' if truncated else 'complete',
                           usage=_usage(self.result), model=request.model)

    def _error(self, exception: Optional[Exception], stderr: List[str]) -> LLMError:
        result = self.result
        texts = self.error_text + (result.errors or [] if result else [])
        if not any(texts):  # else the exception and stderr only repeat them
            texts = [str(exception or '')] + stderr
        # Matched in full, shown truncated
        full = redact(' | '.join(dict.fromkeys(t.strip() for t in texts if t.strip())))
        detail = f'claude SDK: {full[:ERROR_CHARS] or "no result"}'
        status = result.api_error_status if result else None
        code = self.code
        # A reached limit may be told by the event alone (no code on the message)
        if code == 'rate_limit' or status == 429 or (self.limited and code in (None, 'unknown')):
            wait = self.resets_at - time.time() if self.resets_at else None
            return RateLimitError(detail, retry_after=wait if wait and wait > 0 else None)
        if code in ('authentication_failed', 'oauth_org_not_allowed') or status == 401:
            return AuthError(f'{AUTH_MESSAGE}：{full[:ERROR_CHARS]}')
        if code == 'billing_error':
            return AuthError(f'{BILLING_MESSAGE}：{full[:ERROR_CHARS]}')
        if code == 'model_not_found' or 'does not support the effort parameter' in full:
            return BackendUnavailableError(detail)
        if code == 'invalid_request':
            # Concerns this request (e.g. too long): no retry helps
            return LLMError(detail)
        if code is None and _cannot_start(exception):
            return BackendUnavailableError(f'{MISSING_CLI_MESSAGE}：{full[:ERROR_CHARS]}')
        # overloaded, server_error, unknown, a process that died
        return TransientError(detail)


def _cannot_start(exception: Optional[Exception]) -> bool:
    """Whether the program is missing or not executable: every call would
    fail alike (anything else at the start, e.g. out of processes, may pass)."""
    if type(exception).__name__ == 'CLINotFoundError':
        return True
    cause = getattr(exception, '__cause__', None)
    return isinstance(cause, OSError) and cause.errno in (errno.EACCES, errno.ENOEXEC, errno.EPERM)


def _usage(result) -> Optional[Usage]:
    """The call's tokens, the input with what was written to and read from
    the cache; None when the result has none."""
    usage = result.usage if result is not None else None
    if not usage:
        return None
    return Usage(sum(usage.get(key) or 0 for key in (
        'input_tokens', 'cache_creation_input_tokens', 'cache_read_input_tokens')),
        usage.get('output_tokens') or 0,
        usage.get('cache_read_input_tokens'), usage.get('cache_creation_input_tokens'))


async def _call(request: LLMRequest, content: list, stop: asyncio.Event,
                cancel: threading.Event) -> LLMResponse:
    """One request. When `stop` is set the SDK's stream is closed, which
    ends the process, before this returns. Raises only LLMErrors."""
    if stop.is_set() or cancel.is_set():
        raise CancelledError('cancelled')
    outcome = _Outcome(_sdk())
    stderr: List[str] = []

    def keep(line: str) -> None:
        # Without a reader the process would write to the terminal
        if len(stderr) < 20:
            stderr.append(line[:ERROR_CHARS])

    async def read() -> None:
        stream = _query(_user_message(content), {**call_options(request), 'stderr': keep})
        async with contextlib.aclosing(stream):
            async for message in stream:
                outcome.add(message)

    reading = asyncio.ensure_future(read())
    stopped = asyncio.ensure_future(stop.wait())
    await asyncio.wait((reading, stopped), return_when=asyncio.FIRST_COMPLETED)
    stopped.cancel()
    if not reading.done():
        reading.cancel()
        await asyncio.wait((reading,))  # the SDK's clean-up: bounded by itself
        raise CancelledError('cancelled')
    exception = reading.exception()
    if isinstance(exception, LLMError):
        raise exception
    return outcome.response(request, exception, stderr)


class _Runner:
    """The event loop the calls run on (a daemon thread, created on first
    use) and the calls not yet finished."""

    def __init__(self):
        self._guard = threading.Lock()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._closed = False
        self._calls = {}  # future -> its stop event

    def submit(self, coro, stop: asyncio.Event):
        """Run `coro` on the loop; a concurrent.futures.Future."""
        with self._guard:
            if self._closed:
                coro.close()
                raise CancelledError('shutting down')
            if self._loop is None:
                self._loop = asyncio.new_event_loop()
                self._thread = threading.Thread(target=self._loop.run_forever,
                                                name='claude-sdk', daemon=True)
                self._thread.start()
                # Runs while threads can still be used (atexit hooks are later)
                threading._register_atexit(self.close)
            future = asyncio.run_coroutine_threadsafe(coro, self._loop)
            self._calls[future] = stop
        future.add_done_callback(self._finished)
        return future

    def _finished(self, future) -> None:
        with self._guard:
            self._calls.pop(future, None)

    def stop(self, stop: asyncio.Event) -> None:
        self._loop.call_soon_threadsafe(stop.set)

    def close(self) -> None:
        """At interpreter exit: let no call start, stop those still running
        and wait (bounded) until their processes ended."""
        with self._guard:
            self._closed = True
            calls = dict(self._calls)
        for stop in calls.values():
            self.stop(stop)
        concurrent.futures.wait(calls, timeout=EXIT_WAIT_SECONDS)


_runner = _Runner()


class ClaudeSDK:
    name = 'claude'
    label = 'Claude'
    default_model = 'sonnet'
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
            request = dataclasses.replace(request, model=self.default_model)
        if request.images and not any(m.images for m in MODELS if m.alias == request.model):
            # Before any call: every call of this model with images would fail alike
            raise BackendUnavailableError(f'{IMAGES_REFUSED_MESSAGE}：{request.model}')
        content = _content(request)  # a bad image fails before any call
        stop = asyncio.Event()
        future = _runner.submit(_call(request, content, stop, cancel), stop)
        try:
            while True:
                concurrent.futures.wait(
                    (future,), timeout=max(0.0, min(POLL_SECONDS, deadline - time.monotonic())))
                # Also the reply of a cancelled or late call is refused
                if cancel.is_set():
                    raise CancelledError('cancelled')
                if time.monotonic() > deadline:
                    raise CallTimeoutError(f'{self.name} timed out after {request.timeout:g} s')
                if future.done():
                    return future.result()
        finally:
            # A call still running ends its process on the loop; one that
            # finished ignores this
            _runner.stop(stop)
