"""Step 1, probe → probe.json (no model call): page count, outline,
metadata, and per page whether it has a visible text layer (`text`), an
invisible OCR layer over a scan (`ocr_layer`) or no text (`image`)."""

from __future__ import annotations

from src.core.project import sha256_file

PROBE_VERSION = 1


def open_pdf(path: str):
    import pymupdf
    return pymupdf.open(path)


def page_type(page) -> str:
    """`text`, `ocr_layer` or `image` (plan/05-pdf2epub.md section 3.1)."""
    if not page.get_text().strip():
        return 'image'
    spans = [s for s in page.get_texttrace() if s.get('chars')]
    if spans and all(s.get('type') == 3 or 'GlyphLess' in (s.get('font') or '') for s in spans):
        return 'ocr_layer'
    return 'text'


def probe(pdf_path: str) -> dict:
    doc = open_pdf(pdf_path)
    meta = doc.metadata or {}
    return {
        'version': PROBE_VERSION,
        'pdf_sha256': sha256_file(pdf_path),
        'pages': doc.page_count,
        'outline': bool(doc.get_toc(simple=True)),
        'metadata': {'title': (meta.get('title') or '').strip() or None,
                     'author': (meta.get('author') or '').strip() or None},
        'page_types': [page_type(p) for p in doc],
    }
