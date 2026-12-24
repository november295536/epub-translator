"""The conversion stage in the web (plan/05-pdf2epub.md section 8): upload →
create → convert (background task) → review → generate → translate, through
the JSON API. PDFs from tests/pdf_fixtures.py, a Docling stub, FakeBackend."""

import io
import json
import os
import threading

import pytest

from src.core.project import ProjectManager
from src.llm import AuthError, CancelledError, RateLimitError
from src.llm.fake import FakeBackend
from src.pdf import calls as calls_mod
from src.pdf import extract as extract_mod
from src.pdf import pipeline
from src.pdf import project as pp
from src.pdf.xhtml import preview_html
from src.web.blueprints import projects as projects_blueprint
from src.web.conversion_tasks import ConversionTask, conversions
from src.web.server import create_app
from src.web.tasks import TaskManager

from tests import pdf_fixtures as pf
from tests.conftest import echo_reply

API = '/api/projects/book/conversion'
WAIT = 20


class HeldBackend(FakeBackend):
    """Holds the calls of the pages in `hold` until they are cancelled;
    `held` is set once one of them runs."""

    def __init__(self, hold, **kwargs):
        super().__init__(responder=pf.responder(**kwargs))
        self.hold, self.held = set(hold), threading.Event()

    def complete(self, request, cancel):
        if pf.page_of(request) in self.hold:
            self.held.set()
            assert cancel.wait(WAIT)
            raise CancelledError('cancelled')
        return super().complete(request, cancel)


@pytest.fixture(autouse=True)
def pdf_stage(monkeypatch):
    monkeypatch.setattr(calls_mod, 'BACKOFF_SECONDS', (0, 0, 0))
    monkeypatch.setattr(extract_mod, 'run_docling', lambda pdf: pf.stub_docling())
    monkeypatch.setattr(projects_blueprint, 'missing_requirements', lambda: [])


@pytest.fixture
def backend(monkeypatch):
    """`backend(fake)`: the backend of the next conversion runs."""
    def use(fake):
        monkeypatch.setattr(pipeline, 'make_backend', lambda _provider: fake)
        return fake
    use(FakeBackend(responder=pf.responder()))
    return use


@pytest.fixture
def client(tmp_path, backend):
    app = create_app(projects_dir=str(tmp_path / 'projects'))
    app.config['TESTING'] = True
    TaskManager._instance = None
    with app.test_client() as client:
        yield client
    for task in list(conversions._tasks.values()):
        task.cancel.set()
        assert task.done.wait(WAIT)
    conversions._tasks.clear()
    TaskManager._instance = None


@pytest.fixture
def project(tmp_path):
    return str(tmp_path / 'projects' / 'book')


def _upload(client, tmp_path):
    with open(pf.make_book(str(tmp_path / 'book.pdf')), 'rb') as f:
        response = client.post('/api/upload', data={'file': (io.BytesIO(f.read()), 'book.pdf')})
    assert response.status_code == 200, response.get_json()
    return response.get_json()


def _create(client, tmp_path, **body):
    path = _upload(client, tmp_path)['path']
    response = client.post('/api/projects', json={'epub_path': path, **body})
    assert response.status_code == 200, response.get_json()
    return path


def _ended(project):
    task = conversions.get(project)
    assert task.done.wait(WAIT)
    return task.view()


@pytest.fixture
def converted(client, tmp_path, project):
    _create(client, tmp_path)
    assert _ended(project)['state'] == 'completed'
    return project


def _statuses(client):
    return {p['n']: p['status'] for p in client.get(API).get_json()['pages']}


def _echo():
    return pf.use_translator(FakeBackend(responder=lambda r: echo_reply(r.messages[0].content)))


def _translated(name='book'):
    task = TaskManager().get_task(name)
    for thread in [task._coordinator, *task._threads]:
        thread.join(WAIT)
    assert task.state == 'completed', task.error
    return task


def _start_translation_state(project):
    """One segment translated: the conversion is locked."""
    pm = ProjectManager(project)
    pm.load()
    seg = next(s for s in pm.data.segments if not s.passthrough)
    pm.mark_translated(seg.segment_id, '<p>譯</p>')
    pm.save()


# --- the whole flow ----------------------------------------------------------------

def test_upload_create_convert_review_generate_translate(client, tmp_path, project):
    upload = _upload(client, tmp_path)
    assert upload['kind'] == 'pdf'
    meta = client.post('/api/epub/metadata', json={'path': upload['path']}).get_json()
    assert meta == {'kind': 'pdf', 'title': 'A Sample Book', 'author': 'A. Writer', 'pages': 5, 'has_text': True,
                    'has_outline': True, 'project_name': 'book', 'project_exists': False}
    created = client.post('/api/projects', json={
        'epub_path': upload['path'], 'after': 'review',
        'settings': {'workers': 2, 'check_effort': 'low', 'title': 'Another Title', 'pages': 'all'}}).get_json()
    assert (created['status'], created['kind'], created['name']) == ('ok', 'pdf', 'book')
    assert created['title'] == 'Another Title' and not os.path.exists(upload['path'])
    assert _ended(project)['state'] == 'completed'

    data = client.get(API).get_json()
    assert (data['stage'], data['locked'], data['after'], data['epub_ready']) == ('review', False, 'review', False)
    assert data['pages'] == [{'n': n, 'status': 'ok'} for n in range(1, 6)] and data['counts'] == {'ok': 5}
    assert data['settings']['workers'] == 2 and data['settings']['check_effort'] == 'low'
    assert data['structure'] == {'kind': 'outline', 'headings': 2}
    assert data['tokens'] == {'in': 11000, 'out': 1100, 'calls': 11}
    assert client.get(f'{API}/epub').status_code == 404
    # not generated: in the list and in the project data all the same
    listed, = client.get('/api/projects').get_json()
    assert (listed['kind'], listed['stage'], listed['title']) == ('pdf', 'review', 'Another Title')
    assert listed['conversion'] == {'state': 'completed', 'pages': 5, 'done': 5, 'counts': {'ok': 5}, 'redo': 0, 'flagged': 0}
    assert client.get('/api/projects/book').get_json()['stage'] == 'review'

    with _echo():
        generated = client.post(f'{API}/generate', json={'start_translation': True, 'workers': 2})
        assert generated.status_code == 200, generated.get_json()
        _translated()
    generated = generated.get_json()
    assert generated['stage'] == 'generated' and generated['translation']['workers'] == 2
    data = client.get(API).get_json()
    assert data['locked'] and data['epub_ready']
    epub = client.get(f'{API}/epub')
    assert epub.data[:2] == b'PK' and 'book.epub' in epub.headers['Content-Disposition']
    listed, = client.get('/api/projects').get_json()
    assert listed['kind'] == 'pdf' and listed['locked'] and listed['total'] > 0


def test_the_stream_gives_a_snapshot_then_the_events_and_ends(client, backend, converted):
    held = backend(HeldBackend({2}))
    client.post(f'{API}/start', json={'redo': [2, 3], 'after': 'review'})
    assert held.held.wait(WAIT)
    stream = client.get(f'{API}/stream').response
    lines = [next(iter(stream))]
    assert client.post(f'{API}/pause').status_code == 200
    lines += list(stream)
    events = [(part.split('\n')[0][7:], json.loads(part.split('\ndata: ')[1]))
              for part in (x.decode() if isinstance(x, bytes) else x for x in lines) if part.startswith('event')]
    assert events[0][0] == 'snapshot' and events[0][1]['task']['state'] == 'running'
    name, last = events[-1]
    assert name == 'state' and last['state'] == 'paused' and not last['ending']
    # nothing runs: the snapshot alone
    assert len(list(client.get(f'{API}/stream').response)) == 1


def test_task_events_tell_steps_and_pages(client, converted):
    events = conversions.get(converted).progress.get_all()
    steps = [e['data']['step'] for e in events if e['event'] == 'step' and not e['data']['message']]
    assert steps == ['probe', 'extract', 'structure', 'pages', 'generate']
    assert sorted(e['data']['n'] for e in events if e['event'] == 'page') == [1, 2, 3, 4, 5]
    assert events[-1]['event'] == 'state' and events[-1]['data']['state'] == 'completed'


# --- pause and resume ------------------------------------------------------------------

def test_pause_keeps_the_pages_done_and_start_resumes(client, tmp_path, project, backend):
    held = backend(HeldBackend({4, 5}))
    _create(client, tmp_path, settings={'workers': 1}, after='translate')
    assert held.held.wait(WAIT)      # one worker, pages in order: 1–3 are done
    assert client.post(f'{API}/start', json={}).status_code == 409   # one at a time
    assert client.post(f'{API}/pause').get_json()['task']['state'] == 'paused'
    assert _ended(project) == {'state': 'paused', 'ending': False, 'error': None, 'resume_in': None,
                               'step': 'pages', 'message': None, 'todo': []}
    data = client.get(API).get_json()
    assert (data['stage'], data['after']) == ('converting', 'translate')
    assert data['counts'] == {'ok': 3, 'pending': 2}
    assert client.post(f'{API}/generate', json={}).status_code == 400
    assert client.post(f'{API}/pause').status_code == 200            # again: no change

    conversions._tasks.clear()       # as after a server restart: idle, resumable
    assert client.get(API).get_json()['task']['state'] == 'idle'
    assert client.post(f'{API}/pause').status_code == 409
    fake = backend(FakeBackend(responder=pf.responder()))
    with _echo():
        assert client.post(f'{API}/start', json={}).status_code == 200
        assert _ended(project)['state'] == 'completed'
        _translated()                # what was chosen at creation still holds
    assert sorted({pf.page_of(r) for r in fake.requests}) == [4, 5]


def test_an_expired_login_pauses_with_the_message(client, tmp_path, project, backend):
    backend(FakeBackend(responder=lambda request: AuthError('login expired')))
    _create(client, tmp_path)
    task = _ended(project)
    assert (task['state'], task['error']) == ('paused', 'login expired')
    backend(FakeBackend(responder=pf.responder()))
    client.post(f'{API}/start', json={})
    assert _ended(project)['error'] is None and client.get(API).get_json()['stage'] == 'review'


def test_a_rate_limit_shows_the_wait_and_a_pause_ends_it(client, tmp_path, project, backend):
    told = threading.Event()
    observe = ConversionTask.observe

    def spy(self, event, data):
        observe(self, event, data)
        if event == 'rate_limit':
            told.set()
    with pytest.MonkeyPatch.context() as m:
        m.setattr(ConversionTask, 'observe', spy)
        backend(FakeBackend(responder=lambda request: RateLimitError('limit')))
        _create(client, tmp_path)
        assert told.wait(WAIT)
        task = client.get(API).get_json()['task']
        assert task['state'] == 'running' and task['resume_in'] > 0
        client.post(f'{API}/pause')
        assert _ended(project)['state'] == 'paused'


# --- after="translate" --------------------------------------------------------------------

def test_after_translate_generates_and_translates(client, tmp_path, project):
    with _echo():
        _create(client, tmp_path, after='translate')
        assert _ended(project)['state'] == 'completed'
        assert _translated().total > 0
    assert pp.stage(project) == 'generated' and pp.translation_started(project)


def test_after_translate_stops_at_review_on_a_failed_page(client, tmp_path, project, backend):
    backend(FakeBackend(responder=pf.responder(rebuilt={**pf.REBUILT, 4: '<div>never right</div>'})))
    _create(client, tmp_path, after='translate')
    task = _ended(project)
    assert task['state'] == 'completed' and '1 頁轉換失敗' in task['message']
    data = client.get(API).get_json()
    assert (data['stage'], data['after']) == ('review', 'review') and data['counts'] == {'ok': 4, 'failed': 1}
    assert TaskManager().get_task('book') is None
    page = client.get(f'{API}/pages/4').get_json()
    assert page['status'] == 'failed' and 'div' in page['gate_problems'][0]
    assert client.get(f'{API}/pages/2').get_json()['next_flagged'] == 4
    # a redo of that page stops at the review too
    backend(FakeBackend(responder=pf.responder()))
    client.post(f'{API}/pages/4/redo', json={})
    assert _ended(project)['state'] == 'completed' and pp.stage(project) == 'review'


# --- the translation settings of the generated project ---------------------------------------

def _model(project):
    data = ProjectManager(project).load()
    return data.backend, data.model, data.effort


def test_the_first_generate_takes_the_default_and_later_ones_keep_the_projects(client, converted):
    assert client.get(API).get_json()['translation'] == {
        'backend': 'copilot', 'model': 'gpt-6.2-sol', 'effort': 'low'}
    assert client.post(f'{API}/generate', json={}).status_code == 200
    assert _model(converted) == ('copilot', 'gpt-6.2-sol', None)
    client.put('/api/projects/book/model', json={'model': 'gpt-6.1-sol', 'effort': 'high'})   # by hand
    chosen = {'backend': 'copilot', 'model': 'gpt-6.1-sol', 'effort': 'high'}
    assert client.get(API).get_json()['translation'] == chosen
    assert client.post(f'{API}/generate', json={}).status_code == 200
    assert _model(converted) == tuple(chosen.values())
    # named by generate: those
    assert client.post(f'{API}/generate', json={'translation': {'model': 'claude-opus-5.5'}}).status_code == 200
    assert _model(converted) == ('copilot', 'claude-opus-5.5', 'high')


def test_a_chosen_model_reaches_the_automatic_translation(client, tmp_path, project, backend):
    held = backend(HeldBackend({1, 2, 3, 4, 5}))
    _create(client, tmp_path, after='translate', translation={'backend': 'claude', 'model': 'opus'})
    assert held.held.wait(WAIT)
    client.post(f'{API}/pause')
    _ended(project)
    assert client.get(API).get_json()['translation']['model'] == 'opus'
    backend(FakeBackend(responder=pf.responder()))
    with _echo():
        client.post(f'{API}/start', json={'translation': {'effort': 'high'}})   # the model stays chosen
        assert _ended(project)['state'] == 'completed'
        _translated()
    assert _model(project) == ('claude', 'opus', 'high')
    assert pp.read_state(project)['translation'] is None      # used up: the project's own count now


def test_a_refused_translation_setting_changes_nothing(client, tmp_path, project, converted):
    state = open(os.path.join(project, 'conversion', 'state.json')).read()
    path = _upload(client, tmp_path)['path']
    for bad in ({'model': 'gpt-4'}, {'backend': 'none'}, {'model': 'grok-4.7', 'effort': 'max'}, {'timeout': '9'}, 'x'):
        for url in (f'{API}/start', f'{API}/generate'):
            assert client.post(url, json={'translation': bad}).status_code == 400, bad
        created = client.post('/api/projects', json={'epub_path': path, 'project_name': 'other', 'translation': bad})
        assert created.status_code == 400
    assert open(os.path.join(project, 'conversion', 'state.json')).read() == state
    assert not ProjectManager(project).exists()
    assert not os.path.exists(os.path.join(os.path.dirname(project), 'other'))


# --- review of a page -----------------------------------------------------------------------

def test_a_page_with_its_image_and_figures(client, converted):
    page = client.get(f'{API}/pages/5').get_json()
    assert page['xhtml'] == pf.REBUILT[5] and page['pages'] == 5 and page['issues'] == []
    url = f'{API}/figures/fig-0005-1.png'
    assert f'src="{url}"' in page['html']
    assert client.get(url).data.startswith(b'\x89PNG')
    assert client.get(f'{API}/pages/5/image').data.startswith(b'\x89PNG')
    fixed = client.get(f'{API}/pages/2').get_json()
    assert fixed['issues'] == [pf.ISSUE_2] and fixed['fixed']
    for missing in (f'{API}/pages/6', f'{API}/pages/6/image', f'{API}/pages/0'):
        assert client.get(missing).status_code == 404


@pytest.mark.parametrize('name', ['../state.json', '..%2Fstate.json', '..%2F..%2Fsource.pdf',
                                  '%2Fetc%2Fpasswd', '..', 'none.png'])
def test_no_path_out_of_the_figures(client, converted, name):
    assert client.get(f'{API}/figures/{name}').status_code == 404


def test_edit_approve_and_the_gate(client, converted):
    refused = client.put(f'{API}/pages/3', json={'xhtml': '<div onclick="x()">no</div>'})
    assert refused.status_code == 422 and any('div' in p for p in refused.get_json()['problems'])
    assert _statuses(client)[3] == 'ok'
    edited = client.put(f'{API}/pages/3', json={'xhtml': '<p>Edited text.</p>'}).get_json()
    assert (edited['status'], edited['html']) == ('edited', '<p>Edited text.</p>')
    assert client.post(f'{API}/pages/2/approve').get_json()['status'] == 'approved'
    assert client.put(f'{API}/pages/3', json={}).status_code == 400


def test_redo_with_a_note(client, backend, converted):
    fake = backend(FakeBackend(responder=pf.responder()))
    response = client.post(f'{API}/pages/3/redo', json={'note': 'Mind the table.'})
    assert response.status_code == 200 and response.get_json()['task']['state'] in ('running', 'completed')
    assert _ended(converted)['state'] == 'completed'
    assert {pf.page_of(r) for r in fake.requests} == {3}
    assert 'Mind the table.' in fake.requests[0].messages[0].content
    assert client.get(f'{API}/pages/3').get_json()['note'] == 'Mind the table.'
    assert client.post(f'{API}/pages/9/redo', json={}).status_code == 400
    assert client.post(f'{API}/start', json={'settings': {'check_model': 'gpt-4'}}).status_code == 400
    assert client.post(f'{API}/start', json={'settings': {'workers': 'many'}}).status_code == 400


def test_structure_edit(client, converted):
    data = client.get(f'{API}/structure').get_json()
    assert data['kind'] == 'outline' and [e['title'] for e in data['entries']] == ['Chapter One', 'Chapter Two']
    data['entries'][1]['title'] = 'Chapter 2'
    saved = client.put(f'{API}/structure', json={'entries': data['entries']}).get_json()
    assert saved['stage'] == 'converting' and saved['entries'][1]['title'] == 'Chapter 2'
    assert client.put(f'{API}/structure', json={'entries': [{'level': 9, 'title': 'x'}]}).status_code == 400


def test_preview_cannot_run_script():
    html = preview_html(
        '<p onclick="x()" class="cont evil">a<script>alert(1)</script><a href="javascript:x()">b</a>'
        '<a href="https://example.org/">c</a><img src="fig-0001-1" onerror="x()"/><img src="http://e.org/x"/></p>'
        '<iframe src="x"/><svg xmlns="http://www.w3.org/2000/svg"><p>d</p></svg><!-- <b>x</b> --><td/>',
        {'fig-0001-1': '/f.png'}.get)
    assert html == ('<p class="cont">aalert(1)<a>b</a><a href="https://example.org/" target="_blank" '
                    'rel="noopener noreferrer">c</a><img src="/f.png"><img></p>d<td></td>')
    assert preview_html('<p>open <script>', {}.get) == '<pre>&lt;p&gt;open &lt;script&gt;</pre>'


# --- locks and refusals ----------------------------------------------------------------------

def test_everything_is_locked_once_translation_started(client, converted):
    assert client.post(f'{API}/generate', json={}).get_json()['translation'] is None
    _start_translation_state(converted)
    entries = client.get(f'{API}/structure').get_json()['entries']
    for method, path, body in (('put', '/pages/1', {'xhtml': '<p>x</p>'}), ('post', '/pages/1/approve', {}),
                               ('post', '/pages/1/redo', {}), ('post', '/start', {}), ('post', '/generate', {}),
                               ('put', '/structure', {'entries': entries[:1]})):
        response = getattr(client, method)(API + path, json=body)
        assert response.status_code == 409 and response.get_json()['locked'], path
    assert client.get(API).get_json()['locked'] and client.get(f'{API}/pages/1').get_json()['locked']


def test_delete_during_a_conversion_is_refused(client, tmp_path, project, backend):
    held = backend(HeldBackend({1, 2, 3, 4, 5}))
    _create(client, tmp_path)
    assert held.held.wait(WAIT)
    assert client.delete('/api/projects/book').status_code == 409
    assert client.put(f'{API}/pages/1', json={'xhtml': '<p>x</p>'}).status_code == 409
    client.post(f'{API}/pause')
    _ended(project)
    assert client.delete('/api/projects/book').status_code == 200
    assert not os.path.exists(project) and conversions.get(project) is None


def test_create_refusals(client, tmp_path, project, monkeypatch, converted):
    path = _upload(client, tmp_path)['path']
    assert client.post('/api/epub/metadata', json={'path': path}).get_json()['project_exists']
    assert client.post('/api/projects', json={'epub_path': path}).status_code == 409   # never replaced
    for body in ({'settings': {'rebuild_model': 'gpt-4'}}, {'settings': {'dpi': 100}}, {'after': 'later'}):
        response = client.post('/api/projects', json={'epub_path': path, 'project_name': 'other', **body})
        assert response.status_code == 400
        assert not os.path.exists(os.path.join(os.path.dirname(project), 'other'))
    bad = tmp_path / 'bad.pdf'
    bad.write_bytes(b'not a PDF')
    for url, key in (('/api/epub/metadata', 'path'), ('/api/projects', 'epub_path')):
        assert client.post(url, json={key: str(bad)}).status_code == 400
    monkeypatch.setattr(projects_blueprint, 'missing_requirements', lambda: ['docling'])
    response = client.post('/api/upload', data={'file': (io.BytesIO(b'%PDF'), 'x.pdf')})
    assert response.status_code == 400 and 'requirements-pdf.txt' in response.get_json()['error']


def test_not_a_pdf_project_is_404(client, tmp_path):
    os.makedirs(tmp_path / 'projects' / 'epub')
    for name in ('epub', 'none'):
        response = client.get(f'/api/projects/{name}/conversion')
        assert response.status_code == 404 and response.get_json()['error']


def test_models(client, converted):
    data = client.get('/api/conversion/models').get_json()
    copilot, claude = data['providers']
    assert (copilot['name'], claude['name']) == ('copilot', 'claude')
    assert all(m['images'] for m in claude['models']) and claude['page_model'] == 'opus'
    models = {m['alias']: m for m in copilot['models']}
    assert data['defaults']['rebuild_provider'] == data['defaults']['check_provider'] == 'copilot'
    assert models[data['defaults']['rebuild_model']]['images']
    assert 'high' in models[data['defaults']['check_model']]['efforts']


def test_no_book_text_in_the_event_record(client, converted):
    events = open(os.path.join(converted, 'conversion', 'events.jsonl'), encoding='utf-8').read()
    assert 'run_end' in events and 'Sample' not in events and 'Chapter' not in events


# --- pull request review, round 1 ---------------------------------------------------------

def test_a_redo_never_leads_to_an_automatic_translation(client, tmp_path, project, backend):
    fake = backend(HeldBackend({3}))
    _create(client, tmp_path, after='translate')
    assert fake.held.wait(WAIT)
    client.post(f'{API}/pause')
    _ended(project)
    backend(FakeBackend(responder=pf.responder()))
    assert client.post(f'{API}/pages/1/redo', json={}).status_code == 200
    assert _ended(project)['state'] == 'completed'
    data = client.get(API).get_json()
    assert (data['stage'], data['after']) == ('review', 'review')
    assert TaskManager().get_task('book') is None


def test_exported_book_with_a_relative_projects_directory(tmp_path, monkeypatch, client):
    """`translate.py review` passes one; Flask resolves it elsewhere."""
    output = tmp_path / 'projects' / 'book' / 'output'
    output.mkdir(parents=True)
    (output / 'book.epub').write_bytes(b'x')
    monkeypatch.chdir(tmp_path)
    relative = create_app(projects_dir='projects').test_client()
    assert relative.get('/api/projects/book/download/book.epub').data == b'x'


# --- round 2 ------------------------------------------------------------------------------

def test_a_range_past_the_end_creates_nothing(client, tmp_path, project):
    upload = _upload(client, tmp_path)
    answer = client.post('/api/projects', json={'epub_path': upload['path'], 'settings': {'pages': '3-6'}})
    assert answer.status_code == 400 and '這本 PDF 有 5 頁' in answer.get_json()['error']
    assert not os.path.exists(project)
