"""Small PDFs written with PyMuPDF, a stub of Docling's JSON for them, and
a FakeBackend responder that answers the conversion's calls by page."""

from __future__ import annotations

import json
import re
from unittest.mock import patch

import pymupdf

import src.llm as llm
from src.llm import LLMResponse, Usage

W, H = 432, 648
FIGURE_RECT = (72, 200, 272, 320)   # top-left coordinates, page 5

# What the fake rebuild model answers per page
REBUILT = {
    1: '<p>A Sample Book</p>',
    2: ('<h2>Chapter One</h2>\n<p>The first paragraph has a note<sup class="noteref">1</sup> here.</p>\n'
        '<p class="open">This paragraph runs on to the next page and ends with hyph-</p>\n'
        '<aside class="footnote"><sup>1</sup> A note at the foot.</aside>'),
    3: ('<p class="cont">enated words across the break.</p>\n'
        '<pre><code>def f(x):\n    return x + 1</code></pre>\n'
        '<table><tr><th>Name</th><th>Value</th></tr><tr><td>alpha</td><td>1</td></tr></table>'),
    4: '<p>Text read from a scanned page.</p>',
    5: ('<h2>Chapter Two</h2>\n<p>See the figure.</p>\n'
        '<figure><img src="fig-0005-1" alt="a red box"/><figcaption>Figure 1. A box.</figcaption></figure>'),
}
# The fix of page 2 (the fake check reports one issue there)
FIXED_2 = REBUILT[2].replace('has a note', 'has one note')
ISSUE_2 = {'kind': 'text', 'found': 'has a note', 'expected': 'has one note', 'where': 'first paragraph'}


def _png(color=(200, 30, 30), w=100, h=60) -> bytes:
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, w, h), False)
    pix.set_rect(pix.irect, color)
    return pix.tobytes('png')


def make_book(path: str, outline: bool = True) -> str:
    """Five pages: title; chapter one (paragraph running on, a footnote);
    code and a table; an image-only page (a scan); chapter two with a
    raster figure. With `outline`: bookmarks for the two chapters."""
    doc = pymupdf.open()
    p = doc.new_page(width=W, height=H)
    p.insert_text((72, 120), 'A Sample Book', fontsize=24)
    p = doc.new_page(width=W, height=H)
    p.insert_text((72, 80), 'Chapter One', fontsize=18)
    p.insert_textbox(pymupdf.Rect(72, 100, 360, 300),
                     'The first paragraph has a note1 here. This paragraph runs on to the next page and ends with hyph-',
                     fontsize=11)
    p.insert_text((72, 600), '1 A note at the foot.', fontsize=8)
    p = doc.new_page(width=W, height=H)
    p.insert_text((72, 80), 'enated words across the break.', fontsize=11)
    p.insert_text((72, 120), 'def f(x):', fontname='cour', fontsize=10)
    p.insert_text((72, 134), '    return x + 1', fontname='cour', fontsize=10)
    p.insert_text((72, 180), 'Name     Value', fontsize=10)
    p.insert_text((72, 194), 'alpha    1', fontsize=10)
    # An image-only page: a render of a text page
    scan = pymupdf.open()
    sp = scan.new_page(width=W, height=H)
    sp.insert_text((72, 80), 'Text read from a scanned page.', fontsize=11)
    p = doc.new_page(width=W, height=H)
    p.insert_image(p.rect, stream=sp.get_pixmap(dpi=72).tobytes('png'))
    p = doc.new_page(width=W, height=H)
    p.insert_text((72, 80), 'Chapter Two', fontsize=18)
    p.insert_text((72, 120), 'See the figure.', fontsize=11)
    p.insert_image(pymupdf.Rect(*FIGURE_RECT), stream=_png())
    p.insert_text((72, 340), 'Figure 1. A box.', fontsize=9)
    if outline:
        doc.set_toc([[1, 'Chapter One', 2], [1, 'Chapter Two', 5]])
    doc.set_metadata({'title': 'A Sample Book', 'author': 'A. Writer'})
    doc.save(path)
    return path


def stub_docling() -> dict:
    """Docling's JSON for make_book's PDF (the parts the stage reads)."""
    items = {1: [('title', 'A Sample Book')],
             2: [('section_header', 'Chapter One'), ('text', 'The first paragraph has a note1 here.'),
                 ('footnote', '1 A note at the foot.')],
             3: [('text', 'enated words across the break.'), ('code', 'def f(x): return x + 1')],
             4: [('text', 'Text read from a scanned page.')],
             5: [('section_header', 'Chapter Two'), ('text', 'See the figure.')]}
    texts, pictures, body = [], [], []
    for page, entries in items.items():
        for label, text in entries:
            ref = f'#/texts/{len(texts)}'
            texts.append({'self_ref': ref, 'label': label, 'text': text, 'children': [], 'content_layer': 'body',
                          'prov': [{'page_no': page, 'charspan': [0, len(text)],
                                    'bbox': {'l': 72, 't': 500, 'r': 300, 'b': 480, 'coord_origin': 'BOTTOMLEFT'}}]})
            body.append({'$ref': ref})
        if page == 5:
            x0, y0, x1, y1 = FIGURE_RECT
            ref = f'#/pictures/{len(pictures)}'
            pictures.append({'self_ref': ref, 'label': 'picture', 'children': [], 'captions': [],
                             'content_layer': 'body',
                             'prov': [{'page_no': 5, 'charspan': [0, 0],
                                       'bbox': {'l': x0, 't': H - y0, 'r': x1, 'b': H - y1,
                                                'coord_origin': 'BOTTOMLEFT'}}]})
            body.append({'$ref': ref})
    return {'schema_name': 'DoclingDocument', 'body': {'self_ref': '#/body', 'children': body},
            'texts': texts, 'pictures': pictures, 'tables': [], 'groups': [],
            'pages': {str(n): {'size': {'width': W, 'height': H}, 'page_no': n} for n in range(1, 6)}}


def page_of(request) -> int | None:
    m = re.search(r'THIS PAGE: PDF page (\d+)', request.messages[0].content)
    return int(m.group(1)) if m else None


def kind_of(request) -> str:
    first, last = request.messages[0].content, request.messages[-1].content
    if first.startswith('You check'):
        return 'check'
    if last.startswith('A check of your XHTML'):
        return 'fix'
    if last.startswith('Your reply has these problems'):
        return 'gate_retry'
    return 'rebuild'


def responder(rebuilt=None, issues=None, fixed=None):
    """A FakeBackend responder: rebuild → REBUILT[page], check → the issues
    of the page (ISSUE_2 on page 2 by default), fix → FIXED_2."""
    rebuilt = REBUILT if rebuilt is None else rebuilt
    issues = {2: [ISSUE_2]} if issues is None else issues
    fixed = {2: FIXED_2} if fixed is None else fixed

    def answer(request):
        page, kind = page_of(request), kind_of(request)
        if kind == 'check':
            text = json.dumps({'issues': issues.get(page, [])})
        elif kind == 'fix':
            text = fixed[page]
        else:
            text = rebuilt[page]
        return LLMResponse(text=text, stop_reason='complete', usage=Usage(1000, 100), model=request.model)
    return answer


def use_translator(fake):
    """Every backend a project can name answers with `fake` inside the block
    (a PDF project names copilot-sdk); models and rules stay the real ones."""
    return patch.dict(llm.BACKENDS, {
        name: type(cls.__name__, (cls,), {'complete': lambda self, request, cancel: fake.complete(request, cancel)})
        for name, cls in llm.BACKENDS.items()})
