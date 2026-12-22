"""Flask blueprints for the EPUB translator web interface."""

from .conversion import conversion_bp
from .export import export_bp
from .glossary import glossary_bp
from .home import home_bp
from .projects import projects_bp
from .review import review_bp
from .search import search_bp
from .stats import stats_bp
from .translation import translation_bp

__all__ = ['conversion_bp', 'export_bp', 'glossary_bp', 'home_bp', 'projects_bp', 'review_bp', 'search_bp',
           'stats_bp', 'translation_bp']
