"""PDF → EPUB, the whole run (plan/05-pdf2epub.md sections 2, 5, 6): a PDF
written by the test, a stub in place of Docling, FakeBackend for the
models. The EPUB must be one the translation pipeline reads and `init`
accepts; a second run resumes without calls."""

import json
import os
import shutil
import subprocess
import zipfile

import pytest
from click.testing import CliRunner

from src.epub.blocks import walk_blocks
from src.epub.extractor import EPUBExtractor
from src.llm import AuthError
from src.llm.fake import FakeBackend
from src.pdf import calls as calls_mod
from src.pdf import extract as extract_mod
from src.pdf import pipeline
from src.pdf.calls import RunStopped

from tests import pdf_fixtures as pf


@pytest.fixture(autouse=True)
def stub_docling(monkeypatch):
    monkeypatch.setattr(calls_mod, 'BACKOFF_SECONDS', (0, 0, 0))
    runs = []

    def run(pdf):
        runs.append(pdf)
        return pf.stub_docling()
    monkeypatch.setattr(extract_mod, 'run_docling', run)
    return runs


@pytest.fixture
def book(tmp_path):
    return pf.make_book(str(tmp_path / 'book.pdf'))


def test_pdf_to_epub_that_the_pipeline_reads(tmp_path, book, stub_docling):
    fake = FakeBackend(responder=pf.responder())
    work = str(tmp_path / 'work')
    result = pipeline.run(book, work, backend=fake)
    assert result.pages == {'ok': 5} and result.structure_source == 'outline' and result.problems == []
    assert result.epub == str(tmp_path / 'work.epub') and os.path.exists(work + '/report.html')
    # 5 rebuilds, 5 checks, 1 fix (page 2); the scanned page too
    assert sorted(pf.kind_of(r) for r in fake.requests) == ['check'] * 5 + ['fix'] + ['rebuild'] * 5

    ex = EPUBExtractor(result.epub)
    ex.load()
    assert ex.get_metadata() == {'title': 'A Sample Book', 'author': 'A. Writer', 'language': 'en'}
    chapters = ex.extract_chapters()
    assert ex.failed == [] and [c.title for c in chapters] == ['Untitled', 'Chapter One', 'Chapter Two']
    blocks = [b.text for c in chapters for b in walk_blocks(c.body)]
    assert 'This paragraph runs on to the next page and ends with hyphenated words across the break.' in blocks
    assert 'Text read from a scanned page.' in blocks and 'The first paragraph has one note1 here.' in blocks
    with zipfile.ZipFile(result.epub) as zf:
        names = zf.namelist()
        assert names[0] == 'mimetype' and 'OEBPS/toc.ncx' in names and 'OEBPS/nav.xhtml' in names
        assert 'OEBPS/images/fig-0005-1.png' in names
        assert 'Chapter Two' in zf.read('OEBPS/toc.ncx').decode()

    # Events: source pdf, page segments, call kinds; no book text
    record = open(os.path.join(work, 'events.jsonl')).read()
    lines = [json.loads(x) for x in record.splitlines()]
    assert {x['source'] for x in lines} == {'pdf'}
    assert [x['event'] for x in lines][0] == 'run_start' and lines[-1]['event'] == 'run_end'
    assert lines[-1]['state'] == 'completed' and lines[-1]['ok'] == 5
    assert {x['segment'] for x in lines if x['event'] == 'call'} == {f'p000{n}' for n in range(1, 6)}
    for text in ('Sample', 'paragraph', 'note', 'scanned', 'alpha'):
        assert text not in record

    # A second run: everything current, no call, Docling not run again
    again = FakeBackend([])
    pipeline.run(book, work, backend=again)
    assert again.requests == [] and len(stub_docling) == 1

    # A changed page setting redoes the pages; --redo one page; edited pages are kept
    page4 = os.path.join(work, 'pages', '0004.json')
    rec = json.load(open(page4))
    rec['status'] = 'edited'
    json.dump(rec, open(page4, 'w'))
    fake = FakeBackend(responder=pf.responder())
    pipeline.run(book, work, backend=fake, overrides={'check_effort': 'medium'})
    assert sorted(pf.page_of(r) for r in fake.requests if pf.kind_of(r) == 'rebuild') == [1, 2, 3, 5]
    fake = FakeBackend(responder=pf.responder())
    pipeline.run(book, work, backend=fake, redo={4})
    assert {pf.page_of(r) for r in fake.requests} == {4}
    assert json.load(open(os.path.join(work, 'settings.json')))['check_effort'] == 'medium'


def test_from_generate_assembles_the_page_files_without_calls(tmp_path, book):
    work = str(tmp_path / 'work')
    pipeline.run(book, work, backend=FakeBackend(responder=pf.responder()))
    # A changed page setting would make every page stale: --from generate converts none
    fake = FakeBackend([])
    result = pipeline.run(book, work, backend=fake, from_step='generate', overrides={'check_effort': 'medium'})
    assert fake.requests == [] and result.pages == {'ok': 5} and os.path.exists(result.epub)
    # but the pages named in --redo
    fake = FakeBackend(responder=pf.responder())
    pipeline.run(book, work, backend=fake, from_step='generate', redo={4})
    assert {pf.page_of(r) for r in fake.requests} == {4}


def test_another_pdf_in_the_work_directory_is_refused(tmp_path, book):
    work = str(tmp_path / 'work')
    pipeline.run(book, work, backend=FakeBackend(responder=pf.responder()))
    other = pf.make_book(str(tmp_path / 'other.pdf'), outline=False)
    with pytest.raises(pipeline.ConversionError, match='another PDF'):
        pipeline.run(other, work, backend=FakeBackend([]))


def test_auth_error_stops_the_run_and_keeps_the_pages_done(tmp_path, book):
    work = str(tmp_path / 'work')
    answer = pf.responder()

    def responder(request):
        if pf.page_of(request) == 3:
            raise AuthError('expired')
        return answer(request)
    with pytest.raises(RunStopped):
        pipeline.run(book, work, backend=FakeBackend(responder=responder), overrides={'workers': 1})
    done = sorted(os.listdir(os.path.join(work, 'pages')))
    assert '0001.json' in done and '0002.json' in done and '0003.json' not in done
    end = json.loads(open(os.path.join(work, 'events.jsonl')).read().splitlines()[-1])
    assert (end['event'], end['state'], end['error']) == ('run_end', 'stopped', 'AuthError')
    # Resumed: only the pages not done
    fake = FakeBackend(responder=pf.responder())
    pipeline.run(book, work, backend=fake)
    assert {pf.page_of(r) for r in fake.requests} == {3, 4, 5}


def test_failed_page_is_left_out_and_reported(tmp_path, book):
    rebuilt = {**pf.REBUILT, 3: '<div>never right</div>'}
    result = pipeline.run(book, str(tmp_path / 'work'), backend=FakeBackend(responder=pf.responder(rebuilt=rebuilt)))
    assert result.pages == {'ok': 4, 'failed': 1}
    assert (3, 'page not converted (failed or missing): left out') in result.problems
    report = open(result.report).read()
    assert 'row-problem' in report and 'failed' in report


def test_page_range_test_run(tmp_path, book):
    fake = FakeBackend(responder=pf.responder())
    result = pipeline.run(book, str(tmp_path / 'work'), backend=fake, overrides={'pages': [2, 3]})
    assert result.pages == {'ok': 2}
    assert {pf.page_of(r) for r in fake.requests} == {2, 3}


def test_cli_pdf2epub_then_init(tmp_path, book, monkeypatch):
    from translate import cli
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(pipeline, 'make_backend', lambda _provider: FakeBackend(responder=pf.responder()))
    result = CliRunner().invoke(cli, ['pdf2epub', book, '--init', '-w', '2', '--title', 'Given Title'])
    assert result.exit_code == 0, result.output
    assert os.path.exists('pdf-work/book/report.html') and os.path.exists('pdf-work/book.epub')
    project = json.load(open('projects/book/project.json'))
    assert project['title'] == 'Given Title'
    assert any(s['segment_type'] == 'code' for s in project['segments'])
    # A model the backend does not have is a usage error
    result = CliRunner().invoke(cli, ['pdf2epub', book, '--check-model', 'gpt-4'])
    assert result.exit_code == 2 and 'check model' in result.output


def test_cli_stops_with_exit_1_on_an_expired_login(tmp_path, book, monkeypatch):
    from translate import cli
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(pipeline, 'make_backend', lambda _provider: FakeBackend([AuthError('expired')] * 5))
    result = CliRunner().invoke(cli, ['pdf2epub', book])
    assert result.exit_code == 1 and 'AuthError' in result.output


@pytest.mark.skipif(shutil.which('epubcheck') is None, reason='epubcheck not installed')
def test_epubcheck_passes(tmp_path, book):
    result = pipeline.run(book, str(tmp_path / 'work'), backend=FakeBackend(responder=pf.responder()))
    run = subprocess.run(['epubcheck', result.epub], capture_output=True, text=True, timeout=120)
    assert run.returncode == 0, run.stdout + run.stderr


@pytest.mark.skipif(not os.environ.get('EPUB_TRANSLATOR_DOCLING_TEST'),
                    reason='real Docling (requirements-pdf.txt, loads its models): set EPUB_TRANSLATOR_DOCLING_TEST=1')
@pytest.mark.filterwarnings('ignore::DeprecationWarning')   # Docling's own, about its options
def test_real_docling_reads_the_test_pdf(book, monkeypatch):
    from src.pdf.readings import docling_page_text
    monkeypatch.undo()   # the real run_docling, not the stub
    docling = extract_mod.run_docling(book)
    assert [f['page'] for f in extract_mod.figures_from_docling(docling)] == [5]
    assert 'Chapter One' in docling_page_text(docling, 2)
    assert 'scanned page' in docling_page_text(docling, 4)   # OCR of the image-only page


@pytest.mark.parametrize('when', ['before', 'waiting'])
def test_cancelled_before_docling_starts(book, tmp_path, monkeypatch, when):
    """Also when the run waited for another book's Docling run."""
    import threading
    from src.llm import CancelledError
    from src.pdf import extract
    started, steps = [], []
    monkeypatch.setattr(extract, 'run_docling', lambda pdf: started.append(pdf) or pf.stub_docling())
    cancel = threading.Event()

    class Lock:   # the pause comes while the run waits here
        def __enter__(self):
            cancel.set()

        def __exit__(self, *exc):
            pass
    if when == 'waiting':
        monkeypatch.setattr(extract, 'DOCLING_LOCK', Lock())
    else:
        cancel.set()
    with pytest.raises(CancelledError):
        pipeline.run(book, str(tmp_path / 'work'), backend=FakeBackend(), cancel=cancel,
                     observe=lambda event, data: steps.append(data.get('step')))
    assert started == [] and ('extract' in steps) is (when == 'waiting')
