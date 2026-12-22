"""Flask web server for translation review."""

from __future__ import annotations

import logging
import os
from flask import Flask, jsonify

import src.llm as llm
from src.core import proclog
from src.core.project import ProjectLockedError

from src.web.blueprints import (
    conversion_bp, export_bp, glossary_bp, home_bp, projects_bp, review_bp, search_bp, stats_bp,
    translation_bp,
)


def create_app(projects_dir: str | None = None) -> Flask:
    """Create and configure the Flask app.

    Args:
        projects_dir: Directory containing project folders.
                      Defaults to 'projects/' in the repository root.

    Returns:
        Configured Flask application.
    """
    app = Flask(
        __name__,
        template_folder=os.path.join(os.path.dirname(__file__), 'templates'),
        static_folder=os.path.join(os.path.dirname(__file__), 'static'),
    )

    # Default to 'projects/' directory
    if projects_dir is None:
        projects_dir = os.path.join(
            os.path.dirname(os.path.dirname(os.path.dirname(__file__))),
            'projects'
        )

    # absolute: Flask resolves a relative path of a file to send against its own directory
    projects_dir = os.path.abspath(projects_dir)
    app.config['PROJECTS_DIR'] = projects_dir

    # Configure logging for all src.* modules: the terminal, and the
    # persistent process log beside the projects directory (src/core/proclog.py)
    proclog.setup(projects_dir, 'web', 'web server')
    proclog.terminal(logging.INFO, '%(asctime)s [%(levelname)s] %(name)s: %(message)s',
                     '%H:%M:%S')

    # Register blueprints
    app.register_blueprint(conversion_bp)
    app.register_blueprint(export_bp)
    app.register_blueprint(glossary_bp)
    app.register_blueprint(home_bp)
    app.register_blueprint(projects_bp)
    app.register_blueprint(review_bp)
    app.register_blueprint(search_bp)
    app.register_blueprint(stats_bp)
    app.register_blueprint(translation_bp)

    @app.context_processor
    def provider_labels():
        # How the providers named in JSON (statistics, log) read on a page
        return {'provider_labels': {name: llm.provider_label(name) for name in llm.BACKENDS}}

    @app.errorhandler(ProjectLockedError)
    def project_locked(e):
        # A save while another process (e.g. a CLI run) holds the project
        return jsonify({'error': str(e)}), 409

    return app
