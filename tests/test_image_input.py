"""Image input (LLMRequest.images): only copilot-sdk sends images, for the
models whose ModelInfo has `images`; the CLI backends refuse them before
starting a process; the event record keeps their count and size only."""

import base64
import functools
import importlib.util
import json
import os
import threading
from pathlib import Path

import pytest

import src.core.translator as translator
import src.glossary.term_extractor as term_extractor
import src.llm.cli as cli
from src.core import events
from src.core.events import RunEvents
from src.core.stats import shape_problem
from src.llm import (
    BackendUnavailableError, CancelledError, Capabilities, Image, LLMRequest, Message, ModelInfo,
)
from src.llm import copilot_sdk
from src.llm.claude_cli import ClaudeCLI
from src.llm.copilot_cli import MODELS, CopilotCLI
from src.llm.copilot_sdk import IMAGES_REFUSED_MESSAGE, CopilotSDK
from src.llm.fake import FakeBackend
from tests.test_copilot_sdk import client  # noqa: F401 - the fake SDK client fixture
from tests.conftest import like
from tests.test_run_records import _of, _records, _seg

ROOT = Path(__file__).resolve().parent.parent
PNG = Image(b'\x89PNG fake one', 'image/png')
JPEG = Image(b'\xff\xd8 two', 'image/jpeg')


def _req(model='claude-haiku-5.5', images=(), prompt='What does it show?'):
    return LLMRequest(system='', messages=[Message('user', prompt)], model=model, timeout=30,
                      images=list(images))


class TestDefaults:

    def test_request_without_images(self):
        def plain():
            return LLMRequest(system='', messages=[Message('user', 'x')], model='m', timeout=30)
        assert plain().images == []
        # Not shared between requests
        a, b = plain(), plain()
        a.images.append(PNG)
        assert b.images == []

    def test_model_and_capabilities_default_to_no_images(self):
        assert ModelInfo('m', 'M', '').images is False
        assert Capabilities(False, False, False, False, 1).images is False

    def test_capabilities(self):
        assert CopilotSDK.capabilities.images is True
        assert CopilotCLI.capabilities.images is False
        assert ClaudeCLI.capabilities.images is False
        assert FakeBackend.capabilities.images is True
        # copilot-sdk's are copilot-cli's otherwise
        assert CopilotSDK.capabilities.reports_usage == CopilotCLI.capabilities.reports_usage

    def test_measured_models(self):
        """As measured with scripts/verify/pdf_image_check.py (Copilot CLI 1.0.128)."""
        without = {m.alias for m in CopilotSDK().list_models() if not m.images}
        assert without == {'gemini-4-argon', 'gemini-3.8-flash', 'grok-4.6'}

    def test_copilot_cli_lists_no_images(self):
        """copilot-cli shares the model list but sends no images."""
        listed = CopilotCLI().list_models()
        assert [m.alias for m in listed] == [m.alias for m in MODELS]
        assert [m.efforts for m in listed] == [m.efforts for m in MODELS]
        assert all(m.images is False for m in listed)
        assert not any(m.images for m in ClaudeCLI().list_models())
        assert any(m.images for m in MODELS)  # the shared list is unchanged
        assert FakeBackend().list_models() == [ModelInfo('fake-model', 'Fake', '', images=True)]


class TestCopilotSDK:

    def test_images_sent_as_blob_attachments(self, client):  # noqa: F811
        response = CopilotSDK().complete(_req(images=[PNG, JPEG]), threading.Event())
        assert response.text == 'ANSWER What does it show?'
        (session,) = client.sessions
        assert session.prompt == 'What does it show?'
        assert session.timeout == 30
        assert session.kwargs == {'attachments': [
            {'type': 'blob', 'data': base64.b64encode(PNG.data).decode('ascii'),
             'mimeType': 'image/png', 'displayName': 'page-1.png'},
            {'type': 'blob', 'data': base64.b64encode(JPEG.data).decode('ascii'),
             'mimeType': 'image/jpeg', 'displayName': 'page-2.jpeg'},
        ]}

    def test_no_images_no_attachments(self, client):  # noqa: F811
        CopilotSDK().complete(_req(), threading.Event())
        assert client.sessions[0].kwargs == {}

    @pytest.mark.parametrize('model', ['gemini-4-argon', 'no-such-model'])
    def test_model_without_images_refused_before_any_call(self, monkeypatch, model):
        made = []
        monkeypatch.setattr(copilot_sdk, '_new_client', lambda: made.append(1))
        with pytest.raises(BackendUnavailableError) as raised:
            CopilotSDK().complete(_req(model=model, images=[PNG]), threading.Event())
        assert str(raised.value) == f'{IMAGES_REFUSED_MESSAGE}：{model}'
        assert made == []

    def test_no_model_means_the_default(self, client, monkeypatch):  # noqa: F811
        response = CopilotSDK().complete(_req(model='', images=[PNG]), threading.Event())
        assert len(client.sessions) == 1  # the default model takes images
        # the session runs the default model measured, not the runtime's own
        assert client.sessions[0].options['model'] == CopilotSDK.default_model
        assert response.model == CopilotSDK.default_model
        monkeypatch.setattr(CopilotSDK, 'default_model', 'gemini-4-argon')
        with pytest.raises(BackendUnavailableError) as raised:
            CopilotSDK().complete(_req(model='', images=[PNG]), threading.Event())
        assert str(raised.value) == f'{IMAGES_REFUSED_MESSAGE}：gemini-4-argon'
        assert len(client.sessions) == 1

    @pytest.mark.parametrize('model', ['claude-haiku-5.5', 'gemini-4-argon'])
    def test_cancel_comes_first(self, monkeypatch, model):
        made = []
        monkeypatch.setattr(copilot_sdk, '_new_client', lambda: made.append(1))
        cancel = threading.Event()
        cancel.set()
        with pytest.raises(CancelledError):
            CopilotSDK().complete(_req(model=model, images=[PNG]), cancel)
        assert made == []

    @pytest.mark.parametrize('image', [
        Image(b'', 'image/png'), Image(b'%PDF', 'application/pdf'), Image(b'x', 'text/plain'),
        Image(b'x', ''), Image(b'x', 'image/'), Image(b'x', 'image/a/b'), Image(b'x', 'image/tiff'),
        Image(b'x', 'image/gif'), Image(b'x' * (copilot_sdk.IMAGE_MAX_BYTES + 1), 'image/png')])
    def test_not_an_image_refused_before_any_client(self, monkeypatch, image):
        made = []
        monkeypatch.setattr(copilot_sdk, '_new_client', lambda: made.append(1))
        with pytest.raises(ValueError, match='^not an image this backend sends: '):
            CopilotSDK().complete(_req(images=[PNG, image]), threading.Event())
        assert made == []

    @pytest.mark.parametrize('mime, sent, name', [
        ('IMAGE/PNG', 'image/png', 'page-1.png'), (' image/jpeg; q=1 ', 'image/jpeg', 'page-1.jpeg'),
        ('image/png', 'image/png', 'page-1.png')])
    def test_mime_type_normalised(self, client, mime, sent, name):  # noqa: F811
        CopilotSDK().complete(_req(images=[Image(b'x', mime)]), threading.Event())
        [attachment] = client.sessions[0].kwargs['attachments']
        assert (attachment['mimeType'], attachment['displayName']) == (sent, name)

    def test_largest_image_accepted(self, client):  # noqa: F811
        big = Image(b'x' * copilot_sdk.IMAGE_MAX_BYTES, 'image/png')
        CopilotSDK().complete(_req(images=[big]), threading.Event())
        assert len(client.sessions) == 1

    @pytest.mark.parametrize('slow', ['_attachments', 'flatten_prompt'])
    def test_deadline_checked_after_preparation(self, monkeypatch, slow):
        """The clock passes the deadline while the request is prepared
        (entry 0, after the slow step 31, timeout 30): nothing is submitted."""
        from types import SimpleNamespace
        from src.llm import CallTimeoutError
        now = [0.0]
        monkeypatch.setattr(copilot_sdk, 'time', SimpleNamespace(monotonic=lambda: now[0]))
        real = getattr(copilot_sdk, slow)

        def step(request):
            result = real(request)
            now[0] = 31.0
            return result

        monkeypatch.setattr(copilot_sdk, slow, step)
        made = []
        monkeypatch.setattr(copilot_sdk, '_new_client', lambda: made.append(1))
        with pytest.raises(CallTimeoutError, match='^copilot-sdk timed out after 30 s$'):
            CopilotSDK().complete(_req(images=[PNG]), threading.Event())
        assert copilot_sdk._runtime._loop is None and made == []

    def test_expired_request_never_submitted(self, monkeypatch):
        from src.llm import CallTimeoutError
        made = []
        monkeypatch.setattr(copilot_sdk, '_new_client', lambda: made.append(1))
        from types import SimpleNamespace
        monkeypatch.setattr(copilot_sdk, 'time', SimpleNamespace(monotonic=lambda: 5.0))
        request = _req(images=[PNG])
        request.timeout = 0  # the clock stands still: due exactly now
        with pytest.raises(CallTimeoutError, match='^copilot-sdk timed out after 0 s$'):
            CopilotSDK().complete(request, threading.Event())
        assert copilot_sdk._runtime._loop is None  # nothing was submitted
        assert made == []

    def test_bad_image_fails_before_any_session(self, monkeypatch):
        made = []
        monkeypatch.setattr(copilot_sdk, '_new_client', lambda: made.append(1))
        with pytest.raises(TypeError):
            CopilotSDK().complete(_req(images=[Image('not bytes', 'image/png')]),
                                  threading.Event())
        assert made == []

    def test_model_without_images_still_takes_text(self, client):  # noqa: F811
        CopilotSDK().complete(_req(model='gemini-4-argon'), threading.Event())
        assert len(client.sessions) == 1


class TestCLIBackendsRefuse:

    @pytest.mark.parametrize('backend', [ClaudeCLI(), CopilotCLI()], ids=lambda b: b.name)
    def test_refused_before_process(self, backend, monkeypatch):
        started = []
        monkeypatch.setattr(cli, 'run_process', lambda *a, **k: started.append(a))
        model = backend.default_model
        with pytest.raises(BackendUnavailableError) as raised:
            backend.complete(_req(model=model, images=[PNG]), threading.Event())
        assert str(raised.value) == f'{backend.name}: {cli.IMAGES_NEED_SDK_MESSAGE}'
        assert 'copilot-sdk' in str(raised.value)
        assert started == []

    @pytest.mark.parametrize('backend', [ClaudeCLI(), CopilotCLI()], ids=lambda b: b.name)
    def test_cancel_comes_first(self, backend, monkeypatch):
        started = []
        monkeypatch.setattr(cli, 'run_process', lambda *a, **k: started.append(a))
        cancel = threading.Event()
        cancel.set()
        with pytest.raises(CancelledError, match='^cancelled$'):
            backend.complete(_req(model=backend.default_model, images=[PNG]), cancel)
        assert started == []


class TestFakeBackend:

    def test_records_images(self):
        fake = FakeBackend(replies=['a', 'b'])
        fake.complete(_req(images=[PNG]), threading.Event())
        fake.complete(_req(images=[JPEG, PNG]), threading.Event())
        assert fake.images == [PNG, JPEG, PNG]
        assert fake.requests[1].images == [JPEG, PNG]


class TestEventRecord:

    def _call(self, tmp_path, **fields):
        ev = RunEvents(str(tmp_path), 'cli', run_id='20260101T000000Z-abcdef')
        assert ev.call(kind='request', backend='copilot-sdk', model='claude-haiku-5.5',
                       effort=None, timeout=30, seconds=1.0, outcome='accepted', **fields)
        with open(events.events_path(str(tmp_path))) as f:
            return json.loads(f.readlines()[-1])

    def test_count_and_bytes_only(self, tmp_path):
        record = self._call(tmp_path, images=[PNG, JPEG])
        text_only = self._call(tmp_path)
        assert set(record) == set(text_only) | {'images', 'image_bytes'}
        assert {k: record[k] for k in text_only if k not in ('ts',)} == \
            {k: text_only[k] for k in text_only if k not in ('ts',)}
        assert record['images'] == 2 and type(record['images']) is int
        assert record['image_bytes'] == len(PNG.data) + len(JPEG.data)
        assert type(record['image_bytes']) is int
        assert shape_problem(record) is None

    @pytest.mark.parametrize('images', [None, []])
    def test_left_out_without_images(self, tmp_path, images):
        record = self._call(tmp_path, images=images)
        assert 'images' not in record and 'image_bytes' not in record

    @pytest.mark.parametrize('key, least', [('images', 1), ('image_bytes', 0)])
    def test_typed(self, key, least):
        record = {'v': 1, 'ts': 't', 'run': 'r', 'event': 'call'}
        assert shape_problem({**record, key: least}) is None
        assert shape_problem({**record, key: 3}) is None
        for wrong in ('3', True, 1.5, 2.0, least - 1):
            assert shape_problem({**record, key: wrong}) == f'{key}: wrong type', wrong

    def test_translator_records_images(self, tmp_path, monkeypatch):
        """The first caller that sends images is recorded as it is: a
        reply and an error of the translation session."""
        from src.llm import RateLimitError
        monkeypatch.setattr(translator, 'LLMRequest', functools.partial(LLMRequest, images=[PNG]))
        fake = FakeBackend(responder=lambda r: like(r, '你好。'))
        engine = translator.TranslationEngine(backend=fake, events=RunEvents(str(tmp_path), 'cli'))
        translator.translate_segment(engine, _seg(), [_seg()])
        fake = FakeBackend([RateLimitError('limit')])
        engine = translator.TranslationEngine(backend=fake, events=RunEvents(str(tmp_path), 'cli'))
        with pytest.raises(RateLimitError):
            translator.translate_segment(engine, _seg(), [_seg()])
        calls = _of(_records(str(tmp_path)), 'call')
        assert [(c['outcome'], c['images'], c['image_bytes']) for c in calls] == [
            ('accepted', 1, len(PNG.data)), ('rate_limit', 1, len(PNG.data))]

    def test_extractor_records_images(self, tmp_path, monkeypatch):
        from src.llm import TransientError
        monkeypatch.setattr(term_extractor, 'LLMRequest',
                            functools.partial(LLMRequest, images=[PNG, JPEG]))
        for reply in ('[]', TransientError('x')):
            extractor = term_extractor.TermExtractor(
                model='m', backend=FakeBackend([reply]), events=RunEvents(str(tmp_path), 'extract'))
            extractor.extract_from_text('Nothing here.')
        calls = _of(_records(str(tmp_path)), 'call')
        assert [(c['outcome'], c['images'], c['image_bytes']) for c in calls] == [
            ('accepted', 2, len(PNG.data) + len(JPEG.data)),
            ('transient', 2, len(PNG.data) + len(JPEG.data))]

    def test_check_script_knows_the_fields(self, tmp_path):
        path = ROOT / 'scripts' / 'verify' / 'run_records_check.py'
        spec = importlib.util.spec_from_file_location('scripts.verify.run_records_check', path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        record = self._call(tmp_path, images=[PNG])
        record['segment'] = 's1'
        record['attempt'] = 1
        assert module.record_problems(record, {'s1'}) == []
        assert module.record_problems({**record, 'images': 'x'}, {'s1'}) == ['images: wrong type']
        assert module.record_problems({**record, 'images': 0}, {'s1'}) == ['images: wrong type']
        assert os.path.exists(events.events_path(str(tmp_path)))


def test_model_api_images_per_backend():
    """`GET …/model` lists each backend's models with their own `images`."""
    from src.core.translator import available_backends
    images = {b['name']: {m['alias']: m['images'] for m in b['models']}
              for b in available_backends()}
    assert not any(images['copilot-cli'].values())
    assert not any(images['claude-cli'].values())
    assert images['copilot-sdk']['claude-sonnet-5.5'] is True
    assert images['copilot-sdk']['grok-4.6'] is False
