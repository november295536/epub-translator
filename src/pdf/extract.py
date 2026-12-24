"""Step 2, extract → docling.json, figures.json, images/, pages/NNNN.png
(plan/05-pdf2epub.md section 3.2). No model call.

Docling (imported lazily: only this step needs it, and the test suite runs
without it) reads the whole PDF; OCR with `ocrmac` on macOS, else Docling's
default engine. Page images for the models come from PyMuPDF (gray PNG).
Figures are Docling's picture items: one embedded gray or RGB raster image
without a soft mask that covers the whole box is taken as is, anything else
is rendered from its box (clipped to the page; a box with nothing left is
skipped with a warning in its record)."""

from __future__ import annotations

import importlib.util
import logging
import os
import sys
import threading

from src.pdf.probe import MUPDF_LOCK, serialized
from src.pdf.workdir import WorkDir, write_bytes

logger = logging.getLogger(__name__)

# Raised when the figure rules change, so figures are extracted again
EXTRACT_VERSION = 2


# Docling reads one book at a time (memory, and its PDF library is not
# thread-safe)
DOCLING_LOCK = threading.Lock()


class ExtractError(Exception):
    """Docling is missing or failed."""


def missing_requirements() -> list[str]:
    """The packages of requirements-pdf.txt a conversion needs that are not
    installed."""
    return [name for name in ('pymupdf', 'docling') if importlib.util.find_spec(name) is None]


def run_docling(pdf_path: str) -> dict:
    """Docling's document for the PDF, as its JSON dict."""
    try:
        from docling.datamodel.base_models import InputFormat
        from docling.datamodel.pipeline_options import PdfPipelineOptions
        from docling.document_converter import DocumentConverter, PdfFormatOption
    except ImportError as e:
        raise ExtractError('Docling is not installed: pip install -r requirements-pdf.txt') from e
    options = PdfPipelineOptions()
    options.do_ocr = True
    if sys.platform == 'darwin':
        try:
            from docling.datamodel.pipeline_options import OcrMacOptions
            import ocrmac  # noqa: F401 - the engine Docling will load
            options.ocr_options = OcrMacOptions()
        except ImportError:
            logger.warning('ocrmac is not installed: Docling uses its default OCR engine')
    converter = DocumentConverter(format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=options)})
    result = converter.convert(pdf_path)
    return result.document.export_to_dict()


@serialized
def render_png(page, dpi: int, gray: bool = True, clip=None) -> bytes:
    import pymupdf
    pix = page.get_pixmap(dpi=dpi, colorspace=pymupdf.csGRAY if gray else pymupdf.csRGB, clip=clip, alpha=False)
    return pix.tobytes('png')


def render_pages(doc, work: WorkDir, dpi: int, progress=None) -> None:
    for i in range(1, doc.page_count + 1):
        with MUPDF_LOCK:
            png = render_png(doc[i - 1], dpi)
        write_bytes(work.page_png(i), png)
        if progress and i % 50 == 0:
            progress(f'頁面圖片：{i}/{doc.page_count}')


def figures_from_docling(docling: dict) -> list[dict]:
    """Docling's body pictures as figures: id `fig-PPPP-K` (K per page, in
    body order), page, bbox in points from the top left."""
    pages = docling.get('pages', {})
    figures, per_page = [], {}
    for pic in docling.get('pictures', []):
        if pic.get('content_layer', 'body') != 'body' or not pic.get('prov'):
            continue
        prov = pic['prov'][0]
        page = prov['page_no']
        box = prov['bbox']
        height = pages.get(str(page), {}).get('size', {}).get('height')
        if box.get('coord_origin', 'BOTTOMLEFT') == 'BOTTOMLEFT' and height:
            top, bottom = height - box['t'], height - box['b']
        else:
            top, bottom = box['t'], box['b']
        per_page[page] = per_page.get(page, 0) + 1
        fid = f'fig-{page:04d}-{per_page[page]}'
        figures.append({'id': fid, 'page': page,
                        'bbox': [round(box['l'], 1), round(min(top, bottom), 1),
                                 round(box['r'], 1), round(max(top, bottom), 1)],
                        'file': None, 'source': None})
    return figures


# A raster is the figure when it covers at least this share of the box (a
# bitmap plot with vector axes and labels around it is rendered whole)
RASTER_COVER = 0.97


def _cover(image, box) -> float:
    """The share of `box` that `image` covers."""
    x0, y0, x1, y1 = max(image[0], box[0]), max(image[1], box[1]), min(image[2], box[2]), min(image[3], box[3])
    area = (box[2] - box[0]) * (box[3] - box[1])
    return max(0.0, x1 - x0) * max(0.0, y1 - y0) / area if area > 0 else 0.0


def _overlap(a, b) -> float:
    """Intersection over union of two boxes."""
    x0, y0, x1, y1 = max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])
    inter = max(0.0, x1 - x0) * max(0.0, y1 - y0)
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union > 0 else 0.0


def _upright(transform) -> bool:
    """Whether an image is placed without rotation or flip."""
    a, b, c, d = transform[:4]
    return abs(b) < 1e-6 and abs(c) < 1e-6 and a > 0 and d > 0


def _painted_over(page, clip) -> bool:
    """Whether text or vector drawings fall inside `clip` (labels or arrows
    on a picture, lost if the raster alone were taken)."""
    for block in page.get_text('dict', clip=clip)['blocks']:
        if block.get('type') == 0 and any(span['text'].strip() for line in block['lines']
                                          for span in line['spans']):
            return True
    for drawing in page.get_drawings():
        r = drawing['rect']
        if r.x0 < clip.x1 and r.x1 > clip.x0 and r.y0 < clip.y1 and r.y1 > clip.y0:
            return True
    return False


@serialized
def save_figure(doc, figure: dict, work: WorkDir, figure_dpi: int) -> None:
    """Write the figure's image file; sets `file` and `source` (both None
    and `warning` set when the box has nothing on the page)."""
    import pymupdf
    page = doc[figure['page'] - 1]
    box = figure['bbox']
    clip = pymupdf.Rect(box) & page.rect
    if clip.is_empty or clip.width < 1 or clip.height < 1:
        logger.warning('figure %s: its box is not on the page: skipped', figure['id'])
        figure.update(file=None, source=None, warning='box not on the page: skipped')
        return
    raster = [info for info in page.get_image_info(xrefs=True)
              if info.get('xref') and _cover(info['bbox'], box) >= RASTER_COVER
              and _overlap(box, info['bbox']) >= 0.8]
    data, ext = None, 'png'
    # Taken as is only when upright on an unrotated page and nothing is
    # painted over it; else rendered
    if len(raster) == 1 and page.rotation == 0 and _upright(raster[0]['transform']) \
            and not _painted_over(page, clip):
        try:
            img = doc.extract_image(raster[0]['xref'])
            # CMYK (inverted when taken as is) or a soft mask (a black
            # background): rendered instead
            if img and img.get('colorspace') in (1, 3) and not img.get('smask'):
                if img.get('ext') in ('png', 'jpeg', 'jpg'):
                    data, ext = img['image'], ('jpg' if img['ext'] in ('jpeg', 'jpg') else 'png')
                else:
                    data = pymupdf.Pixmap(doc, raster[0]['xref']).tobytes('png')
        except Exception as e:  # noqa: BLE001 - a figure falls back to a render
            logger.warning('figure %s: embedded image unreadable (%s), rendered instead', figure['id'], e)
            data = None
    source = 'raster'
    if data is None:
        source = 'render'
        data = render_png(page, figure_dpi, gray=False, clip=clip)
        ext = 'png'
    name = f'images/{figure["id"]}.{ext}'
    write_bytes(work.file(name), data)
    figure.update(file=name, source=source)


def extract(work: WorkDir, doc, settings: dict, pdf_sha256: str, *, docling_needed: bool,
            progress=None, check_stop=lambda: None) -> None:
    """Run the step: Docling (when `docling_needed`: no current docling.json),
    page images, figures. `check_stop` raises when the run was cancelled
    (while it waited for another book's Docling run)."""
    if docling_needed:
        if progress:
            progress('Docling 讀取整份 PDF…')
        with DOCLING_LOCK:
            check_stop()
            work.write_json('docling.json', run_docling(work.source_pdf))
    if progress:
        progress('頁面圖片…')
    render_pages(doc, work, settings['dpi'], progress)
    docling = work.read_json('docling.json')
    figures = figures_from_docling(docling)
    for old in os.listdir(work.file('images')):
        os.remove(work.file('images', old))
    for figure in figures:
        save_figure(doc, figure, work, settings['figure_dpi'])
    work.write_json('figures.json', figures)
    work.write_json('extract.json', {'version': EXTRACT_VERSION, 'pdf_sha256': pdf_sha256,
                                     'dpi': settings['dpi'], 'figure_dpi': settings['figure_dpi']})
