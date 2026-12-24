"""Conversion blueprint: a PDF project's conversion stage (src/pdf/project.py)
and its background task (src/web/conversion_tasks.py). JSON errors: 404 no
PDF project, 409 busy or locked (`locked: true` once translation started),
422 a page edit the shape gate refused, 400 anything else that cannot be
done. Also the web pages of that stage."""

from __future__ import annotations

import json
import os

from flask import Blueprint, Response, abort, current_app, jsonify, request, send_file, send_from_directory, url_for

from src.core.project import SettingError as TranslationSettingError
from src.core.translator import available_providers
from src.epub.extractor import EPUBError
from src.pdf import project as pdf_project
from src.pdf import settings as pdf_settings
from src.pdf.pages import page_status
from src.pdf.pipeline import ConversionError
from src.pdf.xhtml import preview_html
from src.web import views
from src.web.conversion_tasks import conversion_workers, conversions, status_counts, translating
from src.web.tasks import TaskManager

conversion_bp = Blueprint('conversion', __name__)

BASE = '/api/projects/<project_name>/conversion'
# The settings a request may carry (the rest are CLI only)
SETTING_KEYS = ('rebuild_provider', 'rebuild_model', 'rebuild_effort', 'check_provider', 'check_model',
                'check_effort', 'workers', 'timeout', 'pages', 'toc_pages', 'title', 'author')
FLAGGED = ('disputed', 'failed')


# --- errors --------------------------------------------------------------------

@conversion_bp.errorhandler(pdf_project.ConversionLockedError)
def _locked(e):
    return jsonify({'error': str(e), 'locked': True}), 409


@conversion_bp.errorhandler(pdf_project.PageEditError)
def _page_refused(e):
    return jsonify({'error': str(e), 'problems': e.problems}), 422


@conversion_bp.errorhandler(pdf_project.PdfProjectError)
@conversion_bp.errorhandler(ConversionError)
@conversion_bp.errorhandler(EPUBError)
@conversion_bp.errorhandler(pdf_settings.SettingError)
@conversion_bp.errorhandler(TranslationSettingError)
def _refused(e):
    return jsonify({'error': str(e)}), 400


@conversion_bp.errorhandler(404)
def _not_found(e):
    return jsonify({'error': e.description}), 404


# --- request helpers --------------------------------------------------------------

def _project_dir(project_name: str) -> str:
    project_dir = os.path.join(current_app.config['PROJECTS_DIR'], project_name)
    if not pdf_project.is_pdf_project(project_dir):
        abort(404, '找不到這個 PDF 專案')
    return project_dir


def _body() -> dict:
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def read_settings(raw) -> dict:
    """The conversion settings of a request as overrides for
    `settings.merge`: left out or null is kept, '' clears a title or author,
    a page range is [first, last], 'A-B' or 'all'/'auto'. Raises
    SettingError (the values themselves are checked by `merge`)."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise pdf_settings.SettingError('settings 必須是物件')
    out = {}
    for key, value in raw.items():
        if key not in SETTING_KEYS:
            raise pdf_settings.SettingError(f'未知的設定：{key}')
        if value is None:
            continue
        if key in ('workers', 'timeout'):
            valid = _is_int(value)
        elif key in ('pages', 'toc_pages'):
            if isinstance(value, str):
                value = pdf_settings.parse_range(value)
            valid = isinstance(value, str) or (isinstance(value, list) and all(map(_is_int, value)))
        else:
            valid = isinstance(value, str)
            if valid and key in ('title', 'author'):
                value = value.strip() or pdf_settings.CLEAR
        if not valid:
            raise pdf_settings.SettingError(f'{key} 的值不正確')
        out[key] = value
    return out


def read_after(value) -> str | None:
    if value is not None and value not in pdf_project.AFTER:
        raise pdf_settings.SettingError('after 必須是 review 或 translate')
    return value


def read_translation(raw) -> dict | None:
    """The `translation` of a request ({backend, model, effort}, all
    optional; the values are checked by select_model's rules)."""
    if raw is None:
        return None
    if (not isinstance(raw, dict) or not set(raw) <= {'backend', 'model', 'effort'}
            or not all(v is None or isinstance(v, str) for v in raw.values())):
        raise pdf_settings.SettingError('translation 只能有 backend、model、effort，且必須是文字')
    return raw


def _note(data: dict) -> str | None:
    note = data.get('note')
    if note is not None and not isinstance(note, str):
        raise pdf_project.PdfProjectError('note 必須是文字')
    return (note or '').strip() or None


def _started(task):
    return jsonify({'status': 'ok', 'task': task.view()})


# --- the conversion and its task -----------------------------------------------------

def conversion_data(project_name: str, project_dir: str) -> dict:
    info = pdf_project.status(project_dir)
    title, author = pdf_project.book_info(project_dir)
    work = pdf_project.work_dir(project_dir)
    return {
        'name': project_name,
        'title': title,
        'author': author,
        'stage': info['stage'],
        'locked': info['translation_started'] or TaskManager().task_active(project_name),
        'task': conversions.view(project_dir),
        'page_count': info['pages'],   # of the PDF; null before the first run read it
        'pages': [{'n': n, 'status': status} for n, status in info['statuses'].items()],
        'counts': status_counts(info),
        'redo': info['redo'],   # asked for in a run that was interrupted (or still going on)
        # why the pages that wait for the user do (the texts of their page files)
        'flagged': [{'n': n, 'status': status, **_reasons(work.read_page(n) or {})}
                    for n, status in info['statuses'].items() if status in FLAGGED],
        'settings': pdf_settings.read(work.read_json('settings.json')),
        'structure': {'kind': info['structure'], 'headings': info['entries']},
        'problems': [{'page': page, 'message': message} for page, message in info['problems']],
        'tokens': {'in': info['tokens_in'], 'out': info['tokens_out'], 'calls': info['calls']},
        'after': info['after'],
        'translation': pdf_project.next_translation(project_dir),
        'epub_ready': _epub_ready(work, info['stage']),
    }


def _reasons(record: dict) -> dict:
    return {
        'issues': record.get('issues') or [],
        'fixed': bool(record.get('fixed')),              # the issues were fixed by the model
        'gate_problems': record.get('gate_problems') or [],   # why a failed page has no XHTML
        'error': record.get('error'),
    }


def _epub_ready(work, stage: str) -> bool:
    """book.epub is the book of the pages as they are (a conversion writes
    one too, which edits and approvals of the review do not reach)."""
    return stage == 'generated' and work.exists(pdf_project.BOOK_EPUB)


@conversion_bp.route(BASE)
def get_conversion(project_name: str):
    return jsonify(conversion_data(project_name, _project_dir(project_name)))


@conversion_bp.route(f'{BASE}/stream')
def conversion_stream(project_name: str):
    """SSE: `snapshot` (as GET), then the running task's `step`, `page` and
    `state` events. Ends once the task has ended (at once when none runs)."""
    project_dir = _project_dir(project_name)
    task = conversions.get(project_dir)
    # Before the snapshot: an event in between is repeated, not lost
    cursor = task.progress.cursor_end if task else 0
    running = task is not None and not task.done.is_set()
    snapshot = conversion_data(project_name, project_dir)

    def generate():
        def line(event, data):
            return f'event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n'
        yield line('snapshot', snapshot)
        seen = cursor
        while running:
            events, seen = task.progress.iter_from(seen, timeout=30)
            if not events:
                yield ': keepalive\n\n'
            for msg in events:
                yield line(msg['event'], msg['data'])
                if msg['event'] == 'state' and msg['data']['state'] != 'running' and not msg['data']['ending']:
                    return

    return Response(generate(), mimetype='text/event-stream',
                    headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})


@conversion_bp.route(f'{BASE}/start', methods=['POST'])
def start_conversion(project_name: str):
    """Start or resume. Body: `redo` (page numbers), `note` (for those
    pages), `settings`, `after`, `translation`; all optional."""
    _project_dir(project_name)
    data = _body()
    redo = data.get('redo') or []
    if not isinstance(redo, list) or not all(map(_is_int, redo)):
        raise pdf_project.PdfProjectError('redo 必須是頁碼清單')
    return _started(conversions.start(
        project_name, current_app.config['PROJECTS_DIR'], redo=set(redo), note=_note(data),
        overrides=read_settings(data.get('settings')), after=read_after(data.get('after')),
        translation=read_translation(data.get('translation'))))


@conversion_bp.route(f'{BASE}/pause', methods=['POST'])
def pause_conversion(project_name: str):
    """Cancel the calls in flight; the pages done are kept."""
    task = conversions.get(_project_dir(project_name))
    if task is None or not task.pause():
        ending = task is not None and not task.done.is_set()
        return jsonify({'error': '轉換正在收尾，不能暫停' if ending else '沒有進行中的轉換', 'ending': ending}), 409
    return _started(task)


def page_providers() -> list[dict]:
    """The providers, each with the model a page role takes when it changes
    to that provider (`page_model`)."""
    return [{**p, 'page_model': pdf_settings.ROLE_MODELS.get(p['name'], p['default_model'])}
            for p in available_providers()]


@conversion_bp.route('/api/conversion/models')
def conversion_models():
    """The providers and their models (a conversion takes only those with
    `images`), and the default settings, for the page that creates a project."""
    return jsonify({
        'providers': page_providers(),
        'defaults': {key: pdf_settings.DEFAULTS[key] for key in SETTING_KEYS},
        'workers_max': pdf_settings.MAX_WORKERS,
        'timeout_min': pdf_settings.TIMEOUT_RANGE[0],
        'timeout_max': pdf_settings.TIMEOUT_RANGE[1],
    })


# --- pages ---------------------------------------------------------------------

def _page_data(project_name: str, project_dir: str, n: int) -> dict:
    info = pdf_project.status(project_dir)
    if n not in info['statuses']:
        abort(404, f'沒有第 {n} 頁')
    work = pdf_project.work_dir(project_dir)
    record = work.read_page(n) or {}
    files = {f['id']: os.path.basename(f['file']) for f in work.read_json('figures.json', []) if f.get('file')}

    def figure_url(figure_id):
        name = files.get(figure_id)
        return name and url_for('conversion.figure', project_name=project_name, filename=name)

    flagged = [p for p, status in info['statuses'].items() if status in FLAGGED]
    return {
        'n': n,
        'status': page_status(record or None),
        'xhtml': record.get('xhtml') or '',
        'html': preview_html(record.get('xhtml') or '', figure_url),
        **_reasons(record),
        'note': record.get('note'),
        'task': conversions.view(project_dir),
        'flagged': flagged,
        'redo_waiting': n in info['redo'],
        'prev_flagged': max((p for p in flagged if p < n), default=None),
        'next_flagged': min((p for p in flagged if p > n), default=None),
        'pages': info['pages'],
        'stage': info['stage'],
        'locked': info['translation_started'] or TaskManager().task_active(project_name),
    }


@conversion_bp.route(f'{BASE}/pages/<int:n>')
def get_page(project_name: str, n: int):
    return jsonify(_page_data(project_name, _project_dir(project_name), n))


@conversion_bp.route(f'{BASE}/pages/<int:n>', methods=['PUT'])
def edit_page(project_name: str, n: int):
    project_dir = _project_dir(project_name)
    xhtml = _body().get('xhtml')
    if not isinstance(xhtml, str):
        raise pdf_project.PdfProjectError('請提供 xhtml 文字')
    pdf_project.edit_page(project_dir, n, xhtml, busy=translating(project_name))
    return jsonify(_page_data(project_name, project_dir, n))


@conversion_bp.route(f'{BASE}/pages/<int:n>/approve', methods=['POST'])
def approve_page(project_name: str, n: int):
    project_dir = _project_dir(project_name)
    pdf_project.approve_page(project_dir, n, busy=translating(project_name))
    return jsonify(_page_data(project_name, project_dir, n))


@conversion_bp.route(f'{BASE}/pages/<int:n>/redo', methods=['POST'])
def redo_page(project_name: str, n: int):
    """Convert the page again, with an optional note for the model, as the
    project's conversion task."""
    _project_dir(project_name)
    return _started(conversions.start(project_name, current_app.config['PROJECTS_DIR'], redo={n},
                                      note=_note(_body())))


@conversion_bp.route(f'{BASE}/pages/<int:n>/image')
def page_image(project_name: str, n: int):
    path = pdf_project.work_dir(_project_dir(project_name)).page_png(n)
    if not os.path.isfile(path):
        abort(404, f'第 {n} 頁還沒有圖片')
    return send_file(os.path.abspath(path), mimetype='image/png')


@conversion_bp.route(f'{BASE}/figures/<filename>')
def figure(project_name: str, filename: str):
    # refuses a name that leaves the directory (404)
    return send_from_directory(pdf_project.work_dir(_project_dir(project_name)).file('images'), filename)


# --- structure, generate --------------------------------------------------------------

def _structure_data(project_name: str, project_dir: str) -> dict:
    structure = pdf_project.work_dir(project_dir).read_json('structure.json') or {}
    return {
        'kind': structure.get('source'),
        'entries': [{key: e.get(key) for key in pdf_project.STRUCTURE_FIELDS}
                    for e in structure.get('entries') or []],
        'stage': pdf_project.stage(project_dir),
        'task': conversions.view(project_dir),
        'locked': pdf_project.translation_started(project_dir) or TaskManager().task_active(project_name),
    }


@conversion_bp.route(f'{BASE}/structure')
def get_structure(project_name: str):
    return jsonify(_structure_data(project_name, _project_dir(project_name)))


@conversion_bp.route(f'{BASE}/structure', methods=['PUT'])
def save_structure(project_name: str):
    """A change makes the pages stale: `stage` is then `converting`."""
    project_dir = _project_dir(project_name)
    pdf_project.save_structure(project_dir, _body().get('entries'), busy=translating(project_name))
    return jsonify(_structure_data(project_name, project_dir))


@conversion_bp.route(f'{BASE}/generate', methods=['POST'])
def generate(project_name: str):
    """The EPUB and the translation project from the pages as they are (no
    model call), with `translation` settings if given; with `start_translation` the translation starts too."""
    project_dir = _project_dir(project_name)
    data = _body()
    workers = data.get('workers')
    if workers is not None and not _is_int(workers):
        raise pdf_project.PdfProjectError('workers 必須是整數')
    result, created = pdf_project.generate(project_dir, busy=translating(project_name),
                                           translation=read_translation(data.get('translation')))
    translation = None
    if data.get('start_translation'):
        try:
            task = TaskManager().start_translation(project_name, current_app.config['PROJECTS_DIR'],
                                                   num_workers=workers or conversion_workers(project_dir))
        except ValueError as e:   # the EPUB is there; only the start was refused
            return jsonify({'error': str(e), 'stage': 'generated'}), 409
        translation = {'state': task.state, 'total': task.total, 'workers': task.num_workers}
    return jsonify({
        'status': 'ok',
        'stage': 'generated',
        'segments': len(created.segments),
        'unparsed_chapters': [chapter_id for chapter_id, _ in created.unparsed],
        'problems': [{'page': page, 'message': message} for page, message in result.problems],
        'translation': translation,
    })


@conversion_bp.route(f'{BASE}/epub')
def download_epub(project_name: str):
    project_dir = _project_dir(project_name)
    work = pdf_project.work_dir(project_dir)
    if not _epub_ready(work, pdf_project.stage(project_dir)):
        abort(404, '還沒有依目前頁面產生的 EPUB')
    return send_file(work.file(pdf_project.BOOK_EPUB), as_attachment=True, download_name=f'{project_name}.epub',
                     mimetype='application/epub+zip')


# --- web pages --------------------------------------------------------------------

@conversion_bp.route('/project/<project_name>/conversion')
def conversion_page(project_name: str):
    project_dir = _project_dir(project_name)
    return views.conversion_page('project/conversion.html', project_name, project_dir,
                                 data=conversion_data(project_name, project_dir),
                                 page_defaults=pdf_settings.DEFAULTS, providers=page_providers())


@conversion_bp.route('/project/<project_name>/conversion/page/<int:n>')
def page_review_page(project_name: str, n: int):
    project_dir = _project_dir(project_name)
    return views.conversion_page('project/conversion_page.html', project_name, project_dir, 'pages',
                                 data=_page_data(project_name, project_dir, n))


@conversion_bp.route('/project/<project_name>/conversion/structure')
def structure_page(project_name: str):
    project_dir = _project_dir(project_name)
    return views.conversion_page('project/conversion_structure.html', project_name, project_dir,
                                 data=_structure_data(project_name, project_dir),
                                 page_count=pdf_project.page_count(pdf_project.work_dir(project_dir)))
