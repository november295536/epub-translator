"""Image input (LLMRequest.images): only copilot-sdk sends images, for the
models whose ModelInfo has `images`; the CLI backends refuse them before
starting a process; the event record keeps their count and size only."""

import base64
import importlib.util
import json
import os
import threading
from pathlib import Path

import pytest

import src.llm.cli as cli
from src.core import events
from src.core.events import RunEvents
from src.core.stats import shape_problem
from src.llm import BackendUnavailableError, Capabilities, Image, LLMRequest, Message, ModelInfo
from src.llm.claude_cli import ClaudeCLI
from src.llm.copilot_cli import MODELS, CopilotCLI
from src.llm.copilot_sdk import IMAGES_REFUSED_MESSAGE, CopilotSDK
from src.llm.fake import FakeBackend
from tests.test_copilot_sdk import client  # noqa: F401 - the fake SDK client fixture

ROOT = Path(__file__).resolve().parent.parent
PNG = Image(b'\x89PNG fake one', 'image/png')
JPEG = Image(b'\xff\xd8 two', 'image/jpeg')


def _req(model='claude-haiku-5.5', images=(), prompt='What does it show?'):
    return LLMRequest(system='', messages=[Message('user', prompt)], model=model, timeout=30,
                      images=list(images))


class TestDefaults:

    def test_request_without_images(self):
        assert _req().images == []
        # Not shared between requests
        a, b = _req(), _req()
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
        without = {m.alias for m in MODELS if not m.images}
        assert without == {'gemini-4-argon', 'gemini-3.8-flash', 'grok-4.6'}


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
    def test_model_without_images_refused_before_any_call(self, client, model):  # noqa: F811
        with pytest.raises(BackendUnavailableError) as raised:
            CopilotSDK().complete(_req(model=model, images=[PNG]), threading.Event())
        assert str(raised.value) == f'{IMAGES_REFUSED_MESSAGE}：{model}'
        assert client.starts == 0 and client.sessions == []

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
        assert record['images'] == 2
        assert record['image_bytes'] == len(PNG.data) + len(JPEG.data)
        assert 'PNG' not in json.dumps(record)
        assert shape_problem(record) is None

    @pytest.mark.parametrize('images', [None, []])
    def test_left_out_without_images(self, tmp_path, images):
        record = self._call(tmp_path, images=images)
        assert 'images' not in record and 'image_bytes' not in record

    @pytest.mark.parametrize('key', ['images', 'image_bytes'])
    def test_typed(self, key):
        record = {'v': 1, 'ts': 't', 'run': 'r', 'event': 'call'}
        assert shape_problem({**record, key: 3}) is None
        assert shape_problem({**record, key: '3'}) == f'{key}: wrong type'
        assert shape_problem({**record, key: True}) == f'{key}: wrong type'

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
        assert os.path.exists(events.events_path(str(tmp_path)))
