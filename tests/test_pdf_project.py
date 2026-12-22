"""A PDF book as a translation project (plan/05-pdf2epub.md section 7):
conversion stage → review → generate (the shared creation of `init`) →
translate → export; the conversion locked once translation started; the
operations the web will use (page edit/approve, structure edit, redo with a
note); the CLI. PDFs from tests/pdf_fixtures.py, a Docling stub,
FakeBackend."""

import json
import os

import pytest
from click.testing import CliRunner

from src.core import create as create_mod
from src.core import proclog
from src.core.project import ProjectLock, ProjectLockedError, ProjectManager, SegmentStatus
from src.llm.fake import FakeBackend
from src.pdf import calls as calls_mod
from src.pdf import extract as extract_mod
from src.pdf import pipeline
from src.pdf import project as pp
from src.web.server import create_app

from tests import pdf_fixtures as pf
from tests.conftest import echo_reply, hold_lock_in_child


@pytest.fixture(autouse=True)
def stub_docling(monkeypatch):
    monkeypatch.setattr(calls_mod, 'BACKOFF_SECONDS', (0, 0, 0))
    monkeypatch.setattr(extract_mod, 'run_docling', lambda pdf: pf.stub_docling())


@pytest.fixture
def book(tmp_path):
    return pf.make_book(str(tmp_path / 'book.pdf'))


@pytest.fixture
def converted(tmp_path, book):
    """A PDF project whose pages are converted (stage review)."""
    project = str(tmp_path / 'projects' / 'book')
    pp.create(book, project)
    pp.convert(project, backend=FakeBackend(responder=pf.responder()))
    return project


def _mark_one_translated(project):
    pm = ProjectManager(project)
    pm.load()
    seg = next(s for s in pm.data.segments if not s.passthrough)
    pm.mark_translated(seg.segment_id, '<p>譯</p>')
    pm.save()


def _echo_translator():
    return FakeBackend(responder=lambda request: echo_reply(request.messages[0].content))


# --- the whole flow -----------------------------------------------------------

def test_converting_review_generate_translate_export(tmp_path, book):
    from translate import cli
    project = str(tmp_path / 'projects' / 'book')
    pp.create(book, project)
    assert pp.stage(project) == 'converting'
    assert os.path.isfile(os.path.join(project, 'source.pdf'))
    assert not os.path.exists(os.path.join(project, 'conversion', 'source.pdf'))   # one copy only
    assert pp.status(project)['pages'] is None

    pp.convert(project, backend=FakeBackend(responder=pf.responder()))
    info = pp.status(project)
    assert (info['stage'], info['pages'], info['counts']) == ('review', 5, {'ok': 5})
    assert info['tokens_in'] == 11 * 1000 and info['calls'] == 11 and not info['project']
    assert os.path.isfile(os.path.join(project, 'conversion', 'report.html'))

    result, created = pp.generate(project)
    assert pp.stage(project) == 'generated' and result.pages == {'ok': 5}
    raw = json.load(open(os.path.join(project, 'project.json')))
    assert raw['schema'] == 2 and raw['epub_path'] == os.path.join(project, 'source.epub')
    assert created.metadata['title'] == 'A Sample Book'
    assert any(s.get('passthrough') for s in raw['segments'])   # the code without a comment

    with pf.use_translator(_echo_translator()):
        out = CliRunner().invoke(cli, ['start', '-p', project])
    assert out.exit_code == 0, out.output
    out = CliRunner().invoke(cli, ['export', '-p', project, '-f', 'chinese-only'])
    assert out.exit_code == 0, out.output
    assert os.listdir(os.path.join(project, 'output')) == ['book-chinese-only.epub']
    assert pp.status(project)['translation_started']


def test_generate_twice_before_translation_replaces_the_project(converted):
    pp.generate(converted)
    glossary = os.path.join(converted, 'glossary.json')
    with open(glossary, 'w') as f:
        f.write('{"terms": []}')
    events = os.path.join(converted, 'log', 'events.jsonl')
    os.makedirs(os.path.dirname(events), exist_ok=True)
    with open(events, 'w') as f:
        f.write('{}\n')
    # passthrough code is created translated: that is not translation
    pp.edit_page(converted, 1, '<h1>A Sample Book</h1>')
    assert pp.stage(converted) == 'review'
    pp.generate(converted)
    assert pp.stage(converted) == 'generated'
    pm = ProjectManager(converted)
    pm.load()
    assert pm.data.segments[0].html.startswith('<h1')
    assert os.path.exists(glossary)                       # kept
    assert not os.path.exists(events)                     # set aside, so stats are not mixed
    assert [n for n in os.listdir(os.path.dirname(events)) if n.startswith('events-')]


def test_generate_refused_while_converting(tmp_path, book):
    project = str(tmp_path / 'p')
    pp.create(book, project)
    with pytest.raises(pp.PdfProjectError, match='還有頁面要轉換'):
        pp.generate(project)


def test_creating_over_a_project_is_refused(converted, book):
    with pytest.raises(pp.PdfProjectError, match='已存在'):
        pp.create(book, converted)


# --- the lock once translation started ------------------------------------------

def test_conversion_locked_after_the_first_translated_segment(converted):
    pp.generate(converted)
    _mark_one_translated(converted)
    before = {n: open(os.path.join(converted, 'conversion', 'pages', n)).read()
              for n in os.listdir(os.path.join(converted, 'conversion', 'pages')) if n.endswith('.json')}
    structure = json.load(open(os.path.join(converted, 'conversion', 'structure.json')))
    attempts = [
        lambda: pp.convert(converted, redo={2}, backend=FakeBackend([])),
        lambda: pp.convert(converted, backend=FakeBackend([])),
        lambda: pp.edit_page(converted, 2, '<p>edited</p>'),
        lambda: pp.approve_page(converted, 2),
        lambda: pp.save_structure(converted, structure['entries'][:1]),
        lambda: pp.generate(converted),
    ]
    for attempt in attempts:
        with pytest.raises(pp.ConversionLockedError, match='翻譯已開始'):
            attempt()
    after = {n: open(os.path.join(converted, 'conversion', 'pages', n)).read() for n in before}
    assert after == before and pp.stage(converted) == 'generated'
    # the lock is free again after each refusal
    with ProjectLock(converted):
        pass


def test_a_failed_segment_counts_as_started(converted):
    pp.generate(converted)
    pm = ProjectManager(converted)
    pm.load()
    seg = next(s for s in pm.data.segments if not s.passthrough)
    seg.status = SegmentStatus.FAILED
    pm.save()
    with pytest.raises(pp.ConversionLockedError):
        pp.generate(converted)


def test_another_process_holding_the_lock_refuses_edits(converted):
    child = hold_lock_in_child(converted)
    try:
        with pytest.raises(ProjectLockedError):
            pp.approve_page(converted, 2)
    finally:
        child.stdin.close()
        child.wait(timeout=10)


# --- page edit, approve, redo with a note, structure edit ------------------------

def test_edit_goes_through_the_shape_gate(converted):
    page = os.path.join(converted, 'conversion', 'pages', '0003.json')
    before = open(page).read()
    for bad in ('<div>not allowed</div>', '<p>unclosed', 'loose text', '<p style="x">a</p>'):
        with pytest.raises(pp.PageEditError) as e:
            pp.edit_page(converted, 3, bad)
        assert e.value.problems
    assert open(page).read() == before
    record = pp.edit_page(converted, 3, '<p class="cont">enated words.</p>\n<p>&mdash; a dash</p>')
    assert record['status'] == 'edited' and '—' in record['xhtml']
    assert record['rebuilt'] == pf.REBUILT[3]
    # a later run keeps it; the stage stays review
    fake = FakeBackend(responder=pf.responder())
    pp.convert(converted, backend=fake)
    assert fake.requests == [] and json.load(open(page))['status'] == 'edited'
    with pytest.raises(pp.PdfProjectError, match='還沒有轉換'):
        pp.edit_page(converted, 9, '<p>x</p>')


def test_approve_and_a_failed_page_without_content(tmp_path, book):
    project = str(tmp_path / 'p')
    pp.create(book, project)
    rebuilt = {**pf.REBUILT, 4: '<div>never right</div>'}
    pp.convert(project, backend=FakeBackend(responder=pf.responder(rebuilt=rebuilt)))
    info = pp.status(project)
    assert info['failed'] == [4] and info['counts'] == {'ok': 4, 'failed': 1}
    assert pp.approve_page(project, 2)['status'] == 'approved'
    with pytest.raises(pp.PdfProjectError, match='沒有內容可核可'):
        pp.approve_page(project, 4)
    # the failed page's record says why: the gate's problems
    record = json.load(open(os.path.join(project, 'conversion', 'pages', '0004.json')))
    assert record['gate_problems'] and 'div' in record['gate_problems'][0]
    assert all('div' in c['problems'][0] for c in record['calls'])


def test_redo_with_a_note_reaches_that_pages_prompt_only(converted):
    fake = FakeBackend(responder=pf.responder())
    pp.convert(converted, redo={2, 3}, note='Keep the footnote marker as a superscript.', backend=fake)
    rebuilds = [r for r in fake.requests if pf.kind_of(r) == 'rebuild']
    assert sorted(pf.page_of(r) for r in rebuilds) == [2, 3]
    for r in rebuilds:
        assert 'Keep the footnote marker as a superscript.' in r.messages[0].content
    checks = [r for r in fake.requests if pf.kind_of(r) == 'check']
    assert not any('footnote marker as a superscript' in r.messages[0].content for r in checks)
    record = json.load(open(os.path.join(converted, 'conversion', 'pages', '0002.json')))
    assert record['note'] == 'Keep the footnote marker as a superscript.'
    # not in the inputs digest: a later run redoes nothing
    again = FakeBackend([])
    pp.convert(converted, backend=again)
    assert again.requests == []
    # the event record has no note text
    events = open(os.path.join(converted, 'conversion', 'events.jsonl')).read()
    assert 'superscript' not in events
    with pytest.raises(pp.PdfProjectError, match='超出範圍'):
        pp.convert(converted, redo={6}, backend=FakeBackend([]))


def test_redo_after_generate_goes_back_to_review(converted):
    pp.generate(converted)
    pp.convert(converted, redo={1}, backend=FakeBackend(responder=pf.responder()))
    assert pp.stage(converted) == 'review'


def test_structure_edit_makes_pages_stale(converted):
    structure = json.load(open(os.path.join(converted, 'conversion', 'structure.json')))
    assert [e['title'] for e in structure['entries']] == ['Chapter One', 'Chapter Two']
    # unchanged: nothing happens
    pp.save_structure(converted, structure['entries'])
    assert pp.stage(converted) == 'review'
    for bad in ([{'level': 5, 'title': 'x'}], [{'level': 2, 'title': ''}],
                [{'level': 2, 'title': 'x', 'pdf_page': 99}], 'not a list'):
        with pytest.raises(pp.PdfProjectError):
            pp.save_structure(converted, bad)
    pp.edit_page(converted, 4, '<p>Text read from a scanned page.</p>')
    entries = [dict(e) for e in structure['entries']]
    entries[1]['title'] = 'Chapter 2'
    saved = pp.save_structure(converted, entries)
    assert saved['entries'][1]['title'] == 'Chapter 2' and saved['edited'] and saved['source'] == 'outline'
    assert pp.stage(converted) == 'converting'
    with pytest.raises(pp.PdfProjectError, match='還有頁面要轉換'):
        pp.generate(converted)
    # every page is stale but the edited one
    fake = FakeBackend(responder=pf.responder())
    pp.convert(converted, backend=fake)
    assert sorted({pf.page_of(r) for r in fake.requests}) == [1, 2, 3, 5]
    assert '"Chapter 2"' in fake.requests[0].messages[0].content
    assert pp.stage(converted) == 'review'


# --- gate problems of a rejected fix ----------------------------------------------

def test_rejected_fix_records_its_gate_problems(tmp_path, book):
    project = str(tmp_path / 'p')
    pp.create(book, project)
    pp.convert(project, backend=FakeBackend(responder=pf.responder(fixed={2: '<p>fixed <blink>x</blink></p>'})))
    record = json.load(open(os.path.join(project, 'conversion', 'pages', '0002.json')))
    assert record['status'] == 'disputed' and record['xhtml'] == pf.REBUILT[2]
    kinds = [i['kind'] for i in record['issues']]
    assert kinds == ['text', 'fix_rejected'] and 'blink' in record['issues'][1]['where']
    fix_call = [c for c in record['calls'] if c['kind'] == 'fix'][0]
    assert 'blink' in fix_call['problems'][0]
    events = [json.loads(x) for x in open(os.path.join(project, 'conversion', 'events.jsonl'))]
    fix_event = [e for e in events if e.get('kind') == 'fix'][0]
    assert fix_event['issues'] == ['shape'] and 'blink' not in json.dumps(events)
    assert pp.status(project)['disputed'] == [2]


# --- the shared creation function ----------------------------------------------------

def test_init_web_and_generate_share_one_creation_function(tmp_path, monkeypatch, converted):
    from translate import cli
    calls = []
    real = create_mod.create_project

    def spy(project_dir, epub_file, *choice):
        calls.append(os.path.basename(os.path.normpath(project_dir)))
        return real(project_dir, epub_file, *choice)
    monkeypatch.setattr(create_mod, 'create_project', spy)
    epub = os.path.join(converted, 'conversion', 'book.epub')

    pp.generate(converted)
    monkeypatch.chdir(tmp_path)
    copy = str(tmp_path / 'other.epub')
    with open(epub, 'rb') as a, open(copy, 'wb') as b:
        b.write(a.read())
    assert CliRunner().invoke(cli, ['init', copy]).exit_code == 0
    app = create_app(projects_dir=str(tmp_path / 'projects'))
    app.config['TESTING'] = True
    with app.test_client() as client:
        response = client.post('/api/projects', json={'epub_path': copy, 'project_name': 'web'})
    assert response.status_code == 200, response.get_json()
    assert calls == ['book', 'other', 'web']


def test_web_create_with_an_unreadable_book_leaves_no_directory(tmp_path):
    bad = tmp_path / 'broken.epub'
    bad.write_bytes(b'not a zip archive')
    app = create_app(projects_dir=str(tmp_path / 'projects'))
    app.config['TESTING'] = True
    with app.test_client() as client:
        response = client.post('/api/projects', json={'epub_path': str(bad), 'project_name': 'gone'})
    assert response.status_code == 400
    assert not os.path.exists(tmp_path / 'projects' / 'gone')


# --- CLI -------------------------------------------------------------------------

@pytest.fixture
def cli_env(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(pipeline, 'make_backend', lambda _provider: FakeBackend(responder=pf.responder()))
    from translate import cli
    return cli


def test_cli_pdf2epub_project_non_stop(cli_env, book):
    out = CliRunner().invoke(cli_env, ['pdf2epub', book, '--project', '-w', '2'])
    assert out.exit_code == 0, out.output
    assert '專案已可翻譯：projects/book' in out.output
    assert pp.stage('projects/book') == 'generated'
    assert ProjectManager('projects/book').exists()
    # a second run resumes the same project: nothing to convert, generated again
    out = CliRunner().invoke(cli_env, ['pdf2epub', book, '--project'])
    assert out.exit_code == 0, out.output
    # another PDF under the same name is refused
    os.makedirs('other')
    other = pf.make_book('other/book.pdf', outline=False)
    out = CliRunner().invoke(cli_env, ['pdf2epub', other, '--project'])
    assert out.exit_code == 1 and '另一本 PDF' in out.output


def test_cli_review_status_redo_generate_start(cli_env, book):
    cli = cli_env
    out = CliRunner().invoke(cli, ['pdf2epub', book, '--project', '--review'])
    assert out.exit_code == 0, out.output
    assert '停在審閱階段' in out.output and not ProjectManager('projects/book').exists()

    # translation commands on a project not generated yet: a message, not a traceback
    for args in (['start', '-p', 'projects/book'], ['status', '-p', 'projects/book'],
                 ['validate', 'projects/book']):
        out = CliRunner().invoke(cli, args)
        assert out.exit_code == 1 and (out.exception is None or isinstance(out.exception, SystemExit))
        assert 'PDF 專案，還在轉換階段（review）' in out.output and 'pdf generate' in out.output

    out = CliRunner().invoke(cli, ['pdf', 'status', '-p', 'projects/book'])
    assert out.exit_code == 0, out.output
    assert '審閱' in out.output and '頁面：ok 5' in out.output and '有爭議的頁面' not in out.output

    out = CliRunner().invoke(cli, ['pdf', 'redo', '-p', 'projects/book', '2', '--note', 'A secret note'])
    assert out.exit_code == 0, out.output
    record = json.load(open('projects/book/conversion/pages/0002.json'))
    assert record['note'] == 'A secret note'
    log = open(os.path.join(os.environ[proclog.LOG_DIR_ENV], 'cli.log'), encoding='utf-8').read()
    assert 'secret' not in log and 'note=<13 字元>' in log and 'cli pdf redo' in log

    out = CliRunner().invoke(cli, ['pdf', 'redo', '-p', 'projects/book', 'x-y'])
    assert out.exit_code == 2

    out = CliRunner().invoke(cli, ['pdf', 'generate', '-p', 'projects/book'])
    assert out.exit_code == 0, out.output
    assert '分段完成' in out.output

    with pf.use_translator(_echo_translator()):
        out = CliRunner().invoke(cli, ['start', '-p', 'projects/book'])
    assert out.exit_code == 0, out.output
    out = CliRunner().invoke(cli, ['pdf', 'generate', '-p', 'projects/book'])
    assert out.exit_code == 1 and '翻譯已開始' in out.output
    out = CliRunner().invoke(cli, ['pdf', 'status', '-p', 'projects/book'])
    assert '轉換已鎖定' in out.output


def test_cli_pdf_convert_resumes_and_refuses_other_directories(cli_env, book, tmp_path):
    cli = cli_env
    pp.create(book, 'projects/book')
    out = CliRunner().invoke(cli, ['pdf', 'convert', '-p', 'projects/book'])
    assert out.exit_code == 0, out.output
    assert pp.stage('projects/book') == 'generated'
    out = CliRunner().invoke(cli, ['pdf', 'status', '-p', str(tmp_path)])
    assert out.exit_code == 1 and '不是 PDF 專案' in out.output


def test_cli_usage_errors(cli_env, book):
    out = CliRunner().invoke(cli_env, ['pdf2epub', book, '--project', '--work', 'w'])
    assert out.exit_code == 2 and '--work cannot be used with --project' in out.output
    out = CliRunner().invoke(cli_env, ['pdf2epub', book, '--review'])
    assert out.exit_code == 2
    out = CliRunner().invoke(cli_env, ['pdf2epub', book, '--project', '--check-model', 'gpt-4'])
    assert out.exit_code == 2 and 'check model' in out.output
    assert not os.path.exists('projects/book')   # a refused setting leaves nothing


# --- review round 1 ----------------------------------------------------------------

def test_generate_again_keeps_the_translation_settings(converted):
    pp.generate(converted)
    pm = ProjectManager(converted)
    pm.load()
    assert pm.data.brief is None                               # first creation: the conversion's backend
    assert (pm.data.backend, pm.data.model) == ('copilot', 'gpt-6.2-sol')
    pm.select_model('copilot', 'gpt-6.2-sol', effort='high', timeout=600)
    pm.set_brief('A field guide.')
    pm.save()
    pp.convert(converted, redo={1}, backend=FakeBackend(responder=pf.responder()))
    pp.generate(converted)
    pm = ProjectManager(converted)
    pm.load()
    assert (pm.data.backend, pm.data.model, pm.data.effort, pm.data.timeout, pm.data.brief) == \
        ('copilot', 'gpt-6.2-sol', 'high', 600, 'A field guide.')
    assert all(s.status == SegmentStatus.PENDING for s in pm.data.segments if not s.passthrough)


def _web(project):
    app = create_app(projects_dir=os.path.dirname(project))
    app.config['TESTING'] = True
    return app.test_client()


def test_translation_refused_while_the_epub_is_older_than_the_pages(converted, monkeypatch):
    from translate import cli
    pp.generate(converted)
    pp.edit_page(converted, 1, '<p>Edited title page.</p>')      # back to review
    assert pp.stage(converted) == 'review'
    out = CliRunner().invoke(cli, ['start', '-p', converted])
    assert out.exit_code == 1 and 'pdf generate' in out.output, out.output
    seg = next(s for s in ProjectManager(converted).load().segments if not s.passthrough)
    with _web(converted) as client:
        response = client.post('/api/projects/book/translate/start', json={})
        assert response.status_code == 409 and 'pdf generate' in response.get_json()['error']
        response = client.post(f'/api/projects/book/segments/{seg.segment_id}/retranslate')
        assert response.status_code == 409 and 'pdf generate' in response.get_json()['error']
    assert not pp.translation_started(converted)
    pp.generate(converted)                                        # the conversion is not locked
    with pf.use_translator(_echo_translator()):
        out = CliRunner().invoke(cli, ['start', '-p', converted])
    assert out.exit_code == 0, out.output


def test_a_conversion_change_during_a_retranslation_drops_its_result(converted):
    pp.generate(converted)
    seg = next(s for s in ProjectManager(converted).load().segments if not s.passthrough)

    def answer(request):
        pp.edit_page(converted, 1, '<p>Edited meanwhile.</p>')
        return echo_reply(request.messages[0].content)
    with pf.use_translator(FakeBackend(responder=answer)), _web(converted) as client:
        response = client.post(f'/api/projects/book/segments/{seg.segment_id}/retranslate')
    assert response.status_code == 409 and 'pdf generate' in response.get_json()['error']
    assert not pp.translation_started(converted)


def test_migrate_on_a_generated_pdf_project_is_not_stopped_by_the_pdf_check(converted):
    from translate import cli
    pp.generate(converted)
    out = CliRunner().invoke(cli, ['migrate', converted, '--dry-run'])
    assert 'PDF 專案' not in out.output and 'schema 2' in out.output, out.output


def test_an_interrupted_conversion_cannot_be_generated(converted):
    from src.llm import AuthError
    from src.pdf.calls import RunStopped
    from src.pdf.settings import SettingError
    settings = open(os.path.join(converted, 'conversion', 'settings.json')).read()
    with pytest.raises(SettingError):
        pp.convert(converted, overrides={'check_model': 'gpt-4'})
    assert pp.stage(converted) == 'review'                        # a refused setting changes nothing
    assert open(os.path.join(converted, 'conversion', 'settings.json')).read() == settings
    with pytest.raises(RunStopped):
        pp.convert(converted, redo={2}, overrides={'dpi': 150},
                   backend=FakeBackend(responder=lambda request: AuthError('login expired')))
    assert pp.stage(converted) == 'converting'
    with pytest.raises(pp.PdfProjectError, match='還有頁面要轉換'):
        pp.generate(converted)
    pp.convert(converted, backend=FakeBackend(responder=pf.responder()))
    assert pp.stage(converted) == 'review'


def test_a_saved_translation_on_a_pending_segment_counts_as_started(converted):
    pp.generate(converted)
    pm = ProjectManager(converted)
    pm.load()
    seg = next(s for s in pm.data.segments if not s.passthrough)
    pm.update_translation(seg.segment_id, '<p>手動譯文</p>')     # a review save: still pending
    pm.save()
    assert ProjectManager(converted).load().segments[pm.data.segments.index(seg)].status == SegmentStatus.PENDING
    assert pp.translation_started(converted)
    with pytest.raises(pp.ConversionLockedError):
        pp.generate(converted)


def test_init_and_web_create_refuse_a_pdf_project_directory(converted, tmp_path, monkeypatch):
    from translate import cli
    epub = str(tmp_path / 'book.epub')
    with open(os.path.join(converted, 'conversion', 'book.epub'), 'rb') as a, open(epub, 'wb') as b:
        b.write(a.read())
    monkeypatch.chdir(tmp_path)
    out = CliRunner().invoke(cli, ['init', epub])
    assert out.exit_code == 1 and 'PDF 專案已存在' in out.output
    with _web(converted) as client:
        response = client.post('/api/projects', json={'epub_path': epub, 'project_name': 'book'})
    assert response.status_code == 409 and 'PDF' in response.get_json()['error']
    assert not ProjectManager(converted).exists() and pp.stage(converted) == 'review'


def test_one_conversion_change_at_a_time_in_one_process(converted):
    from src.core.project import project_mutex
    seen = []

    def answer(request):
        try:
            pp.approve_page(converted, 3)
        except ProjectLockedError as e:
            seen.append(str(e))
        return pf.responder()(request)
    pp.convert(converted, redo={2}, backend=FakeBackend(responder=answer))
    assert seen and all('另一項變更' in m for m in seen)
    # busy (a translation task of the web): refused, checked under the project mutex
    owned = []

    def busy():
        owned.append(project_mutex(converted)._is_owned())
        return True
    with pytest.raises(ProjectLockedError, match='翻譯中'):
        pp.edit_page(converted, 1, '<p>x</p>', busy=busy)
    assert owned == [True]
    assert pp.approve_page(converted, 1, busy=lambda: False)['status'] == 'approved'   # released


def test_review_save_and_approve_refused_on_a_stale_pdf_project(converted):
    pp.generate(converted)
    pp.edit_page(converted, 1, '<p>Edited title page.</p>')      # back to review
    seg = next(s for s in ProjectManager(converted).load().segments if not s.passthrough)
    with _web(converted) as client:
        response = client.post(f'/api/projects/book/segments/{seg.segment_id}',
                               json={'text': seg.html})
        assert response.status_code == 409 and 'pdf generate' in response.get_json()['error']
        response = client.post(f'/api/projects/book/segments/{seg.segment_id}/approve',
                               json={'text': seg.html})
        assert response.status_code == 409 and 'pdf generate' in response.get_json()['error']
    assert not pp.translation_started(converted)
    pp.generate(converted)                                        # not wedged


def test_translation_refused_while_a_conversion_change_runs_in_this_process(converted, monkeypatch):
    pp.generate(converted)
    assert pp.translation_refused(converted) is None
    seen = []
    run = pp.pipeline.run

    def during(*args, **kwargs):
        seen.append(pp.translation_refused(converted))
        return run(*args, **kwargs)
    monkeypatch.setattr(pp.pipeline, 'run', during)
    pp.generate(converted)
    assert seen == ['PDF 轉換正在變更中，請稍候再試']
    assert pp.translation_refused(converted) is None              # released


def test_generate_checks_again_before_replacing_the_project(converted, monkeypatch):
    pp.generate(converted)
    run = pp.pipeline.run

    def translated_meanwhile(*args, **kwargs):
        result = run(*args, **kwargs)
        _mark_one_translated(converted)
        return result
    monkeypatch.setattr(pp.pipeline, 'run', translated_meanwhile)
    with pytest.raises(pp.ConversionLockedError):
        pp.generate(converted)
    assert pp.translation_started(converted)                      # the translation kept
    busy = []

    def started_meanwhile(*args, **kwargs):
        busy.append(True)
        return run(*args, **kwargs)
    monkeypatch.setattr(pp.pipeline, 'run', started_meanwhile)
    pm = ProjectManager(converted)
    pm.load()
    for s in pm.data.segments:
        if not s.passthrough:
            s.status, s.translated_text = SegmentStatus.PENDING, ''
    pm.save()
    with pytest.raises(ProjectLockedError, match='翻譯中'):
        pp.generate(converted, busy=lambda: bool(busy))
    assert pp.stage(converted) == 'generated'


# --- pull request 3 review, round 1 -------------------------------------------------------

def _interrupted_redo(project, pages, note, done=()):
    """A redo cancelled once the pages in `done` are written."""
    import threading
    from src.llm import CancelledError
    cancel, written = threading.Event(), []

    def answer(request):
        if pf.page_of(request) not in done:
            raise CancelledError('cancelled')
        return pf.responder()(request)

    def observe(event, data):
        if event == 'page':
            written.append(data['n'])
    with pytest.raises(CancelledError):
        pp.convert(project, redo=set(pages), note=note, backend=FakeBackend(responder=answer),
                   overrides={'workers': 1} if done else None, cancel=cancel, observe=observe)
    assert written == list(done)


def test_an_interrupted_redo_is_taken_up_with_its_note(converted):
    _interrupted_redo(converted, {1, 3}, 'Mind the table.', done=(1,))
    assert pp.read_state(converted)['redo'] == {'3': 'Mind the table.'}
    fake = FakeBackend(responder=pf.responder())
    pp.convert(converted, backend=fake)
    prompts = [r.messages[0].content for r in fake.requests if pf.kind_of(r) == 'rebuild']
    assert [pf.page_of(r) for r in fake.requests if pf.kind_of(r) == 'rebuild'] == [3]
    assert 'Mind the table.' in prompts[0]
    assert pp.read_state(converted)['redo'] == {} and pp.status(converted)['redo'] == []


def test_a_page_decided_on_is_not_redone_later(converted):
    _interrupted_redo(converted, {2, 3}, None)
    assert pp.status(converted)['redo'] == [2, 3]
    pp.edit_page(converted, 2, '<p>Mine.</p>')
    pp.approve_page(converted, 3)
    fake = FakeBackend(responder=pf.responder())
    pp.convert(converted, backend=fake)
    assert fake.requests == [] and pp.work_dir(converted).read_page(2)['xhtml'] == '<p>Mine.</p>'


def test_a_failed_redo_is_history_once_the_page_is_approved(converted):
    pp.approve_page(converted, 1)
    pp.convert(converted, redo={1}, backend=FakeBackend(responder=pf.responder(rebuilt={1: '<div>no</div>'})))
    record = pp.work_dir(converted).read_page(1)
    assert record['status'] == 'approved' and [i['kind'] for i in record['issues']] == ['redo_failed']
    assert pp.approve_page(converted, 1)['issues'] == []


# --- pull request 3 review, round 2 -------------------------------------------------------

def test_the_last_cancelled_redo_goes_back_to_review(converted):
    _interrupted_redo(converted, {2, 3}, None)
    with pytest.raises(Exception, match='cancelled'):   # resumed and interrupted again: still only a redo
        pp.convert(converted, backend=FakeBackend(responder=_cancelled))
    pp.edit_page(converted, 2, '<p>Mine.</p>')
    assert pp.stage(converted) == 'converting'
    pp.approve_page(converted, 3)
    assert pp.stage(converted) == 'review' and pp.read_state(converted)['redo_only'] is False
    pp.generate(converted)
    assert pp.stage(converted) == 'generated'


def _cancelled(request):
    from src.llm import CancelledError
    raise CancelledError('cancelled')


@pytest.mark.parametrize('before', ['settings', 'structure', 'interrupted'])
def test_a_cancelled_redo_does_not_complete_another_conversion(converted, before):
    from src.llm import CancelledError
    if before == 'interrupted':   # a full conversion, then a redo during it
        with pytest.raises(CancelledError):
            pp.convert(converted, overrides={'check_effort': 'low'}, backend=FakeBackend(responder=_cancelled))
        with pytest.raises(CancelledError):
            pp.convert(converted, redo={3}, backend=FakeBackend(responder=_cancelled))
    elif before == 'settings':
        with pytest.raises(CancelledError):
            pp.convert(converted, redo={3}, overrides={'check_effort': 'low'},
                       backend=FakeBackend(responder=_cancelled))
    else:
        _interrupted_redo(converted, {3}, None)
        pp.save_structure(converted, [{'level': 1, 'title': 'Other', 'label': '', 'printed_page': '', 'pdf_page': 1}])
    pp.approve_page(converted, 3)
    assert pp.read_state(converted)['redo'] == {} and pp.stage(converted) == 'converting'


@pytest.mark.parametrize('key', ['pages', 'toc_pages'])
def test_a_range_past_the_end_is_refused_before_anything_is_stored(tmp_path, key):
    from src.pdf.settings import SettingError
    book, project = pf.make_book(str(tmp_path / 'book.pdf')), str(tmp_path / 'projects' / 'book')
    with pytest.raises(SettingError, match='3-6 超出範圍：這本 PDF 有 5 頁'):
        pp.create(book, project, {key: [3, 6]})
    assert not (tmp_path / 'projects').exists()
    pp.create(book, project, {key: [3, 5]})
    settings = pp.work_dir(project).file('settings.json')
    before = open(settings).read()
    with pytest.raises(SettingError, match='這本 PDF 有 5 頁'):   # not probed yet
        pp.convert(project, overrides={key: [6, 6]}, backend=FakeBackend())
    assert open(settings).read() == before and pp.read_state(project).get('redo') is None


def test_a_range_past_the_end_is_a_usage_error(tmp_path, monkeypatch):
    from click.testing import CliRunner
    from translate import cli
    book = pf.make_book(str(tmp_path / 'book.pdf'))
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ['pdf2epub', book, '--project', '--pages', '3-6'])
    assert result.exit_code == 2 and '這本 PDF 有 5 頁' in result.output
    assert not (tmp_path / 'projects' / 'book').exists()
