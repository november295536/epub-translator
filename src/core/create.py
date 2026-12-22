"""Creating a translation project from an EPUB: the one function behind
CLI `init`, the web `POST /api/projects` and PDF generate (`src/pdf/project.py`)."""

from __future__ import annotations

import logging
import os
import shutil
import uuid
from dataclasses import dataclass

from src.core.events import set_aside
from src.core.project import SOURCE_FILE, ProjectManager, sha256_file
from src.core.segmenter import Segment, Segmenter
from src.epub.extractor import EPUBExtractor

logger = logging.getLogger(__name__)


@dataclass
class Created:
    pm: ProjectManager
    metadata: dict                       # title, author, language
    chapters: int                        # chapters extracted
    unparsed: list[tuple[str, str]]      # (chapter id, reason): not segmented
    segments: list[Segment]


def create_project(project_dir: str, epub_file: str, translation: dict | None = None) -> Created:
    """Write `project.json` and the project's own copy `source.epub` from
    `epub_file`, replacing a project already there (its `glossary.json` is
    kept, its failure logs removed, its event record set aside so the new
    book's statistics start empty). `translation`: {backend, model, effort},
    all optional; what is left out is the default provider's (Copilot).

    The copy is written as a temp file, parsed and segmented, and takes the
    place of `source.epub` only once `project.json` is saved: a failure
    leaves an existing project as it was and no copy behind. The caller
    keeps others out (web: project mutex + lock; PDF generate: the lock;
    `init`: refuses an existing project). Raises EPUBError, SettingError."""
    os.makedirs(project_dir, exist_ok=True)
    final = os.path.join(project_dir, SOURCE_FILE)
    tmp = f'{final}.{uuid.uuid4().hex}.tmp'
    try:
        shutil.copy2(epub_file, tmp)
        extractor = EPUBExtractor(tmp)
        extractor.load()
        metadata = extractor.get_metadata()
        chapters = extractor.extract_chapters()
        segmenter = Segmenter()
        segments = []
        for chapter in chapters:
            segments.extend(segmenter.segment_chapter(chapter.id, chapter.body))
        pm = ProjectManager(project_dir)
        pm.create(
            epub_path=final,
            title=metadata['title'],
            author=metadata['author'],
            segments=segments,
            source_sha256=sha256_file(tmp),
            segmentation=segmenter.rules,
            translation=translation or {},
        )
        os.replace(tmp, final)
    except BaseException:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise
    # The old book's failure diagnostics
    shutil.rmtree(os.path.join(project_dir, 'log', 'failed'), ignore_errors=True)
    # The old book's event record: kept under its own name
    try:
        set_aside(project_dir)
    except OSError as e:  # the new project stands; its stats mix the old runs
        logger.warning("無法移開舊的事件紀錄: %s", e)
    return Created(pm=pm, metadata=metadata, chapters=len(chapters), unparsed=list(extractor.failed),
                   segments=segments)
