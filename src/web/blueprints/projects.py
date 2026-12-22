"""Projects blueprint for project management APIs and detail pages."""

from __future__ import annotations

import logging
import os
import re
import shutil
import uuid
from flask import Blueprint, render_template, redirect, request, jsonify, current_app

from src.core import create as project_create
from src.core.events import retired
from src.core.project import ProjectLock, ProjectLockedError, ProjectManager, project_mutex
from src.epub.extractor import EPUBError, EPUBExtractor
from src.pdf import project as pdf_project
from src.pdf.extract import missing_requirements
from src.pdf.probe import MUPDF_LOCK, open_pdf
from src.web.blueprints.conversion import read_after, read_settings, read_translation
from src.web.conversion_tasks import conversions, project_kind
from src.web.tasks import TaskManager


def sanitize_project_name(name: str) -> str:
    """Sanitize a string into a safe project directory name.

    - Replace spaces and underscores with hyphens
    - Remove any character that isn't alphanumeric, hyphen, or dot
    - Collapse consecutive hyphens
    - Strip leading/trailing hyphens and dots
    """
    name = name.replace(' ', '-').replace('_', '-')
    name = re.sub(r'[^a-zA-Z0-9\-.]', '', name)
    name = re.sub(r'-{2,}', '-', name)
    name = name.strip('-.')
    return name or 'untitled'


logger = logging.getLogger(__name__)

projects_bp = Blueprint('projects', __name__)


def get_pm(project_name: str) -> ProjectManager:
    """Get ProjectManager: reuse running task's PM if available, else load from disk."""
    tm = TaskManager()
    projects_dir = current_app.config['PROJECTS_DIR']
    return tm.get_or_load_pm(project_name, projects_dir)


def get_uploads_dir() -> str:
    """Get the uploads directory path."""
    uploads_dir = os.path.join(
        os.path.dirname(current_app.config['PROJECTS_DIR']),
        'uploads'
    )
    os.makedirs(uploads_dir, exist_ok=True)
    return uploads_dir


def _file_kind(path: str) -> str | None:
    """`epub` or `pdf` by the file name; None for anything else."""
    ext = os.path.splitext(path)[1].lower()
    return {'.epub': 'epub', '.pdf': 'pdf'}.get(ext)


def _pdf_unavailable() -> str | None:
    """Why no PDF can be taken: packages of requirements-pdf.txt missing."""
    missing = missing_requirements()
    if not missing:
        return None
    return f'轉換 PDF 需要另外安裝套件（缺 {"、".join(missing)}）：pip install -r requirements-pdf.txt'


def _project_name_of(path: str) -> str:
    """The project name from an uploaded file's original name."""
    original_name = os.path.splitext(os.path.basename(path))[0]
    # Remove UUID prefix if present
    if '_' in original_name:
        original_name = '_'.join(original_name.split('_')[1:])
    return sanitize_project_name(original_name)


def _project_exists(project_dir: str) -> bool:
    return ProjectManager(project_dir).exists() or pdf_project.is_pdf_project(project_dir)


@projects_bp.route('/api/upload', methods=['POST'])
def upload_file():
    """Upload an EPUB or a PDF file."""
    if 'file' not in request.files:
        return jsonify({'error': '未提供檔案'}), 400

    file = request.files['file']
    if file.filename == '':
        return jsonify({'error': '未選擇檔案'}), 400

    kind = _file_kind(file.filename)
    if kind is None:
        return jsonify({'error': '請上傳 EPUB 或 PDF 檔案'}), 400
    if kind == 'pdf' and _pdf_unavailable():
        return jsonify({'error': _pdf_unavailable()}), 400

    # Save file with unique name
    uploads_dir = get_uploads_dir()
    unique_name = f"{uuid.uuid4()}_{file.filename}"
    file_path = os.path.join(uploads_dir, unique_name)
    file.save(file_path)

    return jsonify({
        'status': 'ok',
        'kind': kind,
        'path': file_path,
        'filename': file.filename
    })


@projects_bp.route('/api/epub/metadata', methods=['POST'])
def get_epub_metadata():
    """Get metadata from an uploaded EPUB or PDF file."""
    data = request.get_json()
    if not data or 'path' not in data:
        return jsonify({'error': '未提供檔案路徑'}), 400

    epub_path = data['path']
    if not os.path.exists(epub_path):
        return jsonify({'error': '檔案不存在'}), 404
    if _file_kind(epub_path) == 'pdf':
        return _pdf_metadata(epub_path)

    try:
        extractor = EPUBExtractor(epub_path)
        extractor.load()
        metadata = extractor.get_metadata()
        chapters = extractor.extract_chapters()

        # Calculate word count
        total_words = sum(len(ch.text_content.split()) for ch in chapters)

        # Check if project already exists
        projects_dir = current_app.config['PROJECTS_DIR']
        project_name = _project_name_of(epub_path)
        project_dir = os.path.join(projects_dir, project_name)

        return jsonify({
            'kind': 'epub',
            'title': metadata.get('title', '未知書名'),
            'author': metadata.get('author', '未知作者'),
            'language': metadata.get('language', 'en'),
            'chapters': len(chapters),
            'word_count': total_words,
            'project_name': project_name,
            'project_exists': _project_exists(project_dir)
        })
    except Exception as e:
        return jsonify({'error': f'無法解析 EPUB：{str(e)}'}), 400


def _pdf_metadata(path: str):
    if _pdf_unavailable():
        return jsonify({'error': _pdf_unavailable()}), 400
    try:
        with MUPDF_LOCK:
            doc = open_pdf(path)
            if doc.needs_pass:
                return jsonify({'error': 'PDF 有密碼保護，無法讀取'}), 400
            meta = doc.metadata or {}
            book = {'pages': doc.page_count,
                    'has_text': any(page.get_text().strip() for page in doc),
                    'has_outline': bool(doc.get_toc(simple=True))}
            doc.close()
    except Exception as e:
        return jsonify({'error': f'無法讀取 PDF：{e}'}), 400
    project_name = _project_name_of(path)
    return jsonify({
        'kind': 'pdf',
        'title': (meta.get('title') or '').strip() or None,
        'author': (meta.get('author') or '').strip() or None,
        **book,
        'project_name': project_name,
        'project_exists': _project_exists(os.path.join(current_app.config['PROJECTS_DIR'], project_name)),
    })


@projects_bp.route('/api/projects', methods=['POST'])
def create_project():
    """Create a new translation project from an uploaded EPUB, or a PDF
    project (`after`, `settings`, `translation`) whose conversion then starts."""
    data = request.get_json()
    if not data or 'epub_path' not in data:
        return jsonify({'error': '未提供 EPUB 路徑'}), 400

    epub_path = data['epub_path']
    if not os.path.exists(epub_path):
        return jsonify({'error': 'EPUB 檔案不存在'}), 404
    if _file_kind(epub_path) == 'pdf':
        return _create_pdf_project(epub_path, data)

    try:
        projects_dir = current_app.config['PROJECTS_DIR']
        # Derive project name from original filename
        project_name = sanitize_project_name(data.get('project_name') or _project_name_of(epub_path))
        project_dir = os.path.join(projects_dir, project_name)

        # A project of the same name is replaced: as for a delete, no task,
        # other process or request may use it meanwhile, and nothing of it
        # is overwritten before that is known
        with project_mutex(project_dir):
            if TaskManager().task_active(project_name):
                return jsonify({'error': '專案正在翻譯中，請先停止翻譯再重新建立'}), 409
            if pdf_project.is_pdf_project(project_dir):   # an EPUB never replaces a PDF conversion
                return jsonify({'error': f'同名的 PDF 專案已存在：{project_name}；請改用其他專案名稱'}), 409
            # Under the mutex: a delete cannot remove it before the lock
            new_dir = not os.path.isdir(project_dir)
            os.makedirs(project_dir, exist_ok=True)
            try:
                lock = ProjectLock(project_dir)
                lock.acquire()
            except ProjectLockedError as e:
                return jsonify({'error': str(e)}), 409
            try:
                # The new book takes the old one's place only once its
                # project is saved: a failure leaves the old pair intact
                created = project_create.create_project(project_dir, epub_path)
            except EPUBError:
                if new_dir:  # a book that cannot be read leaves no directory
                    shutil.rmtree(project_dir, ignore_errors=True)
                raise
            finally:
                lock.release()

        # Clean up uploaded file
        if epub_path.startswith(get_uploads_dir()):
            os.remove(epub_path)

        logger.info("專案已建立: %s (%d 段)", project_name, len(created.segments))
        return jsonify({
            'status': 'ok',
            'kind': 'epub',
            'name': project_name,
            'title': created.pm.data.title,
            'segments': len(created.segments),
            # Chapters that could not be parsed and were not segmented
            'unparsed_chapters': [chapter_id for chapter_id, _ in created.unparsed],
        })
    except EPUBError as e:
        return jsonify({'error': f'無法解析 EPUB：{e}'}), 400
    except Exception as e:
        logger.exception("建立專案失敗")
        return jsonify({'error': f'建立專案失敗：{str(e)}'}), 500


def _create_pdf_project(pdf_path: str, data: dict):
    if _pdf_unavailable():
        return jsonify({'error': _pdf_unavailable()}), 400
    projects_dir = current_app.config['PROJECTS_DIR']
    project_name = sanitize_project_name(data.get('project_name') or _project_name_of(pdf_path))
    project_dir = os.path.join(projects_dir, project_name)
    try:
        after = read_after(data.get('after')) or 'review'
        with project_mutex(project_dir):
            if _project_exists(project_dir):   # never replaced
                return jsonify({'error': f'同名的專案已存在：{project_name}；請改用其他專案名稱'}), 409
            pdf_project.create(pdf_path, project_dir, read_settings(data.get('settings')), after,
                               read_translation(data.get('translation')))
            task = conversions.start(project_name, projects_dir)
    except ProjectLockedError:
        raise   # 409 (server.py)
    except (ValueError, RuntimeError, pdf_project.PdfProjectError) as e:   # settings, or not a readable PDF
        return jsonify({'error': f'無法建立 PDF 專案：{e}'}), 400
    if pdf_path.startswith(get_uploads_dir()):
        os.remove(pdf_path)
    logger.info("PDF 專案已建立: %s", project_name)
    return jsonify({'status': 'ok', 'kind': 'pdf', 'name': project_name,
                    'title': pdf_project.book_info(project_dir)[0], 'task': task.view()})


# --- Project detail pages ---

@projects_bp.route('/project/<project_name>')
def project_detail(project_name: str):
    """Redirect to overview tab."""
    return redirect(f'/project/{project_name}/overview')


@projects_bp.route('/project/<project_name>/overview')
def project_overview(project_name: str):
    """Show project overview tab."""
    pm = get_pm(project_name)
    progress = pm.get_progress()
    chapters = pm.get_chapters()

    # Calculate word count statistics
    total_words = sum(s.word_count for s in pm.data.segments)
    # passthrough code is done but not translated: not counted
    translated_words = sum(s.word_count for s in pm.data.segments
                           if s.status in ('translated', 'reviewed') and not s.passthrough)

    return render_template('project/overview.html',
                           project_name=project_name,
                           title=pm.data.title,
                           author=pm.data.author,
                           progress=progress,
                           chapters=chapters,
                           total_words=total_words,
                           translated_words=translated_words,
                           active_tab='overview')


@projects_bp.route('/project/<project_name>/glossary')
def project_glossary(project_name: str):
    """Show glossary management tab."""
    pm = get_pm(project_name)
    progress = pm.get_progress()
    return render_template('project/glossary.html',
                           project_name=project_name,
                           title=pm.data.title,
                           author=pm.data.author,
                           progress=progress,
                           active_tab='glossary')


@projects_bp.route('/project/<project_name>/translation')
def project_translation(project_name: str):
    """Show translation control tab."""
    pm = get_pm(project_name)
    progress = pm.get_progress()
    return render_template('project/translation.html',
                           project_name=project_name,
                           title=pm.data.title,
                           author=pm.data.author,
                           progress=progress,
                           active_tab='translation')


@projects_bp.route('/project/<project_name>/export')
def project_export(project_name: str):
    """Show export tab."""
    pm = get_pm(project_name)
    progress = pm.get_progress()
    return render_template('project/export.html',
                           project_name=project_name,
                           title=pm.data.title,
                           author=pm.data.author,
                           progress=progress,
                           active_tab='export')


# --- Project detail APIs ---

@projects_bp.route('/api/projects/<project_name>')
def api_project_detail(project_name: str):
    """Get project details as JSON (a PDF project whose EPUB is not
    generated yet: no model, no progress)."""
    project_dir = os.path.join(current_app.config['PROJECTS_DIR'], project_name)
    if pdf_project.is_pdf_project(project_dir) and not ProjectManager(project_dir).exists():
        title, author = pdf_project.book_info(project_dir)
        return jsonify({'name': project_name, 'title': title, 'author': author, 'model': None,
                        'progress': None, **project_kind(project_name, project_dir)})
    try:
        pm = get_pm(project_name)
        progress = pm.get_progress()
        return jsonify({
            'name': project_name,
            'title': pm.data.title,
            'author': pm.data.author,
            'model': pm.data.model,
            'progress': progress,
            **project_kind(project_name, project_dir),
        })
    except Exception as e:
        return jsonify({'error': str(e)}), 404


@projects_bp.route('/api/projects/<project_name>', methods=['DELETE'])
def delete_project(project_name: str):
    """Delete a project and all its files."""
    projects_dir = current_app.config['PROJECTS_DIR']
    project_dir = os.path.join(projects_dir, project_name)

    if not os.path.isdir(project_dir):
        return jsonify({'error': '專案不存在'}), 404

    # Holding the mutex (under which a start registers its task) and the
    # lock: no task, other process or request writes to the project while
    # it is removed
    with project_mutex(project_dir):
        if TaskManager().task_active(project_name):
            return jsonify({'error': '專案正在翻譯中，請先停止翻譯再刪除'}), 409
        # (the second: a page edit or generate answering another request)
        if conversions.active(project_dir) or pdf_project.changing(project_dir):
            return jsonify({'error': 'PDF 轉換進行中，請先暫停轉換再刪除'}), 409
        # Not a project (no project.json): no lock file is created in it
        if not _project_exists(project_dir):
            return jsonify({'error': '專案不存在'}), 404
        try:
            lock = ProjectLock(project_dir)
            lock.acquire()
        except ProjectLockedError as e:
            return jsonify({'error': str(e)}), 409
        try:
            # a retranslation or extraction still going stops writing; one
            # in the middle of an append finishes it first
            with retired(project_dir):
                shutil.rmtree(project_dir)
            conversions.forget(project_dir)
        finally:
            lock.release()
    logger.info("專案已刪除: %s", project_name)
    return jsonify({'status': 'ok'})


@projects_bp.route('/api/projects/<project_name>/chapters')
def api_project_chapters(project_name: str):
    """Get chapter list for a project."""
    try:
        pm = get_pm(project_name)
        chapters = pm.get_chapters()
        return jsonify(chapters)
    except Exception as e:
        return jsonify({'error': str(e)}), 404
