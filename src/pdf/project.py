"""A PDF book as a translation project (plan/05-pdf2epub.md section 7):
a conversion stage before translation.

```
projects/<name>/source.pdf          the project's copy of the PDF
projects/<name>/conversion/         the work directory (src/pdf/workdir.py), plus state.json
projects/<name>/source.epub         written by generate
projects/<name>/project.json        written by generate (src/core/create.py, as `init`)
```

Stage (`conversion/state.json`): `converting` (pages to convert, or a
conversion run going on or interrupted) →
`review` (a conversion run completed, EPUB not generated since) →
`generated` (project.json matches the pages). A page edit or a redo after
generate goes back to `review`, a structure edit to `converting` (every
page is stale through its inputs digest).

Every operation that changes the conversion takes `project.lock` and is
refused (ConversionLockedError) once translation started: a segment other
than passthrough code is no longer `pending`, or has a saved translation.
In one process (the web server, whose threads share `project.lock`) a
change also holds an in-process lock of its own (a second change at the
same time gets ProjectLockedError at once) and takes `project_mutex` for
its checks and its writes of `project.json`/`state.json`; the caller tells
it whether a translation task of the project is active (`busy`)."""

from __future__ import annotations

import os
import shutil
import threading
import uuid
from collections.abc import Callable

import src.llm as llm
from src.core import create as project_create
from src.core.project import (ProjectData, ProjectLock, ProjectLockedError, ProjectManager, SegmentStatus,
                              call_settings, project_mutex, sha256_file)
from src.pdf import pipeline
from src.pdf.pages import page_status
from src.pdf.probe import count_pages
from src.pdf.settings import SettingError, merge
from src.pdf.workdir import WorkDir
from src.pdf.xhtml import clean_reply, shape_problems

SOURCE_PDF = 'source.pdf'
CONVERSION_DIR = 'conversion'
STATE_FILE = 'state.json'
BOOK_EPUB = 'book.epub'          # the last generated EPUB, in the conversion directory
STAGES = ('converting', 'review', 'generated')
STATE_VERSION = 1
# What follows a completed conversion in the web: stop for the review, or
# generate and translate at once (kept in state.json, so a resumed run knows)
AFTER = ('review', 'translate')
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
    is no longer pending or has a saved translation (a review save keeps
    the segment pending)."""
    pm = ProjectManager(project_dir)
    if not pm.exists():
        return False
    pm.load()
    return any(not s.passthrough and (s.status != SegmentStatus.PENDING
                                      or (s.translated_text or '').strip())
               for s in pm.data.segments)


def translation_refused(project_dir: str) -> str | None:
    """Why translation cannot start: a PDF project whose stage is not
    `generated` (its project.json is older than the pages); None otherwise.
    Callers check it under the project lock (CLI start, web start and
    retranslate, review save/approve); also while this process changes the
    conversion (a generate replaces project.json; never blocks)."""
    if changing(project_dir):
        return 'PDF 轉換正在變更中，請稍候再試'
    current = stage(project_dir)
    if current is None or current == 'generated':
        return None
    step = 'translate.py pdf convert' if current == 'converting' else 'translate.py pdf generate'
    return (f'PDF 轉換改過（階段：{current}），可翻譯的 EPUB 已過期：'
            f'先重新產生 EPUB（{step} -p 專案目錄），再開始翻譯')


# Conversion changes running in this process: real project path -> Lock
_changes: dict[str, threading.Lock] = {}
_changes_guard = threading.Lock()


def _change_lock(project_dir: str) -> threading.Lock:
    key = os.path.realpath(project_dir)
    with _changes_guard:
        return _changes.setdefault(key, threading.Lock())


def changing(project_dir: str) -> bool:
    """Whether a conversion change of the project runs in this process."""
    with _changes_guard:
        lock = _changes.get(os.path.realpath(project_dir))
    return lock is not None and lock.locked()


class _Change:
    """A change of the conversion: the project lock held, refused once
    translation started or while `busy()` says a translation task of the
    project is active (the web passes its TaskManager's check; the CLI
    needs none: a run elsewhere holds `project.lock`). A second change of
    the project in this process is refused at once (ProjectLockedError),
    so a long convert never blocks a request thread. `mutex` (the
    project's in-process mutex) is held for the checks; hold it for writes
    of state.json and project.json too (`write_state`)."""

    def __init__(self, project_dir: str, busy: Callable[[], bool] | None = None):
        self.project_dir = project_dir
        self.lock = ProjectLock(project_dir)
        self.mutex = project_mutex(project_dir)
        self.busy = busy
        self.change = _change_lock(project_dir)

    def __enter__(self) -> tuple[WorkDir, dict]:
        read_state(self.project_dir)   # not a PDF project: no lock file is made
        if not self.change.acquire(blocking=False):
            raise ProjectLockedError(f'PDF 轉換正在進行另一項變更：{self.project_dir}')
        try:
            with self.mutex:
                self._check_busy()
                self.lock.acquire()            # raises ProjectLockedError
                try:
                    self._check_started()
                    return work_dir(self.project_dir), read_state(self.project_dir)
                except BaseException:
                    self.lock.release()
                    raise
        except BaseException:
            self.change.release()
            raise

    def _check_busy(self) -> None:
        if self.busy is not None and self.busy():
            raise ProjectLockedError(f'專案正在翻譯中：{self.project_dir}')

    def _check_started(self) -> None:
        if translation_started(self.project_dir):
            raise ConversionLockedError(
                '翻譯已開始：PDF 轉換已鎖定，頁面、結構與 EPUB 都不能再改（翻譯會對不上）')

    def write_state(self, work: WorkDir, state: dict, **changes) -> dict:
        with self.mutex:
            return _write_state(work, state, **changes)

    def __exit__(self, *exc) -> None:
        self.lock.release()
        self.change.release()


def create(pdf_path: str, project_dir: str, overrides: dict | None = None,
           after: str = 'review', translation: dict | None = None) -> None:
    """A new PDF project in stage `converting`: the PDF copied in, the
    settings stored (validated first: SettingError leaves nothing). `after`:
    see AFTER; `translation`: see _translation_data. Raises PdfProjectError when the directory already holds a
    project or the PDF needs a password."""
    if is_pdf_project(project_dir) or ProjectManager(project_dir).exists():
        raise PdfProjectError(f'專案已存在：{project_dir}')
    settings = merge(None, overrides or {})
    chosen = _choice(_translation_data(project_dir, None, translation)) if translation else None
    count = count_pages(pdf_path)   # not a PDF: raises before anything is written
    if count is None:
        raise PdfProjectError('PDF 有密碼保護，無法讀取')
    _check_ranges(settings, count)
    os.makedirs(project_dir, exist_ok=True)
    with ProjectLock(project_dir):
        work = work_dir(project_dir)
        work.ensure()
        tmp = os.path.join(project_dir, f'.{SOURCE_PDF}.{uuid.uuid4().hex}.tmp')
        shutil.copyfile(pdf_path, tmp)
        os.replace(tmp, work.source_pdf)
        work.write_json('settings.json', settings)
        _write_state(work, {'version': STATE_VERSION}, stage='converting', problems=[], after=after,
                     translation=chosen)


def same_pdf(project_dir: str, pdf_path: str) -> bool:
    return sha256_file(work_dir(project_dir).source_pdf) == sha256_file(pdf_path)


def convert(project_dir: str, *, redo: set[int] | frozenset = frozenset(), note: str | None = None,
            overrides: dict | None = None, progress=lambda _msg: None, backend=None,
            busy: Callable[[], bool] | None = None, cancel: threading.Event | None = None,
            observe=lambda _event, _data: None, after: str | None = None,
            translation: dict | None = None) -> pipeline.Result:
    """Run the conversion (resume): pages missing, failed or stale, and the
    pages in `redo` (also edited/approved ones), whose rebuild gets `note`.
    The overrides are checked first (SettingError changes nothing); the
    stage is `converting` while the run goes on and becomes `review` only
    when it completes, so an interrupted run (new settings stored, pages
    missing) cannot be generated. `busy`: see _Change; `cancel`, `observe`:
    see pipeline.run. The redo pages with their note are kept in the state
    until their page record is written, and taken up by the next run when
    this one is interrupted; `redo_only` in the state: the run began from a
    completed conversion only to redo pages (see _settle). `after` (None: as stored) is stored, but a redo
    sets it to `review` (a person is looking at pages), as does a run that
    leaves a failed page: its text would be missing from the translation,
    which then locks the page. `translation`: see
    _translation_data, kept in the state for the next generate. Raises
    ConversionLockedError, ProjectLockedError, PdfProjectError (a page past
    the end, a note too long), SettingError, and what pipeline.run raises
    (pages done are kept)."""
    change = _Change(project_dir, busy)
    with change as (work, state):
        _check_convert(work, redo, note, overrides)
        chosen = state.get('translation')
        if translation:
            chosen = _choice(_translation_data(project_dir, chosen, translation))
        # Whether a cancelled redo is all that keeps the stage from `review`
        redo_only = (not any(v is not None for v in (overrides or {}).values())
                     and (bool(redo) if state['stage'] != 'converting' else bool(state.get('redo_only'))))
        waiting = {**(state.get('redo') or {}), **{str(p): note for p in sorted(redo)}}
        state = change.write_state(work, state, stage='converting', translation=chosen, redo=dict(waiting),
                                   redo_only=redo_only,
                                   after='review' if redo else after or state.get('after') or 'review')

        def seen(event: str, data: dict) -> None:   # `page`: one at a time (run_pages' lock)
            if event == 'page' and str(data['n']) in waiting:
                del waiting[str(data['n'])]
                change.write_state(work, state, redo=dict(waiting))
            observe(event, data)
        result = pipeline.run(work.source_pdf, work, out=work.file(BOOK_EPUB), redo=set(map(int, waiting)),
                              overrides=overrides, progress=progress, backend=backend,
                              notes={int(p): n for p, n in waiting.items() if n}, cancel=cancel, observe=seen)
        change.write_state(work, state, stage='review', problems=[list(p) for p in result.problems], redo={},
                           redo_only=False,
                           after='review' if result.pages.get('failed') else state['after'])
        return result


def _check_convert(work: WorkDir, redo, note: str | None, overrides: dict | None) -> None:
    if note is not None and len(note) > NOTE_MAX:
        raise PdfProjectError(f'說明太長（最多 {NOTE_MAX} 字元）')
    count = page_count(work)
    if redo and (min(redo) < 1 or (count is not None and max(redo) > count)):
        raise PdfProjectError(f'頁碼超出範圍：這本 PDF 有 {count or "?"} 頁')
    merge(work.read_json('settings.json'), overrides or {})   # raises SettingError
    if any(isinstance((overrides or {}).get(key), list) for key in RANGES):
        if count is None:   # not probed yet
            count = count_pages(work.source_pdf)
        _check_ranges(overrides, count)


RANGES = {'pages': '頁面範圍', 'toc_pages': '目錄所在頁'}


def _check_ranges(settings: dict, count: int) -> None:
    """SettingError for a page range past the end of the PDF."""
    for key, label in RANGES.items():
        value = settings.get(key)
        if isinstance(value, list) and value[1] > count:
            raise SettingError(f'{label} {value[0]}-{value[1]} 超出範圍：這本 PDF 有 {count} 頁')


def check_convert(project_dir: str, *, redo: set[int] | frozenset = frozenset(), note: str | None = None,
                  overrides: dict | None = None, translation: dict | None = None,
                  busy: Callable[[], bool] | None = None) -> None:
    """Raise what `convert` with these arguments would refuse before it
    starts (the web answers with it; the run itself goes on in a thread)."""
    with _Change(project_dir, busy) as (work, state):
        _check_convert(work, redo, note, overrides)
        _translation_data(project_dir, state.get('translation'), translation)


# The translation settings a regenerated project keeps (model set, brief set)
KEPT_SETTINGS = ('backend', 'model', 'effort', 'timeout', 'brief')


def _translation_data(project_dir: str, stored: dict | None, choice: dict | None = None) -> ProjectData:
    """The settings the generated project gets, as a ProjectData: those of
    its project.json, or for a first generate the default provider with
    its default model (as create_project); then the
    `stored` choice of the state as it is (a `_choice`: its model may no
    longer be offered), then `choice` ({backend, model, effort}, all optional)
    by the rules of select_model (its SettingError). Nothing is saved."""
    pm = ProjectManager(project_dir)
    if pm.exists():
        pm.load()
    else:
        pm.data = ProjectData(epub_path='', project_dir=project_dir)
        pm.select_model(llm.DEFAULT_PROVIDER, None)
    if stored:
        pm.data.backend, pm.data.model = llm.provider_name(stored['backend']), stored['model']
        pm.data.effort = stored['effort']
    if choice:
        pm.select_model(choice.get('backend'), choice.get('model'), effort=choice.get('effort'))
    return pm.data


def _choice(data: ProjectData) -> dict:
    settings = call_settings(data)
    return {'backend': settings.provider, 'model': settings.model, 'effort': settings.effort}


def default_translation() -> dict:
    """{backend, model, effort} a first generate gives without a choice."""
    pm = ProjectManager('')
    pm.data = ProjectData(epub_path='', project_dir='')
    pm.select_model(llm.DEFAULT_PROVIDER, None)
    return _choice(pm.data)


def next_translation(project_dir: str) -> dict:
    """{backend, model, effort} the next generate gives the project."""
    return _choice(_translation_data(project_dir, read_state(project_dir).get('translation')))


def generate(project_dir: str, progress=lambda _msg: None, busy: Callable[[], bool] | None = None,
             translation: dict | None = None) -> tuple[pipeline.Result, project_create.Created]:
    """Assemble the EPUB from the page files as they are and create the
    translation project from it (as `init`; an existing project.json and
    source.epub are replaced, glossary.json and the translation settings
    (KEPT_SETTINGS) kept, the event record set aside). Refused while pages
    are to be converted (stage `converting`). The translation settings of
    a first generate, and the choices (the one in the state, used up here,
    then `translation`): see _translation_data. `busy`: see _Change. Raises
    SettingError (nothing changed), ConversionLockedError, ProjectLockedError, PdfProjectError,
    pipeline.ConversionError, EPUBError."""
    change = _Change(project_dir, busy)
    with change as (work, state):
        if state['stage'] == 'converting':
            raise PdfProjectError('還有頁面要轉換（或書籍結構改過）：先執行轉換，再產生 EPUB')
        choices = (state.get('translation'), translation)
        _translation_data(project_dir, *choices)   # refused before anything is written
        result = pipeline.run(work.source_pdf, work, out=work.file(BOOK_EPUB), from_step='generate',
                              progress=progress, backend=_NoCalls())
        with change.mutex:
            # checked again: the mutex was free while the EPUB was assembled
            change._check_busy()
            change._check_started()
            data = _translation_data(project_dir, *choices)
            created = project_create.create_project(project_dir, result.epub)
            for name in KEPT_SETTINGS:
                setattr(created.pm.data, name, getattr(data, name))
            created.pm.save()
            _write_state(work, state, stage='generated', after='review', translation=None,
                         problems=[list(p) for p in result.problems])
        return result, created


class _NoCalls:
    """Generate makes no model call (the structure and pages exist)."""

    def complete(self, request, cancel=None):
        from src.llm import BackendUnavailableError
        raise BackendUnavailableError('generate makes no model call: convert first')


def edit_page(project_dir: str, page: int, xhtml: str,
              busy: Callable[[], bool] | None = None) -> dict:
    """A person's XHTML for a page, through the shape gate (PageEditError);
    status `edited`, kept by later runs unless redone by name. Returns the
    page record."""
    xhtml = clean_reply(xhtml)
    problems = shape_problems(xhtml)
    if problems:
        raise PageEditError(problems)
    change = _Change(project_dir, busy)
    with change as (work, state), change.mutex:
        record = _record(work, page)
        record.update(status='edited', xhtml=xhtml)
        _settle(work, state, page, record)
        if state['stage'] == 'generated':
            _write_state(work, read_state(project_dir), stage='review')
        return record


def approve_page(project_dir: str, page: int, busy: Callable[[], bool] | None = None) -> dict:
    """A person accepts the page as it is: status `approved` (kept by later
    runs unless redone by name). A page without XHTML (failed) cannot be
    approved: redo or edit it. Returns the page record."""
    change = _Change(project_dir, busy)
    with change as (work, state), change.mutex:
        record = _record(work, page)
        if record.get('status') == 'failed' and not (record.get('xhtml') or '').strip():
            raise PdfProjectError(f'第 {page} 頁沒有內容可核可：請重做或編輯')
        record['status'] = 'approved'
        _settle(work, state, page, record)
        return record


def _settle(work: WorkDir, state: dict, page: int, record: dict) -> None:
    """Write a page a person decided on: a redo that failed is history, and
    one still waiting (an interrupted run) must not overwrite it. With the
    last one of a redo-only run cancelled the conversion is complete again."""
    record['issues'] = [i for i in record.get('issues') or [] if i.get('kind') != 'redo_failed']
    work.write_page(page, record)
    if str(page) in (state.get('redo') or {}):
        waiting = {p: n for p, n in state['redo'].items() if p != str(page)}
        back = {'stage': 'review', 'redo_only': False} if state.get('redo_only') and not waiting else {}
        _write_state(work, state, redo=waiting, **back)


def _record(work: WorkDir, page: int) -> dict:
    record = work.read_page(page)
    if record is None:
        raise PdfProjectError(f'第 {page} 頁還沒有轉換')
    return record


STRUCTURE_FIELDS = ('level', 'label', 'title', 'printed_page', 'pdf_page')


def save_structure(project_dir: str, entries: list[dict],
                   busy: Callable[[], bool] | None = None) -> dict:
    """The book structure as a person edited it (each entry: level 1–4,
    title, label, printed_page, pdf_page or None). Every page's inputs
    digest holds the structure, so a change makes the pages stale: the
    stage goes back to `converting` (edited/approved pages are kept by the
    next run). Returns the structure written."""
    change = _Change(project_dir, busy)
    with change as (work, state), change.mutex:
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
        _write_state(work, state, stage='converting', redo_only=False)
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


def book_info(project_dir: str) -> tuple[str, str | None]:
    """(title, author) of a PDF project before its EPUB exists: the
    settings, else the PDF metadata, else the directory name / None."""
    work = work_dir(project_dir)
    settings = work.read_json('settings.json') or {}
    meta = (work.read_json('probe.json') or {}).get('metadata') or {}
    return (settings.get('title') or meta.get('title') or os.path.basename(os.path.normpath(project_dir)),
            settings.get('author') or meta.get('author'))


def status(project_dir: str) -> dict:
    """The conversion at a glance: stage, page counts by status (`missing`:
    not converted yet), each page's status as the web shows it, the disputed and failed pages, tokens and calls,
    the structure's source, the problems of the last assembly, and whether
    translation started (the conversion is then locked)."""
    state = read_state(project_dir)
    work = work_dir(project_dir)
    count = page_count(work)
    settings = work.read_json('settings.json') or {}
    first, last = settings.get('pages') or [1, count or 0]
    last = min(last, count or 0)
    counts: dict = {}
    statuses: dict = {}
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
        statuses[p] = page_status(record)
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
        'statuses': statuses,
        'disputed': lists['disputed'],
        'failed': lists['failed'],
        'redo': sorted(int(p) for p in state.get('redo') or {}),   # asked for, not done yet
        'calls': calls,
        'tokens_in': tokens_in,
        'tokens_out': tokens_out,
        'structure': (structure or {}).get('source'),
        'entries': len((structure or {}).get('entries') or []),
        'problems': state.get('problems') or [],
        'after': state.get('after') or 'review',
        'project': ProjectManager(project_dir).exists(),
        'translation_started': translation_started(project_dir),
    }
