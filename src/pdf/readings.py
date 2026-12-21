"""Machine readings of a page, given to the models as hints: the PDF text
layer as a positioned listing, Docling's blocks of the page as HTML; and the
word-difference list between those readings and a rebuild (prototype:
scripts/verify/pdf_repair_trial.py, pdf_rebuild_verify.py)."""

from __future__ import annotations

import collections
import html
import re
import unicodedata

from src.pdf.xhtml import text_of

WORD = re.compile(r"[a-z0-9]+(?:'[a-z]+)?")
# At most this many words of each side of the difference list go to the check
DIFF_LIST_MAX = 300


def text_layer(page) -> str:
    """The PDF text layer of a PyMuPDF page, one printed line per line:
    `x y size | font: text` (points from the top left)."""
    lines = []
    for block in page.get_text('dict')['blocks']:
        for line in block.get('lines', []):
            runs = []
            for s in line['spans']:
                if not s['text'].strip() and runs:
                    runs[-1][1] += s['text']
                    continue
                font = s['font'].split('+')[-1]
                if runs and runs[-1][0] == font:
                    runs[-1][1] += s['text']
                else:
                    runs.append([font, s['text'], s['size']])
            if not runs:
                continue
            x, y = line['bbox'][0], line['bbox'][1]
            parts = ' '.join(f'| {f}: {t}' for f, t, _s in runs)
            lines.append(f'{x:.0f} {y:.0f} {runs[0][2]:.1f} {parts}')
    return '\n'.join(lines)


def _resolve(doc: dict, ref: dict) -> dict:
    _, kind, idx = ref['$ref'].split('/')
    return doc[kind][int(idx)]


def _on_page(item: dict, page: int) -> bool:
    return any(p.get('page_no') == page for p in item.get('prov', []))


def _text_on_page(item: dict, page: int) -> str:
    # A paragraph Docling merged across a page break has one provenance per
    # page: keep this page's character span only
    text = item.get('text', '')
    provs = item.get('prov', [])
    if len(provs) > 1:
        text = ' '.join(text[p['charspan'][0]:p['charspan'][1]] for p in provs if p.get('page_no') == page)
    return text.strip()


def _table_html(data: dict) -> str:
    rows = []
    for r, row in enumerate(data.get('grid', [])):
        cells = []
        for c, cell in enumerate(row):
            if cell.get('start_row_offset_idx', r) != r or cell.get('start_col_offset_idx', c) != c:
                continue
            tag = 'th' if cell.get('column_header') else 'td'
            cells.append(f'<{tag}>{html.escape(cell.get("text", ""))}</{tag}>')
        rows.append('<tr>' + ' '.join(cells) + '</tr>')
    # Rows on their own lines, cells apart: the plain text keeps them apart too
    return '<table>\n' + '\n'.join(rows) + '\n</table>'


def docling_page_html(doc: dict | None, page: int) -> str:
    """Docling's body items with provenance on `page`, in body order, as
    HTML (headings all h2; a picture as an empty figure, its inner text left
    out)."""
    if not doc or 'body' not in doc:
        return ''
    out: list[str] = []
    seen: set = set()

    def walk(item):
        ref = item.get('self_ref')
        if ref in seen:
            return
        seen.add(ref)
        if item.get('content_layer', 'body') != 'body':
            return
        label = item.get('label')
        children = item.get('children', [])
        if ref.startswith('#/groups/'):
            tag = {'list': 'ul', 'ordered_list': 'ol'}.get(label)
            start = len(out)
            for child in children:
                walk(_resolve(doc, child))
            if tag and len(out) > start:
                out.insert(start, f'<{tag}>')
                out.append(f'</{tag}>')
            return
        if not _on_page(item, page):
            for child in children:
                walk(_resolve(doc, child))
            return
        text = html.escape(_text_on_page(item, page))
        if ref.startswith('#/tables/'):
            out.append(_table_html(item.get('data', {})))
        elif ref.startswith('#/pictures/'):
            caps = [_resolve(doc, c) for c in item.get('captions', [])]
            seen.update(c['self_ref'] for c in caps)
            out.append('<figure><img alt=""/>' + ''.join(
                f'<figcaption>{html.escape(_text_on_page(c, page))}</figcaption>' for c in caps) + '</figure>')
            return  # the text inside a chart is not a hint
        elif label in ('section_header', 'title'):
            out.append(f'<h2>{text}</h2>')
        elif label == 'code':
            out.append(f'<pre><code>{text}</code></pre>')
        elif label == 'list_item':
            out.append(f'<li>{text}</li>')
        elif label == 'caption':
            out.append(f'<figcaption>{text}</figcaption>')
        elif label == 'footnote':
            out.append(f'<aside>{text}</aside>')
        elif text:
            out.append(f'<p>{text}</p>')
        for child in children:
            walk(_resolve(doc, child))

    for child in doc['body'].get('children', []):
        walk(_resolve(doc, child))
    return '\n'.join(out)


def docling_page_text(doc: dict | None, page: int) -> str:
    """The plain text of Docling's items on `page`."""
    return text_of(docling_page_html(doc, page))


def _norm(text: str) -> str:
    text = unicodedata.normalize('NFKC', text)
    text = text.replace('’', "'").replace('‘', "'").replace('­', '')
    text = re.sub(r'(\w)[-‐‑]\s+([a-z])', r'\1\2', text)
    return text.lower()


def words(text: str) -> collections.Counter:
    """The words of `text`, case and punctuation ignored, line-end hyphens joined."""
    return collections.Counter(WORD.findall(_norm(text)))


def word_diff(readings: list[str], xhtml: str) -> tuple[list[str], list[str]]:
    """Words a reading has more often than the rebuild, and rebuild words no
    reading has (each sorted, with repeats)."""
    out = words(text_of(xhtml))
    union: collections.Counter = collections.Counter()
    missing: collections.Counter = collections.Counter()
    for text in readings:
        r = words(text)
        union |= r
        missing |= (r - out)
    extra = out - union
    return sorted(missing.elements()), sorted(extra.elements())
