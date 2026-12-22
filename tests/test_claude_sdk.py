"""The Claude provider (src/llm/claude_sdk.py) against a stubbed SDK stream
of the SDK's own message types: no process is started
(conftest.no_real_claude_call)."""

import asyncio
import base64
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import claude_agent_sdk as sdk
import pytest

from src import llm
from src.llm import claude_sdk
from src.llm.base import (
    EFFORT_LEVELS, AuthError, BackendUnavailableError, CallTimeoutError, CancelledError, Image,
    LLMError, LLMRequest, Message, RateLimitError, RefusalError, TransientError, Usage,
)
from src.llm.claude_sdk import ClaudeSDK
from src.llm.common import IMAGE_MAX_BYTES, SYSTEM_PROMPT

# Imported at collection, before conftest's guard replaces it
from src.llm.claude_sdk import _query as real_query  # noqa: E402

ROOT = str(Path(__file__).resolve().parent.parent)
WAIT = 10  # seconds a test waits for a condition before failing
PNG = Image(b'\x89PNG invented', 'image/png')
ERROR_TEXT = 'API Error: invented error text'


def _req(prompt='PROMPT', model='haiku', timeout=30, **fields):
    return LLMRequest(system=fields.pop('system', ''), messages=[Message('user', prompt)], model=model,
                      timeout=timeout, **fields)


def said(text, error=None, stop=None, thinking=None):
    content = [sdk.TextBlock(text)]
    if thinking:
        content.insert(0, sdk.ThinkingBlock(thinking, 'signature'))
    return sdk.AssistantMessage(content=content, model='claude-haiku-5-5', error=error, stop_reason=stop)


def result(is_error=False, stop='end_turn', **fields):
    usage = fields.pop('usage', {'input_tokens': 5, 'cache_creation_input_tokens': 20,
                                 'cache_read_input_tokens': 100, 'output_tokens': 7})
    return sdk.ResultMessage(subtype='success', duration_ms=1, duration_api_ms=1, is_error=is_error,
                             num_turns=1, session_id='s', stop_reason=stop, usage=usage, **fields)


def limit(status, resets_at=None):
    return sdk.RateLimitEvent(sdk.RateLimitInfo(status, resets_at=resets_at), 'u', 's')


class Stream:
    """In place of `_query`: yields `messages` (an exception is raised; None:
    waits until cancelled) and records what it was called with."""

    def __init__(self):
        self.messages = [limit('allowed'), said('ANSWER'), result()]
        self.calls = []
        self.waiting = threading.Event()
        self.ended = threading.Event()
        self.hold_end = 0.0

    async def __call__(self, prompt, options):
        call = {'options': options, 'prompt': [m async for m in prompt]}
        self.calls.append(call)
        try:
            for message in self.messages:
                if message is None:
                    self.waiting.set()
                    await asyncio.Event().wait()
                elif isinstance(message, BaseException):
                    raise message
                else:
                    yield message
        finally:
            await asyncio.sleep(self.hold_end)
            self.ended.set()

    @property
    def content(self):
        (message,) = self.calls[-1]['prompt']
        assert message['type'] == 'user' and message['message']['role'] == 'user'
        return message['message']['content']


@pytest.fixture
def stream(monkeypatch):
    stub = Stream()
    monkeypatch.setattr(claude_sdk, '_query', stub)
    return stub


def call(request=None, cancel=None):
    return ClaudeSDK().complete(request or _req(), cancel or threading.Event())


def failure(request=None):
    with pytest.raises(LLMError) as info:
        call(request)
    return info.value


# --- the provider ---------------------------------------------------------------

def test_registered():
    backend = llm.backend_for('claude')
    assert isinstance(backend, ClaudeSDK) and isinstance(llm.backend_for(None), ClaudeSDK)
    assert (backend.name, backend.label, backend.default_model) == ('claude', 'Claude', 'sonnet')
    assert [(m.alias, m.efforts, m.images) for m in backend.list_models()] == [
        (alias, EFFORT_LEVELS, True) for alias in ('sonnet', 'opus', 'haiku')]
    assert backend.capabilities.reports_usage and backend.capabilities.images


def test_missing_package(monkeypatch):
    monkeypatch.setitem(sys.modules, 'claude_agent_sdk', None)
    error = failure()
    assert type(error) is BackendUnavailableError and 'pip install -r requirements.txt' in str(error)


def test_package_imported_only_for_a_call():
    code = ("import sys; import src.llm as llm; llm.backend_for('claude').list_models(); "
            "print('claude_agent_sdk' in sys.modules)")
    out = subprocess.run([sys.executable, '-c', code], cwd=ROOT, capture_output=True, text=True)
    assert out.stdout.strip() == 'False', out.stderr


def test_guarded():
    """Without a stub no test reaches the program, not even through the SDK."""
    assert 'tests do not start' in str(failure())

    async def read():
        async for _ in sdk.query(prompt='x'):
            pass
    with pytest.raises(AssertionError, match='would start the real claude'):
        asyncio.run(read())


# --- a request ---------------------------------------------------------------------

def test_reply_and_usage(stream):
    stream.messages = [limit('allowed_warning'), said('一', thinking='hidden'), said('二'), result()]
    response = call()
    assert (response.text, response.stop_reason, response.model) == ('一二', 'complete', 'haiku')
    assert response.usage == Usage(125, 7, cache_read=100, cache_write=20)
    stream.messages = [said('x'), result(usage={'input_tokens': 5, 'output_tokens': 7})]
    assert call().usage == Usage(5, 7)  # no cache report is not 0
    stream.messages = [said('x'), result(usage=None)]
    assert call().usage is None


def test_options(stream):
    call(_req(model='opus', effort='max'))
    options = stream.calls[0]['options']
    assert callable(options.pop('stderr'))
    assert options == {
        'model': 'opus', 'effort': 'max', 'system_prompt': SYSTEM_PROMPT, 'tools': [],
        'setting_sources': [], 'strict_mcp_config': True, 'verbatim_prompts': True,
        'cwd': tempfile.gettempdir(), 'extra_args': {'no-session-persistence': None},
        'env': {'CLAUDE_CODE_MAX_RETRIES': '2'}}
    call(_req(model=''))
    assert stream.calls[1]['options']['model'] == 'sonnet' and 'effort' not in stream.calls[1]['options']


def test_messages_flattened(stream):
    request = _req(system='RULES')
    request.messages += [Message('assistant', 'A'), Message('user', 'Q')]
    call(request)
    assert stream.content == [{'type': 'text', 'text': 'RULES\n\n[user]\nPROMPT\n\n[assistant]\nA\n\n[user]\nQ'}]


def test_command_and_environment(monkeypatch):
    """`_query` hands the SDK options it takes, in an environment without
    the variables of a surrounding Claude Code session."""
    for name in ('CLAUDECODE', 'CLAUDE_EFFORT', 'CLAUDE_PID', 'CLAUDE_CODE_SESSION_ID',
                 'CLAUDE_CODE_EFFORT_LEVEL', 'CLAUDE_CODE_OAUTH_TOKEN', 'CLAUDE_CONFIG_DIR', 'ANTHROPIC_API_KEY'):
        monkeypatch.setenv(name, 'invented')
    seen = {}

    async def query(prompt, options):
        seen.update(env=dict(os.environ), options=options)
        yield said('ANSWER')
        yield result()
    monkeypatch.setattr(sdk, 'query', query)
    monkeypatch.setattr(claude_sdk, '_query', real_query)
    assert call(_req(effort='low')).text == 'ANSWER'
    assert {k for k in seen['env'] if k.startswith(('CLAUDE', 'ANTHROPIC'))} == {
        'CLAUDE_CODE_OAUTH_TOKEN', 'CLAUDE_CONFIG_DIR', 'ANTHROPIC_API_KEY'}
    # the command line the SDK makes of them
    from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport
    transport = SubprocessCLITransport(prompt='x', options=seen['options'])
    transport._cli_path = 'claude'
    command = transport._build_command()
    line = ' '.join(command).replace('=', ' ')
    for flags in (f'--system-prompt {SYSTEM_PROMPT}', '--tools ', '--model haiku', '--effort low',
                  '--strict-mcp-config', '--setting-sources ', '--no-session-persistence'):
        assert flags in line
    assert 'PROMPT' not in line  # the request goes over stdin


# --- images --------------------------------------------------------------------------

def test_images_before_the_text(stream):
    call(_req(images=[PNG, Image(b'two', 'IMAGE/JPEG; q=1')]))
    assert stream.content == [
        {'type': 'image', 'source': {'type': 'base64', 'media_type': 'image/png',
                                     'data': base64.b64encode(PNG.data).decode()}},
        {'type': 'image', 'source': {'type': 'base64', 'media_type': 'image/jpeg', 'data': 'dHdv'}},
        {'type': 'text', 'text': 'PROMPT'}]


@pytest.mark.parametrize('image', [Image(b'', 'image/png'), Image(b'x', 'image/gif'),
                                   Image(b'x' * (IMAGE_MAX_BYTES + 1), 'image/png')])
def test_bad_image_refused_before_a_call(stream, image):
    with pytest.raises(ValueError, match='^not an image this backend sends: '):
        call(_req(images=[image]))
    assert stream.calls == []


def test_unknown_model_with_images_refused_before_a_call(stream):
    assert type(failure(_req(model='other', images=[PNG]))) is BackendUnavailableError
    assert stream.calls == []


# --- errors ---------------------------------------------------------------------------

@pytest.mark.parametrize('code, kind', [
    ('authentication_failed', AuthError), ('oauth_org_not_allowed', AuthError), ('billing_error', AuthError),
    ('rate_limit', RateLimitError), ('model_not_found', BackendUnavailableError),
    ('invalid_request', LLMError), ('overloaded', TransientError), ('server_error', TransientError),
    ('unknown', TransientError), ('a_new_code', TransientError)])
@pytest.mark.parametrize('ending', ['raised', 'ended', 'no result'])
def test_error_codes(stream, code, kind, ending):
    """The error's text comes as an assistant message: never a reply."""
    stream.messages = [said(ERROR_TEXT, error=code)]
    if ending != 'no result':
        stream.messages.append(result(is_error=True, result=ERROR_TEXT))
    if ending == 'raised':
        stream.messages.append(sdk.ResultError('Claude Code returned an error result', {}, 1))
    error = failure()
    assert type(error) is kind and ERROR_TEXT in str(error)
    if kind is AuthError and code != 'billing_error':
        assert 'claude auth login' in str(error)


def test_error_after_a_part_of_the_reply(stream):
    stream.messages = [said('PART'), said(ERROR_TEXT, error='server_error'), result(is_error=True)]
    assert type(failure()) is TransientError


@pytest.mark.parametrize('code', [None, 'unknown'])
def test_a_reached_limit_told_by_the_event_alone(stream, code):
    stream.messages = [limit('rejected', int(time.time()) + 600), said(ERROR_TEXT, error=code),
                       result(is_error=True), sdk.ResultError('failed')]
    error = failure()
    assert isinstance(error, RateLimitError) and error.retry_after > 590
    stream.messages[0] = limit('allowed_warning')
    assert isinstance(failure(), TransientError)


@pytest.mark.parametrize('status, kind', [(401, AuthError), (429, RateLimitError), (529, TransientError)])
def test_status_without_a_code(stream, status, kind):
    stream.messages = [result(is_error=True, api_error_status=status, errors=['x'])]
    assert type(failure()) is kind


def test_retry_after(stream):
    def wait(*events):
        stream.messages = [*events, said(ERROR_TEXT, error='rate_limit'), result(is_error=True)]
        return failure().retry_after
    assert 590 < wait(limit('rejected', int(time.time()) + 600)) <= 600
    assert wait(limit('rejected', int(time.time()) - 5)) is None  # past
    assert wait(limit('rejected')) is None
    assert wait(limit('allowed', int(time.time()) + 600)) is None
    assert wait() is None
    # a rejected limit alone (e.g. paid as extra usage) is no error
    stream.messages = [limit('rejected', int(time.time()) + 600), said('ANSWER'), result()]
    assert call().text == 'ANSWER'


def test_refused_effort(stream):
    stream.messages = [said('This model does not support the effort parameter.', error='invalid_request'),
                       result(is_error=True)]
    assert type(failure()) is BackendUnavailableError


@pytest.mark.parametrize('messages', [
    [said(ERROR_TEXT, stop='refusal'), result()], [said('x'), result(stop='refusal')],
    [said(ERROR_TEXT, error='invalid_request', stop='refusal'), result(is_error=True)]])
def test_refusal(stream, messages):
    stream.messages = messages
    assert type(failure()) is RefusalError


@pytest.mark.parametrize('messages', [
    [said('PART', stop='max_tokens'), result()], [said('PART'), result(stop='max_tokens')],
    [said('PART'), said(ERROR_TEXT, error='max_output_tokens'), result(is_error=True)]])
def test_truncated(stream, messages):
    stream.messages = messages
    response = call()
    assert (response.text, response.stop_reason) == ('PART', 'truncated')


def _started(cause):
    error = sdk.CLIConnectionError(f'Failed to start Claude Code: {cause}')
    error.__cause__ = cause
    return error


@pytest.mark.parametrize('error, kind', [
    (sdk.CLINotFoundError(), BackendUnavailableError),
    (_started(PermissionError(13, 'denied')), BackendUnavailableError),
    (_started(BlockingIOError(35, 'no more processes')), TransientError),
    (sdk.ProcessError('died', exit_code=-9), TransientError),
    (sdk.CLIJSONDecodeError('x', ValueError()), TransientError)])
def test_process_failures(stream, error, kind):
    stream.messages = [error]
    assert type(failure()) is kind
    stream.messages = [said('PART'), error]
    assert type(failure()) is kind


def test_no_result_is_no_reply(stream):
    stream.messages = [said('PART')]
    assert type(failure()) is TransientError


def test_failure_after_the_result_keeps_the_reply(stream):
    stream.messages.append(sdk.ProcessError('exit', exit_code=1))
    assert call().text == 'ANSWER'


def test_stderr_in_the_error_without_addresses(monkeypatch):
    async def query(prompt, options):
        options['stderr']('the program said this to someone@example.com')
        raise sdk.ProcessError('died', exit_code=1)
        yield
    monkeypatch.setattr(claude_sdk, '_query', query)
    text = str(failure())
    assert 'the program said this to <redacted>' in text


# --- timeout, cancel, exit ---------------------------------------------------------------

def test_timeout_returns_at_once_and_ends_the_call(stream):
    stream.messages, stream.hold_end = [None], 0.5
    with pytest.raises(CallTimeoutError, match=r'^claude timed out after 0\.2 s$'):
        call(_req(timeout=0.2))
    assert not stream.ended.is_set()  # the clean-up goes on behind
    assert stream.ended.wait(WAIT)


def test_cancel_returns_at_once_and_ends_the_call(stream):
    stream.messages, stream.hold_end = [None], 0.5
    cancel, errors = threading.Event(), []

    def run():
        try:
            call(cancel=cancel)
        except LLMError as e:
            errors.append((type(e), stream.ended.is_set()))
    thread = threading.Thread(target=run)
    thread.start()
    assert stream.waiting.wait(WAIT)
    cancel.set()
    thread.join(WAIT)
    assert errors == [(CancelledError, False)]
    assert stream.ended.wait(WAIT)


def test_cancelled_before(stream):
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(CancelledError):
        call(cancel=cancel)
    assert stream.calls == [] and claude_sdk._runner._loop is None


def test_calls_overlap(monkeypatch):
    meeting = threading.Barrier(3)

    async def query(prompt, options):
        await asyncio.to_thread(meeting.wait, WAIT)  # all three are in flight
        yield said('ANSWER')
        yield result()
    monkeypatch.setattr(claude_sdk, '_query', query)
    texts = []
    threads = [threading.Thread(target=lambda: texts.append(call().text)) for _ in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(WAIT)
    assert texts == ['ANSWER'] * 3


def test_close_ends_the_calls_and_refuses_new_ones(stream):
    stream.messages, stream.hold_end = [None], 0.3
    errors = []

    def run():
        try:
            call()
        except LLMError as e:
            errors.append(type(e))
    thread = threading.Thread(target=run)
    thread.start()
    assert stream.waiting.wait(WAIT)
    claude_sdk._runner.close()
    assert stream.ended.is_set()  # waited for
    thread.join(WAIT)
    assert errors == [CancelledError]
    assert type(failure()) is CancelledError


def test_interpreter_exit_waits_for_the_clean_up():
    """A daemon worker's call in flight when the program ends (as in a web
    server): its clean-up still runs to the end."""
    code = '''
import asyncio, sys, threading
from src.llm import claude_sdk
from src.llm.base import LLMRequest, Message
waiting = threading.Event()
async def query(prompt, options):
    try:
        waiting.set()
        await asyncio.Event().wait()
        yield
    finally:
        await asyncio.sleep(0.3)
        print('ended', flush=True)
claude_sdk._query = query
request = LLMRequest(system='', messages=[Message('user', 'x')], model='haiku', timeout=60)
threading.Thread(target=claude_sdk.ClaudeSDK().complete, args=(request, threading.Event()), daemon=True).start()
assert waiting.wait(10)
'''
    out = subprocess.run([sys.executable, '-c', code], cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert out.stdout == 'ended\n', out.stderr
