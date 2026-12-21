"""A PDF book as a translation project (plan/05-pdf2epub.md section 7):
a conversion stage before translation.

```
projects/<name>/source.pdf          the project's copy of the PDF
projects/<name>/conversion/         the work directory (src/pdf/workdir.py), plus state.json
projects/<name>/source.epub         written by generate
projects/<name>/project.json        written by generate (src/core/create.py, as `init`)
```

Stage (`conversion/state.json`): `converting` (pages to convert) →
`review` (every page done, EPUB not generated since the last change) →
`generated` (project.json matches the pages). A page edit or a redo after
generate goes back to `review`, a structure edit to `converting` (every
page is stale through its inputs digest).

Every operation that changes the conversion takes `project.lock` and is
refused (ConversionLockedError) once translation started: a segment other
than passthrough code is no longer `pending`."""

from __future__ import annotations

import os
import shutil
import uuid

from src.core import create as project_create
from src.core.project import ProjectLock, ProjectManager, SegmentStatus, sha256_file
from src.pdf import pipeline
from src.pdf.probe import open_pdf
from src.pdf.settings import merge
from src.pdf.workdir import WorkDir
from src.pdf.xhtml import clean_reply, shape_problems

SOURCE_PDF = 'source.pdf'
CONVERSION_DIR = 'conversion'
STATE_FILE = 'state.json'
BOOK_EPUB = 'book.epub'          # the last generated EPUB, in the conversion directory
STAGES = ('converting', 'review', 'generated')
STATE_VERSION = 1
NOTE_MAX = 2000


class PdfProjectError(Exception):
    """A conversion operation that cannot be done; the message is for the user."""


class ConversionLockedError(PdfProjectError):
    """Translation started: the conversion can no longer change (web: 409)."""


class PageEditError(PdfProjectError):
    """An edited page refused by the shape gate; `problems` lists why."""

    def __init__(self, problems: list[str]):
        super().__init__('XHTML 不符合格式：' + '；'.join(problems))
        self.problems = problems


def work_dir(project_dir: str) -> WorkDir:
    return WorkDir(os.path.join(project_dir, CONVERSION_DIR),
                   source_pdf=os.path.join(project_dir, SOURCE_PDF))


def is_pdf_project(project_dir: str) -> bool:
    return os.path.isfile(os.path.join(project_dir, CONVERSION_DIR, STATE_FILE))


def read_state(project_dir: str) -> dict:
    state = work_dir(project_dir).read_json(STATE_FILE)
    if state is None:
        raise PdfProjectError(f'不是 PDF 專案：{project_dir}')
    return state


def stage(project_dir: str) -> str | None:
    """The stage of a PDF project; None for any other directory."""
    return read_state(project_dir)['stage'] if is_pdf_project(project_dir) else None


def _write_state(work: WorkDir, state: dict, **changes) -> dict:
    state = {**state, **changes}
    work.write_json(STATE_FILE, state)
    return state


def translation_started(project_dir: str) -> bool:
    """Whether a segment (other than passthrough code, created translated)
    is no longer pending."""
    pm = ProjectManager(project_dir)
    if not pm.exists():
        return False
    pm.load()
    return any(s.status != SegmentStatus.PENDING and not s.passthrough for s in pm.data.segments)


class _Change:
    """A change of the conversion: the project lock held, refused once
    translation started."""

    def __init__(self, project_dir: str):
        self.project_dir = project_dir
        self.lock = ProjectLock(project_dir)

    def __enter__(self) -> tuple[WorkDir, dict]:
        read_state(self.project_dir)   # not a PDF project: no lock file is made
        self.lock.acquire()            # raises ProjectLockedError
        try:
            if translation_started(self.project_dir):
                raise ConversionLockedError(
                    '翻譯已開始：PDF 轉換已鎖定，頁面、結構與 EPUB 都不能再改（翻譯會對不上）')
            return work_dir(self.project_dir), read_state(self.project_dir)
        except BaseException:
            self.lock.release()
            raise

    def __exit__(self, *exc) -> None:
        self.lock.release()


def create(pdf_path: str, project_dir: str, overrides: dict | None = None) -> None:
    """A new PDF project in stage `converting`: the PDF copied in, the
    settings stored (validated first: SettingError leaves nothing). Raises
    PdfProjectError when the directory already holds a project."""
    if is_pdf_project(project_dir) or ProjectManager(project_dir).exists():
        raise PdfProjectError(f'專案已存在：{project_dir}')
    settings = merge(None, overrides or {})
    open_pdf(pdf_path).close()   # not a PDF: raises before anything is written
    os.makedirs(project_dir, exist_ok=True)
    with ProjectLock(project_dir):
        work = work_dir(project_dir)
        work.ensure()
        tmp = os.path.join(project_dir, f'.{SOURCE_PDF}.{uuid.uuid4().hex}.tmp')
        shutil.copyfile(pdf_path, tmp)
        os.replace(tmp, work.source_pdf)
        work.write_json('settings.json', settings)
        _write_state(work, {'version': STATE_VERSION}, stage='converting', problems=[])


def same_pdf(project_dir: str, pdf_path: str) -> bool:
    return sha256_file(work_dir(project_dir).source_pdf) == sha256_file(pdf_path)


def convert(project_dir: str, *, redo: set[int] | frozenset = frozenset(), note: str | None = None,
            overrides: dict | None = None, progress=lambda _msg: None, backend=None) -> pipeline.Result:
    """Run the conversion (resume): pages missing, failed or stale, and the
    pages in `redo` (also edited/approved ones), whose rebuild gets `note`.
    A run that completes leaves the stage `review`. Raises
    ConversionLockedError, ProjectLockedError, PdfProjectError (a page past
    the end, a note too long), and what pipeline.run raises (pages done are
    kept)."""
    if note is not None and len(note) > NOTE_MAX:
        raise PdfProjectError(f'說明太長（最多 {NOTE_MAX} 字元）')
    with _Change(project_dir) as (work, state):
        if redo:
            count = page_count(work)
            if count is not None and max(redo) > count:
                raise PdfProjectError(f'頁碼超出範圍：這本 PDF 有 {count} 頁')
        if state['stage'] == 'generated':
            state = _write_state(work, state, stage='review')   # the pages may change
        notes = {p: note for p in redo} if note else None
        result = pipeline.run(work.source_pdf, work, out=work.file(BOOK_EPUB), redo=set(redo),
                              overrides=overrides, progress=progress, backend=backend, notes=notes)
        _write_state(work, state, stage='review', problems=[list(p) for p in result.problems])
        return result


def generate(project_dir: str,
             progress=lambda _msg: None) -> tuple[pipeline.Result, project_create.Created]:
    """Assemble the EPUB from the page files as they are and create the
    translation project from it (as `init`; an existing project.json and
    source.epub are replaced, glossary.json kept, the event record set
    aside). Refused while pages are to be converted (stage `converting`).
    Raises ConversionLockedError, ProjectLockedError, PdfProjectError,
    pipeline.ConversionError, EPUBError."""
    with _Change(project_dir) as (work, state):
        if state['stage'] == 'converting':
            raise PdfProjectError('還有頁面要轉換（或書籍結構改過）：先執行轉換，再產生 EPUB')
        result = pipeline.run(work.source_pdf, work, out=work.file(BOOK_EPUB), from_step='generate',
                              progress=progress, backend=_NoCalls())
        created = project_create.create_project(project_dir, result.epub)
        _write_state(work, state, stage='generated', problems=[list(p) for p in result.problems])
        return result, created


class _NoCalls:
    """Generate makes no model call (the structure and pages exist)."""

    def complete(self, request, cancel=None):
        from src.llm import BackendUnavailableError
        raise BackendUnavailableError('generate makes no model call: convert first')


def edit_page(project_dir: str, page: int, xhtml: str) -> dict:
    """A person's XHTML for a page, through the shape gate (PageEditError);
    status `edited`, kept by later runs unless redone by name. Returns the
    page record."""
    xhtml = clean_reply(xhtml)
    problems = shape_problems(xhtml)
    if problems:
        raise PageEditError(problems)
    with _Change(project_dir) as (work, state):
        record = _record(work, page)
        record.update(status='edited', xhtml=xhtml)
        work.write_page(page, record)
        if state['stage'] == 'generated':
            _write_state(work, state, stage='review')
        return record


def approve_page(project_dir: str, page: int) -> dict:
    """A person accepts the page as it is: status `approved` (kept by later
    runs unless redone by name). A page without XHTML (failed) cannot be
    approved: redo or edit it. Returns the page record."""
    with _Change(project_dir) as (work, _state):
        record = _record(work, page)
        if record.get('status') == 'failed' and not (record.get('xhtml') or '').strip():
            raise PdfProjectError(f'第 {page} 頁沒有內容可核可：請重做或編輯')
        record['status'] = 'approved'
        work.write_page(page, record)
        return record


def _record(work: WorkDir, page: int) -> dict:
    record = work.read_page(page)
    if record is None:
        raise PdfProjectError(f'第 {page} 頁還沒有轉換')
    return record


STRUCTURE_FIELDS = ('level', 'label', 'title', 'printed_page', 'pdf_page')


def save_structure(project_dir: str, entries: list[dict]) -> dict:
    """The book structure as a person edited it (each entry: level 1–4,
    title, label, printed_page, pdf_page or None). Every page's inputs
    digest holds the structure, so a change makes the pages stale: the
    stage goes back to `converting` (edited/approved pages are kept by the
    next run). Returns the structure written."""
    with _Change(project_dir) as (work, state):
        structure = work.read_json('structure.json')
        if structure is None:
            raise PdfProjectError('書籍結構還沒有產生：先執行轉換')
        clean = _check_entries(entries, page_count(work))
        old = [{k: e.get(k) for k in STRUCTURE_FIELDS} for e in structure.get('entries', [])]
        if [{k: e[k] for k in STRUCTURE_FIELDS} for e in clean] == old:
            return structure
        structure = dict(structure, entries=clean, edited=True)
        if not clean:
            structure['source'] = 'inferred'
        elif structure.get('source') == 'inferred':
            structure['source'] = 'edited'
        work.write_json('structure.json', structure)
        _write_state(work, state, stage='converting')
        return structure


def _check_entries(entries, pages: int | None) -> list[dict]:
    if not isinstance(entries, list):
        raise PdfProjectError('結構必須是項目清單')
    out = []
    for n, e in enumerate(entries, start=1):
        if not isinstance(e, dict):
            raise PdfProjectError(f'第 {n} 項不是物件')
        level = e.get('level')
        if not isinstance(level, int) or isinstance(level, bool) or not 1 <= level <= 4:
            raise PdfProjectError(f'第 {n} 項：level 必須是 1–4')
        title = e.get('title')
        if not isinstance(title, str) or not title.strip():
            raise PdfProjectError(f'第 {n} 項：title 不能是空的')
        pdf_page = e.get('pdf_page')
        if pdf_page is not None and (not isinstance(pdf_page, int) or isinstance(pdf_page, bool)
                                     or pdf_page < 1 or (pages is not None and pdf_page > pages)):
            raise PdfProjectError(f'第 {n} 項：pdf_page 必須是 1–{pages or "?"} 或空白')
        out.append({'id': f'e{n}', 'level': level, 'label': str(e.get('label') or '').strip(),
                    'title': title.strip(), 'printed_page': str(e.get('printed_page') or '').strip(),
                    'pdf_page': pdf_page})
    return out


def page_count(work: WorkDir) -> int | None:
    probe = work.read_json('probe.json')
    return probe['pages'] if probe else None


def status(project_dir: str) -> dict:
    """The conversion at a glance: stage, page counts by status (`missing`:
    not converted yet), the disputed and failed pages, tokens and calls,
    the structure's source, the problems of the last assembly, and whether
    translation started (the conversion is then locked)."""
    state = read_state(project_dir)
    work = work_dir(project_dir)
    count = page_count(work)
    settings = work.read_json('settings.json') or {}
    first, last = settings.get('pages') or [1, count or 0]
    last = min(last, count or 0)
    counts: dict = {}
    lists: dict = {'disputed': [], 'failed': []}
    tokens_in = tokens_out = calls = 0
    structure = work.read_json('structure.json')
    for c in (structure or {}).get('calls') or []:
        calls += 1
        tokens_in += c.get('tokens_in') or 0
        tokens_out += c.get('tokens_out') or 0
    for p in range(first, last + 1):
        record = work.read_page(p)
        st = record['status'] if record else 'missing'
        counts[st] = counts.get(st, 0) + 1
        if st in lists:
            lists[st].append(p)
        for c in (record or {}).get('calls') or []:
            calls += 1
            tokens_in += c.get('tokens_in') or 0
            tokens_out += c.get('tokens_out') or 0
    return {
        'stage': state['stage'],
        'pages': count,
        'range': [first, last] if count else None,
        'counts': counts,
        'disputed': lists['disputed'],
        'failed': lists['failed'],
        'calls': calls,
        'tokens_in': tokens_in,
        'tokens_out': tokens_out,
        'structure': (structure or {}).get('source'),
        'entries': len((structure or {}).get('entries') or []),
        'problems': state.get('problems') or [],
        'project': ProjectManager(project_dir).exists(),
        'translation_started': translation_started(project_dir),
    }
