"""Home blueprint for project listing."""

from __future__ import annotations

import os
from flask import Blueprint, render_template, jsonify, current_app

from src.core.project import ProjectManager
from src.core.translator import available_backends
from src.pdf import project as pdf_project
from src.web.conversion_tasks import project_kind
from src.web.tasks import TaskManager
from src.web.views import shelf


home_bp = Blueprint('home', __name__)


def get_all_projects() -> list[dict]:
    """Get all projects from the projects directory."""
    projects_dir = current_app.config['PROJECTS_DIR']
    projects = []

    if not os.path.isdir(projects_dir):
        return projects

    for name in sorted(os.listdir(projects_dir)):
        project_path = os.path.join(projects_dir, name)
        if not os.path.isdir(project_path):
            continue

        pm = ProjectManager(project_path)
        if not pm.exists():
            if pdf_project.is_pdf_project(project_path):   # its EPUB is not generated yet
                title, author = pdf_project.book_info(project_path)
                kind = project_kind(name, project_path)
                projects.append({'name': name, 'title': title, 'author': author, 'total': 0, 'translated': 0,
                                 'reviewed': 0, 'percent': 0, 'status': kind['stage'], **kind})
            continue

        # A running task's project in memory (the file lags by the save window)
        pm = TaskManager().get_project_manager(name) or pm
        if pm.data is None:
            pm.load()
        progress = pm.get_progress()

        projects.append({
            'name': name,
            'title': pm.data.title,
            'author': pm.data.author,
            'total': progress['total'],
            'translated': progress['translated'],
            'reviewed': progress['reviewed'],
            'percent': progress['percent'],
            'status': _get_status(progress),
            **project_kind(name, project_path),
        })

    return projects


def _get_status(progress: dict) -> str:
    """Determine project status from progress. Passthrough segments (code
    without comments: translated at creation, never reviewed) are left out:
    a project is in progress once something is really translated, and
    completed when every other segment is reviewed."""
    total = progress['total'] - progress['passthrough']
    translated = progress['translated'] - progress['passthrough']
    if progress['reviewed'] == total:
        return 'completed'
    if translated > 0 or progress['reviewed'] > 0:
        return 'in_progress'
    return 'pending'


@home_bp.route('/')
def index():
    """The shelf: every project with its next action."""
    books = shelf(current_app.config['PROJECTS_DIR'])
    return render_template('index.html', books=books,
                           waiting=sum(1 for b in books if b['tone'] == 'alert'))


@home_bp.route('/api/projects')
def api_projects():
    """Get all projects as JSON."""
    projects = get_all_projects()
    return jsonify(projects)


@home_bp.route('/new')
def new_project():
    """Show the page that makes a project of an uploaded book."""
    return render_template('new_project.html', translation_backends=available_backends(),
                           translation_default=pdf_project.default_translation())
