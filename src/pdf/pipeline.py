"""The conversion run: every step in order, each skipped when its output
exists and is current (plan/05-pdf2epub.md sections 2 and 6)."""

from __future__ import annotations

import os
import shutil
import threading
import time
from dataclasses import dataclass, field

from src.core.project import sha256_file
from src.llm import CancelledError, backend_for
from src.pdf import extract as extract_step
from src.pdf import structure as structure_step
from src.pdf.assemble import assemble
from src.pdf.calls import Caller, PdfEvents, RunStopped
from src.pdf.epub_writer import write_epub
from src.pdf.pages import page_input, inputs_digest, needs_work, page_records, run_pages
from src.pdf.probe import MUPDF_LOCK, PROBE_VERSION, open_pdf, probe, serialized
from src.pdf.readings import docling_page_text
from src.pdf.report import write_report
from src.pdf.settings import merge
from src.pdf.workdir import WorkDir

STEPS = ('probe', 'extract', 'structure', 'pages', 'generate')


class ConversionError(Exception):
    """The run cannot go on; the message is for the user."""


def make_backend(provider: str):
    """The backend of a role's provider (tests replace this)."""
    return backend_for(provider)


@dataclass
class Result:
    epub: str | None = None
    report: str | None = None
    pages: dict = field(default_factory=dict)       # status -> count over the page range
    problems: list = field(default_factory=list)    # (page, message) from assembling
    structure_source: str | None = None


def default_output(work_dir: str) -> str:
    work_dir = os.path.abspath(work_dir)
    return os.path.join(os.path.dirname(work_dir), os.path.basename(work_dir) + '.epub')


@serialized
def page_texts(doc, docling: dict | None, page_types: list[str]) -> list[str]:
    """Per page the text layer, or Docling's (OCR) text where there is none."""
    return [doc[i].get_text() if page_types[i] != 'image' else docling_page_text(docling, i + 1)
            for i in range(doc.page_count)]


def run(pdf_path: str, work_dir: str | WorkDir, *, out: str | None = None, from_step: str | None = None,
        redo: set[int] | frozenset = frozenset(), overrides: dict | None = None,
        progress=lambda _msg: None, backend=None, notes: dict[int, str] | None = None,
        cancel: threading.Event | None = None, observe=lambda _event, _data: None) -> Result:
    """Run the conversion. `backend`: answers every call (None: the backend
    of each role's provider). `notes`: a person's note per page, given to the
    rebuild of that page when it is converted (not part of its inputs
    digest). `cancel`: set by another thread to stop the run (the web's
    pause): calls in flight end, pages done are kept, CancelledError; the
    extract step cannot be interrupted, the run ends after it.
    `observe(event, data)` is told `step` {step, todo?: page numbers},
    `page` {n, status} and `rate_limit` {resume_in}, from any thread. Raises
    ConversionError, RunStopped (expired login / backend unavailable: pages
    done are kept), CancelledError, KeyboardInterrupt."""
    if from_step is not None and from_step not in STEPS:
        raise ConversionError(f'unknown step: {from_step}')
    work = work_dir if isinstance(work_dir, WorkDir) else WorkDir(work_dir)

    def forced(step: str) -> bool:
        return from_step is not None and STEPS.index(step) >= STEPS.index(from_step)

    # Source: the work directory owns a copy of the PDF, and only of that one
    pdf_sha = sha256_file(pdf_path)
    if os.path.exists(work.source_pdf):
        if sha256_file(work.source_pdf) != pdf_sha:
            raise ConversionError(f'{work.path} holds another PDF; give another --work directory')
    else:
        work.ensure()
        shutil.copyfile(pdf_path, work.source_pdf)
    work.ensure()
    settings = merge(work.read_json('settings.json'), overrides or {})
    work.write_json('settings.json', settings)

    doc = open_pdf(work.source_pdf)
    events = PdfEvents(work.events)
    started = time.monotonic()
    events.emit('run_start', mode='pdf2epub', segments=doc.page_count, workers=settings['workers'],
                backend=settings['rebuild_provider'], model=settings['rebuild_model'],
                effort=settings['rebuild_effort'], check_backend=settings['check_provider'],
                check_model=settings['check_model'], check_effort=settings['check_effort'],
                timeout=settings['timeout'])
    cancel = cancel or threading.Event()
    caller = Caller(lambda name: backend or make_backend(name), events, settings['timeout'], cancel, notify=progress,
                    observe=observe)
    result = Result()
    state, error = 'failed', None
    try:
        result = _steps(work, doc, pdf_sha, settings, forced, redo, out, caller, progress,
                        pages_kept=from_step == 'generate', notes=notes or {}, observe=observe)
        state = 'completed'
        return result
    except RunStopped as e:
        state, error = 'stopped', type(e.error).__name__
        raise
    except CancelledError:
        state = 'interrupted'
        raise
    except KeyboardInterrupt:
        cancel.set()
        state = 'interrupted'
        raise
    except BaseException as e:
        error = type(e).__name__
        raise
    finally:
        with MUPDF_LOCK:
            doc.close()
        events.emit('run_end', state=state, error=error, seconds=round(time.monotonic() - started, 3),
                    **{k: v for k, v in result.pages.items() if k in ('ok', 'disputed', 'failed')})


def _steps(work: WorkDir, doc, pdf_sha: str, settings: dict, forced, redo, out, caller: Caller,
           progress, pages_kept: bool = False, notes: dict | None = None,
           observe=lambda _event, _data: None) -> Result:
    """`pages_kept` (--from generate): no page is converted but those named
    in `redo`; the EPUB is assembled from the page files as they are."""
    # 1 probe
    info = work.read_json('probe.json')
    if forced('probe') or not info or info.get('pdf_sha256') != pdf_sha or info.get('version') != PROBE_VERSION:
        observe('step', {'step': 'probe'})
        progress('probe…')
        info = probe(work.source_pdf)
        work.write_json('probe.json', info)

    # 2 extract
    marker = work.read_json('extract.json') or {}
    docling_needed = (forced('extract') or not work.exists('docling.json')
                      or marker.get('pdf_sha256') != pdf_sha)
    if (docling_needed or marker.get('dpi') != settings['dpi'] or marker.get('figure_dpi') != settings['figure_dpi']
            or marker.get('version') != extract_step.EXTRACT_VERSION):
        caller.check_stop()
        observe('step', {'step': 'extract'})
        try:
            extract_step.extract(work, doc, settings, pdf_sha, docling_needed=docling_needed, progress=progress,
                                 check_stop=caller.check_stop)
        except extract_step.ExtractError as e:
            raise ConversionError(str(e)) from e
    caller.check_stop()
    docling = work.read_json('docling.json')
    figures = work.read_json('figures.json', [])
    texts = page_texts(doc, docling, info['page_types'])

    # 3 structure
    structure = work.read_json('structure.json')
    if forced('structure') or not structure or structure.get('toc_setting') != settings['toc_pages']:
        observe('step', {'step': 'structure'})
        progress('書籍結構…')
        try:
            structure = structure_step.build(doc, texts, work, settings, caller, progress)
        except structure_step.StructureError as e:
            raise ConversionError(str(e)) from e
        structure['toc_setting'] = settings['toc_pages']
        work.write_json('structure.json', structure)
    progress(f'書籍結構：{structure["source"]}，{len(structure["entries"])} 個標題')

    # 4 pages
    first, last = settings['pages'] or [1, doc.page_count]
    pages = list(range(first, min(last, doc.page_count) + 1))
    if not pages:
        raise ConversionError(f'the page range is past the last page ({doc.page_count})')
    todo = []
    for p in pages:
        if pages_kept and p not in redo:
            continue
        caller.check_stop()
        pi = page_input(work, doc, docling, info, structure, figures, p)
        pi.note = (notes or {}).get(p)
        digest = inputs_digest(pi, settings)
        if needs_work(work.read_page(p), digest, p in redo):
            todo.append((pi, digest))
    progress(f'頁面：{len(todo)} 頁要轉換（範圍 {first}–{pages[-1]}，共 {len(pages)} 頁）')
    try:
        if todo:
            observe('step', {'step': 'pages', 'todo': [pi.page for pi, _digest in todo]})
            run_pages(work, todo, settings, caller, progress, observe)
    except RunStopped:
        _report(work, pages, structure, figures, [], None)
        raise

    # 5 generate
    observe('step', {'step': 'generate'})
    records = page_records(work, range(first, pages[-1] + 1))
    records = {p: records.get(p) for p in pages}
    fig_files = {f['id']: f['file'] for f in figures if f.get('file')}
    assembly = assemble(records, structure['source'] != 'inferred', fig_files)
    if not assembly.chapters:
        _report(work, pages, structure, figures, assembly.problems, None)
        raise ConversionError('no page has content to write: see report.html')
    meta = info.get('metadata') or {}
    first_heading = next((ch.headings[0][1] for ch in assembly.chapters if ch.headings), None)
    title = settings['title'] or meta.get('title') or first_heading or 'Untitled'
    author = settings['author'] or meta.get('author')
    epub = os.path.abspath(out or default_output(work.path))
    write_epub(epub, assembly, title=title, author=author, pdf_sha256=pdf_sha, work_dir=work.path)

    # 6 report
    result = _report(work, pages, structure, figures, assembly.problems, epub)
    result.epub = epub
    return result


def _report(work: WorkDir, pages: list[int], structure: dict, figures: list, problems: list,
            epub: str | None) -> Result:
    records = page_records(work, pages)
    write_report(work, pages, records, structure, figures, problems, epub)
    counts: dict = {}
    for p in pages:
        status = records[p]['status'] if p in records else 'missing'
        counts[status] = counts.get(status, 0) + 1
    return Result(epub=epub, report=work.report, pages=counts, problems=problems,
                  structure_source=structure.get('source'))
