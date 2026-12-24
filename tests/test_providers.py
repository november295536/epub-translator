"""Providers (copilot, claude): stored names of every age, the default of new
projects, the CLI option, and the provider of each role of a PDF page."""

import json
import os

import pytest
from click.testing import CliRunner

import src.llm as llm
import translate
from src.core.create import create_project
from src.core.events import RunEvents
from src.core.project import ProjectManager, SettingError
from src.core.stats import project_stats
from src.llm import ModelInfo, claude_sdk
from src.llm.fake import FakeBackend
from src.pdf import pipeline
from src.pdf import project as pdf_project
from src.pdf import settings as pdf_settings
from src.web.server import create_app
from tests import pdf_fixtures as pf
from tests.test_pdf_pipeline import stub_docling  # noqa: F401 - a fixture
from tests.test_runtime import PROJECT, _make_project

OLD = [('claude-cli', 'claude'), ('copilot-cli', 'copilot'), ('copilot-sdk', 'copilot'),
       ('claude', 'claude'), ('copilot', 'copilot')]


def _raw(path):
    with open(os.path.join(path, 'project.json'), encoding='utf-8') as f:
        return json.load(f)


def _write(path, raw):
    with open(os.path.join(path, 'project.json'), 'w', encoding='utf-8') as f:
        json.dump(raw, f)


# --- projects ----------------------------------------------------------------

@pytest.mark.parametrize('stored, name', OLD)
def test_stored_name_is_mapped_on_load(tmp_path, stored, name):
    path = _make_project(tmp_path, n=1)
    _write(path, {**_raw(path), 'backend': stored, 'model': 'opus'})
    pm = ProjectManager(path)
    assert pm.load().backend == name and pm.call_settings().provider == name
    pm.save()
    assert _raw(path)['backend'] == name


def test_a_project_that_names_none_stays_claude(tmp_path):
    path = _make_project(tmp_path, n=1)
    assert 'backend' not in _raw(path)
    pm = ProjectManager(path)
    pm.load()
    assert pm.call_settings().provider == 'claude'
    pm.save()
    assert 'backend' not in _raw(path)


def test_new_project_names_copilot(tmp_path, sample_epub):
    create_project(str(tmp_path / 'p'), sample_epub)
    raw = _raw(str(tmp_path / 'p'))
    assert (raw['backend'], raw['model'], raw.get('effort')) == ('copilot', 'gpt-6.2-sol', None)


def test_new_project_with_a_choice(tmp_path, sample_epub):
    path = str(tmp_path / 'p')
    create_project(path, sample_epub, {'backend': 'claude', 'effort': 'high'})
    raw = _raw(path)
    assert (raw['backend'], raw['model'], raw['effort']) == ('claude', 'sonnet', 'high')
    with pytest.raises(SettingError):   # the project there stays as it was
        create_project(path, sample_epub, {'backend': 'copilot', 'model': 'opus'})
    assert _raw(path) == raw and sorted(os.listdir(path)) == ['project.json', 'project.lock', 'source.epub']


def test_web_creates_with_the_choice(tmp_path, sample_epub):
    client = create_app(projects_dir=str(tmp_path / 'projects')).test_client()

    def create(name, **body):
        return client.post('/api/projects', json={'epub_path': sample_epub, 'project_name': name, **body})
    assert create('a').status_code == 200
    assert client.get('/api/projects/a/model').get_json()['backend'] == 'copilot'
    assert create('b', translation={'backend': 'claude', 'model': 'opus', 'effort': 'max'}).status_code == 200
    answer = client.get('/api/projects/b/model').get_json()
    assert (answer['backend'], answer['current'], answer['effort']) == ('claude', 'opus', 'max')
    for bad in ({'backend': 'copilot', 'model': 'opus'}, {'backend': 'nope'}, {'provider': 'x'}):
        assert create('c', translation=bad).status_code == 400
    assert not os.path.exists(tmp_path / 'projects' / 'c')


# --- the CLI option ------------------------------------------------------------

@pytest.mark.parametrize('option', ['--provider', '--backend', '-b'])
@pytest.mark.parametrize('given, name', OLD[:3] + [('copilot', 'copilot')])
def test_cli_names(tmp_path, option, given, name):
    path = _make_project(tmp_path, n=1)
    result = CliRunner().invoke(translate.cli, ['model', 'set', option, given, '-m',
                                                'opus' if name == 'claude' else 'gpt-6.1-sol', '-p', path])
    assert result.exit_code == 0 and f'（{name}）' in result.output
    assert CliRunner().invoke(translate.cli, ['model', 'show', '-p', path]).output.startswith(f'供應商：{name}\n')


# --- event records -------------------------------------------------------------

def test_stats_reads_old_names(tmp_path):
    events = RunEvents(str(tmp_path), 'cli')
    os.makedirs(tmp_path / 'log', exist_ok=True)
    for name in ('claude-cli', 'copilot-cli', 'copilot-sdk', 'copilot'):
        events.call(kind='request', backend=name, model='m', effort='low', timeout=180, seconds=1.0,
                    outcome='accepted', segment='s1', attempt=1)
    stats = project_stats(str(tmp_path), None, None)
    assert [(g['backend'], g['calls']) for g in stats['models']] == [('claude', 1), ('copilot', 3)]


# --- the roles of a PDF page -----------------------------------------------------

class BlindClaude(FakeBackend):
    """Claude if none of its models took images."""
    name, label, default_model = 'claude', 'Claude', 'sonnet'

    def list_models(self):
        return [ModelInfo('sonnet', 'Sonnet', '', ('low', 'high'))]


def test_conversion_defaults_and_old_settings():
    s = pdf_settings.merge(None, {})
    assert (s['rebuild_provider'], s['check_provider']) == ('copilot', 'copilot')
    old = {k: v for k, v in s.items() if not k.endswith('_provider')}
    old['rebuild_model'] = 'claude-opus-5.5'
    assert pdf_settings.merge(old, {}) == {**s, 'rebuild_model': 'claude-opus-5.5'}   # the stored model is kept
    assert pdf_settings.read({**old, 'check_provider': 'copilot-sdk'})['check_provider'] == 'copilot'


def test_a_provider_without_images_is_refused(monkeypatch):
    monkeypatch.setitem(llm.BACKENDS, 'claude', BlindClaude)
    with pytest.raises(pdf_settings.SettingError, match='rebuild provider: Claude 目前不支援圖片'):
        pdf_settings.merge(None, {'rebuild_provider': 'claude'})
    with pytest.raises(pdf_settings.SettingError, match="check provider: 'nope'"):
        pdf_settings.merge(None, {'check_provider': 'nope'})


def test_provider_of_a_role(monkeypatch):
    s = pdf_settings.merge(None, {'check_provider': 'claude'})
    assert pdf_settings.role_call(s, 'check') == {'provider': 'claude', 'model': 'opus', 'effort': 'high'}
    assert pdf_settings.role_default('rebuild', 'claude')['rebuild_model'] == 'opus'
    assert pdf_settings.role_call(s, 'rebuild')['provider'] == 'copilot'
    # back: the role's default; the same provider named again changes nothing
    assert pdf_settings.merge(s, {'check_provider': 'copilot'})['check_model'] == 'gpt-6.2-sol'
    low = pdf_settings.merge(s, {'check_effort': 'low'})
    assert pdf_settings.merge(low, {'check_provider': 'claude'}) == low
    with pytest.raises(pdf_settings.SettingError, match='not a model of claude'):
        pdf_settings.merge(s, {'check_model': 'gpt-6.2-sol'})
    monkeypatch.setattr(claude_sdk, 'MODELS', [ModelInfo('opus', 'Opus', '', ('high',), images=True),
                                               ModelInfo('blind', 'Blind', '', ('high',))])
    with pytest.raises(pdf_settings.SettingError, match='image input'):
        pdf_settings.merge(s, {'check_model': 'blind'})


def test_the_digest_holds_a_provider_only_when_it_is_not_copilot():
    s = pdf_settings.merge(None, {})
    assert set(pdf_settings.page_settings(s)) == set(pdf_settings.PAGE_KEYS) == {
        'rebuild_model', 'rebuild_effort', 'check_model', 'check_effort', 'dpi', 'diff_list'}
    other = pdf_settings.page_settings(pdf_settings.merge(None, {'check_provider': 'claude'}))
    assert other['check_provider'] == 'claude' and 'rebuild_provider' not in other


def test_each_role_calls_its_own_provider(tmp_path, stub_docling, monkeypatch):  # noqa: F811
    fakes = {name: FakeBackend(responder=pf.responder()) for name in ('copilot', 'claude')}
    monkeypatch.setattr(pipeline, 'make_backend', fakes.get)
    pipeline.run(pf.make_book(str(tmp_path / 'book.pdf')), str(tmp_path / 'work'),
                 overrides={'check_provider': 'claude'})
    assert {pf.kind_of(r) for r in fakes['claude'].requests} == {'check'}
    assert {pf.kind_of(r) for r in fakes['copilot'].requests} == {'rebuild', 'fix'}
    with open(tmp_path / 'work' / 'events.jsonl', encoding='utf-8') as f:
        records = [json.loads(line) for line in f]
    assert {(r['kind'], r['backend']) for r in records if r['event'] == 'call'} == {
        ('rebuild', 'copilot'), ('fix', 'copilot'), ('check', 'claude')}
    start = records[0]
    assert (start['backend'], start['check_backend']) == ('copilot', 'claude')


def test_a_waiting_choice_of_a_model_no_longer_offered(tmp_path):
    project = str(tmp_path / 'p')
    pdf_project.create(pf.make_book(str(tmp_path / 'book.pdf')), project, translation={'model': 'gpt-6.1-sol'})
    path = os.path.join(project, 'conversion', 'state.json')
    with open(path, encoding='utf-8') as f:
        state = json.load(f)
    assert state['translation'] == {'backend': 'copilot', 'model': 'gpt-6.1-sol', 'effort': 'low'}
    state['translation'].update(backend='copilot-sdk', model='grok-4.6')
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(state, f)
    assert pdf_project.next_translation(project) == {'backend': 'copilot', 'model': 'grok-4.6', 'effort': None}


def test_pdf_flags(tmp_path, stub_docling, monkeypatch):  # noqa: F811
    book, project = pf.make_book(str(tmp_path / 'book.pdf')), str(tmp_path / 'p')
    pdf_project.create(book, project)
    fakes = {name: FakeBackend(responder=pf.responder()) for name in ('copilot', 'claude')}
    monkeypatch.setattr(pipeline, 'make_backend', fakes.get)
    result = CliRunner().invoke(translate.cli, ['pdf', 'convert', '-p', project, '--check-provider', 'claude'])
    assert result.exit_code == 0, result.output
    assert {r.model for r in fakes['claude'].requests} == {'opus'}
    monkeypatch.setitem(llm.BACKENDS, 'claude', BlindClaude)
    result = CliRunner().invoke(translate.cli, ['pdf2epub', book, '--work', str(tmp_path / 'w'),
                                                '--check-provider', 'claude'])
    assert result.exit_code == 2 and '目前不支援圖片' in result.output


def test_page_model_of_a_provider(tmp_path):
    client = create_app(projects_dir=str(tmp_path)).test_client()
    providers = client.get('/api/conversion/models').get_json()['providers']
    assert [(p['name'], p['page_model']) for p in providers] == [('copilot', 'gpt-6.2-sol'), ('claude', 'opus')]
    assert all(m['images'] for p in providers for m in p['models'])


def test_page_names_the_providers(tmp_path):
    _make_project(tmp_path, n=1)
    client = create_app(projects_dir=str(tmp_path)).test_client()
    html = client.get(f'/project/{PROJECT}/stats').get_data(as_text=True)
    assert 'const PROVIDER_LABELS = {"claude": "Claude", "copilot": "Copilot"}' in html
