#!/usr/bin/env python3
"""PDF input spike: choose the test pages of a text-based book PDF by script.

Picks about a dozen pages that exercise the hard parts of PDF extraction and
cuts them into a sub-PDF for the extractor bake-off (`pdf_bakeoff.py`):

- the table of contents: the outline entry titled "Contents";
- two chapter starts: the first and the middle outline level-1 entry whose
  title begins with "Chapter";
- up to three code pages: per code language (Python, R, MATLAB, guessed from
  tokens in the monospace text) the page with the most monospace characters,
  lines that end in a hyphen (print wraps) counting extra;
- two figure pages: one with a raster image under a FIGURE caption, one with
  a FIGURE caption and vector drawings but no raster image;
- body text is the font family with the most characters; the running header
  sits above `--header-band` points (default 55) and folios below
  `--footer-band` (default 590), values measured on the first sample book;
- a page whose last body paragraph continues on the next page (last body line
  without terminal punctuation, next page's first body line lowercase), plus
  that next page; pages with code, captions or images are skipped;
- a footnote page: a superscript digit in body text and a small-font block at
  the bottom of the page that begins with that digit (reported as not found
  when no page has one);
- a table page: the page (no code) with the most text rows of three or more
  cells whose left edges line up with other rows.

`--scanned` is for a book whose pages are images with an invisible OCR text
layer (as the Internet Archive makes them): no outline or fonts to go by, so
it picks from the OCR words and the page images instead:

- the table of contents: the first page whose header line holds "contents";
- two chapter starts: the first two pages after the contents that follow a
  page without OCR words and have no OCR words in the header band;
- two figure pages: pages with a "Figure N" caption line with the largest
  share of dark pixels outside the OCR word boxes;
- a table page: the most aligned multi-cell OCR rows, contents pages and
  pages with a figure caption left out;
- a continuation pair as above, from the OCR lines below the header band.

Writes `<out-dir>/testset.json` (pages, 1-based in the source PDF, with the
reason, the header band and the page order of the sub-PDF) and
`<out-dir>/testset.pdf`. Prints page numbers and reasons only, never book
text. The book PDF and the outputs must stay out of the repository.

Needs PyMuPDF (`pip install pymupdf`), which is not a project dependency:
run it from a separate environment.

Usage:
    python3 -I scripts/verify/pdf_testset.py BOOK.pdf --out-dir DIR [--scanned]
"""

from __future__ import annotations

import argparse
import collections
import json
import os
import re
import sys

import pymupdf

HEADER_BAND = 55.0          # default: running header lines sit above this y (points)
FOOTER_BAND = 590.0         # default: bare page numbers of chapter starts sit below this
BODY_FAMILY = ''            # font family of body text, set by main() (most characters)
TERMINAL = tuple('.?!:;"”)')


def spans(page):
    for block in page.get_text('dict')['blocks']:
        for line in block.get('lines', []):
            for span in line['spans']:
                yield block, line, span


def is_mono(font: str) -> bool:
    return 'Courier' in font or 'Mono' in font


def mono_lines(page) -> list[str]:
    out = []
    for block in page.get_text('dict')['blocks']:
        for line in block.get('lines', []):
            text = ''.join(s['text'] for s in line['spans'] if is_mono(s['font']))
            if text.strip():
                out.append(text)
    return out


def code_language(lines: list[str]) -> str | None:
    text = '\n'.join(lines)
    score = {
        'python': len(re.findall(r'\bimport\b|\bdef\b|\bnp\.|\bpd\.|\bdf\.', text)),
        'r': len(re.findall(r'<-|\blibrary\(', text)),
        'matlab': len(re.findall(r'^\s*%|\bend;|\bzeros\(|\bones\(', text, re.M)),
    }
    best = max(score, key=score.get)
    return best if score[best] else None


def body_lines(page) -> list[tuple[float, str]]:
    """Body-font lines below the header band and above the footer band."""
    out = []
    for block in page.get_text('dict')['blocks']:
        for line in block.get('lines', []):
            y = line['bbox'][1]
            if y < HEADER_BAND or y > FOOTER_BAND:
                continue
            text = ''.join(s['text'] for s in line['spans'])
            if text.strip() and all(s['font'].startswith(BODY_FAMILY) for s in line['spans'] if s['text'].strip()):
                out.append((y, text.strip()))
    return out


def has_caption(page, word: str) -> bool:
    return bool(re.search(rf'^{word}\s*\d', page.get_text(), re.M))


def table_rows(page) -> int:
    """Rows of >=3 cells (gap > 12 pt) whose left edges recur in other rows."""
    rows = collections.defaultdict(list)
    for _block, line, span in spans(page):
        if span['text'].strip() and line['bbox'][1] > HEADER_BAND:
            rows[round(span['bbox'][1])].append((span['bbox'][0], span['bbox'][2]))
    multi = []
    for cells in rows.values():
        cells.sort()
        starts = [cells[0][0]]
        for (x0, _), (_, prev_x1) in zip(cells[1:], cells[:-1]):
            if x0 - prev_x1 > 12:
                starts.append(x0)
        if len(starts) >= 3:
            multi.append(tuple(round(x / 4) for x in starts))
    edges = collections.Counter(x for row in multi for x in row)
    return sum(1 for row in multi if sum(edges[x] >= 3 for x in row) >= 3)


def footnote(page) -> bool:
    sups = {s['text'].strip() for _b, _l, s in spans(page)
            if s['flags'] & 1 and s['text'].strip().isdigit() and s['font'].startswith(BODY_FAMILY)}
    if not sups:
        return False
    for block in page.get_text('dict')['blocks']:
        lines = block.get('lines', [])
        if not lines or block['bbox'][1] < 400:
            continue
        first = lines[0]['spans'][0]
        if first['size'] < 10 and first['text'].strip() in sups:
            return True
    return False


def choose(doc) -> list[dict]:
    chosen: dict[int, list[str]] = collections.defaultdict(list)

    def add(page_no: int, reason: str):
        chosen[page_no].append(reason)

    toc = doc.get_toc()
    for _lvl, title, page_no in toc:
        if title.strip().lower() == 'contents':
            add(page_no, 'front matter: table of contents (outline entry "Contents")')
            break
    chapters = [(t, p) for lvl, t, p in toc if lvl == 1 and t.startswith('Chapter')]
    if chapters:
        add(chapters[0][1], 'chapter start: first outline chapter')
        mid = chapters[len(chapters) // 2]
        add(mid[1], f'chapter start: middle outline chapter ({len(chapters) // 2 + 1} of {len(chapters)})')

    info = []
    for i, page in enumerate(doc):
        lines = mono_lines(page)
        mono_chars = sum(len(t) for t in lines)
        hyph = sum(1 for t in lines if t.rstrip().endswith('-'))
        info.append({
            'page': i + 1, 'mono': mono_chars, 'hyph': hyph, 'lang': code_language(lines) if mono_chars > 300 else None,
            'images': [b for b in page.get_image_info() if (b['bbox'][2] - b['bbox'][0]) > 100],
            'drawings': len(page.get_drawings()),
            'figure': has_caption(page, 'FIGURE'), 'table_caption': has_caption(page, 'TABLE'),
            'example': has_caption(page, 'Example'),
        })

    by_lang: dict[str, dict] = {}
    for item in info:
        if item['lang']:
            score = item['mono'] + 500 * item['hyph']
            if item['lang'] not in by_lang or score > by_lang[item['lang']]['score']:
                by_lang[item['lang']] = {**item, 'score': score}
    for lang, item in sorted(by_lang.items()):
        add(item['page'], f'code: {lang} page with most monospace text ({item["mono"]} chars, '
                          f'{item["hyph"]} monospace lines ending in a hyphen)')

    raster = [x for x in info if x['figure'] and x['images']]
    vector = [x for x in info if x['figure'] and not x['images'] and x['drawings'] >= 5]
    if raster:
        add(raster[0]['page'], 'figure: raster image under a FIGURE caption (first such page)')
    if vector:
        add(vector[0]['page'], f'figure: vector drawing under a FIGURE caption, no raster image '
                               f'({vector[0]["drawings"]} drawing items; first such page)')

    first_chapter = chapters[0][1] if chapters else 1
    for item in info[first_chapter:-1]:
        nxt = info[item['page']]
        if any(x['mono'] or x['images'] or x['figure'] or x['table_caption'] or x['example'] for x in (item, nxt)):
            continue
        last = body_lines(doc[item['page'] - 1])
        first = body_lines(doc[nxt['page'] - 1])
        if last and first and not last[-1][1].endswith(TERMINAL) and first[0][1][:1].islower():
            add(item['page'], 'continuation: last body paragraph runs on to the next page (first such pair)')
            add(nxt['page'], 'continuation: page that finishes the paragraph of the previous page')
            break

    foot = [i + 1 for i, page in enumerate(doc) if footnote(page)]
    if foot:
        add(foot[0], 'footnote: superscript marker with a small-font note at the page bottom')

    tables = sorted(((table_rows(doc[x['page'] - 1]), x['page']) for x in info if not x['mono']), reverse=True)
    if tables and tables[0][0]:
        rows, page_no = tables[0]
        add(page_no, f'table: most aligned multi-cell rows on a page without code ({rows} rows)')

    result = [{'page': p, 'reasons': r} for p, r in sorted(chosen.items())]
    if not foot:
        result.append({'page': None, 'reasons': ['footnote: no page with a detectable footnote']})
    return result


SCAN_HEADER = 0.065   # share of the page height above which the running header sits
SCAN_FOOTER = 0.9


def ocr_lines(page) -> list[tuple[float, float, list]]:
    """OCR words grouped into lines: (y0, x0, words)."""
    lines = collections.defaultdict(list)
    for w in page.get_text('words'):
        lines[(w[5], w[6])].append(w)
    out = [(min(w[1] for w in ws), min(w[0] for w in ws), sorted(ws, key=lambda w: w[0])) for ws in lines.values()]
    return sorted(out)


def ocr_body(page) -> list[str]:
    h = page.rect.height
    return [' '.join(w[4] for w in ws) for y, _x, ws in ocr_lines(page) if SCAN_HEADER * h < y < SCAN_FOOTER * h]


def ink_outside_words(page) -> float:
    pix = page.get_pixmap(dpi=60, colorspace=pymupdf.csGRAY)
    sx, sy = pix.width / page.rect.width, pix.height / page.rect.height
    mask = bytearray(pix.width * pix.height)
    for w in page.get_text('words'):
        for yy in range(max(0, int(w[1] * sy) - 1), min(pix.height, int(w[3] * sy) + 2)):
            for xx in range(max(0, int(w[0] * sx) - 1), min(pix.width, int(w[2] * sx) + 2)):
                mask[yy * pix.width + xx] = 1
    data = pix.samples
    dark = sum(1 for i, v in enumerate(data) if v < 200 and not mask[i])
    return dark / len(data)


def scan_table_rows(page) -> int:
    multi = []
    for _y, _x, ws in ocr_lines(page):
        starts = [ws[0][0]]
        for prev, cur in zip(ws, ws[1:]):
            if cur[0] - prev[2] > 12:
                starts.append(cur[0])
        if len(starts) >= 3:
            multi.append(tuple(round(x / 4) for x in starts))
    edges = collections.Counter(x for row in multi for x in row)
    return sum(1 for row in multi if sum(edges[x] >= 3 for x in row) >= 3)


def choose_scanned(doc) -> list[dict]:
    chosen: dict[int, list[str]] = collections.defaultdict(list)
    words = [page.get_text('words') for page in doc]
    texts = [page.get_text() for page in doc]
    toc_pages = []
    for i, page in enumerate(doc):
        head = [w[4].lower() for w in words[i] if w[1] < SCAN_HEADER * page.rect.height]
        if 'contents' in head:
            toc_pages.append(i + 1)
    if toc_pages:
        chosen[toc_pages[0]].append('front matter: table of contents (first page with "contents" in its header line)')
    starts = [i + 1 for i in range(1, len(doc))
              if not words[i - 1] and words[i] and min(w[1] for w in words[i]) > SCAN_HEADER * doc[i].rect.height
              and (not toc_pages or i + 1 > toc_pages[0])]
    for n, page_no in enumerate(starts[:2]):
        chosen[page_no].append(f'chapter start: {n + 1} of {len(starts)} pages after the contents that follow a blank page and have no header line')
    captions = [i + 1 for i, t in enumerate(texts) if re.search(r'^\s*(Figure|FIGURE)\s*\d', t, re.M)]
    ranked = sorted(((ink_outside_words(doc[p - 1]), p) for p in captions), reverse=True)
    for share, page_no in sorted(ranked[:2], key=lambda x: x[1]):
        chosen[page_no].append(f'figure: "Figure" caption, {share:.0%} of the page dark outside OCR words '
                               f'(top two of {len(captions)} caption pages)')
    first = starts[0] if starts else 1
    tables = sorted(((scan_table_rows(doc[i]), i + 1) for i in range(first - 1, len(doc))
                     if i + 1 not in toc_pages and i + 1 not in captions), reverse=True)
    if tables and tables[0][0]:
        chosen[tables[0][1]].append(f'table: most aligned multi-cell OCR rows outside contents and figure pages '
                                    f'({tables[0][0]} rows)')
    for i in range(first, len(doc) - 1):
        if i + 1 in captions or i + 2 in captions or i + 2 in starts:
            continue
        last, nxt = ocr_body(doc[i]), ocr_body(doc[i + 1])
        if len(last) > 20 and len(nxt) > 20 and not last[-1].endswith(TERMINAL) and nxt[0][:1].islower():
            chosen[i + 1].append('continuation: last body paragraph runs on to the next page (first such pair)')
            chosen[i + 2].append('continuation: page that finishes the paragraph of the previous page')
            break
    return [{'page': p, 'reasons': r} for p, r in sorted(chosen.items())]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('pdf')
    ap.add_argument('--out-dir', required=True)
    ap.add_argument('--scanned', action='store_true', help='image pages with an OCR text layer')
    ap.add_argument('--header-band', type=float, default=HEADER_BAND, help='points; text above is a running header')
    ap.add_argument('--footer-band', type=float, default=FOOTER_BAND, help='points; a page number below is a folio')
    args = ap.parse_args(argv)
    globals().update(HEADER_BAND=args.header_band, FOOTER_BAND=args.footer_band)
    doc = pymupdf.open(args.pdf)
    if not args.scanned:
        fonts = collections.Counter()
        for page in doc:
            for _b, _l, span in spans(page):
                fonts[span['font'].split('-')[0]] += len(span['text'])
        globals()['BODY_FAMILY'] = fonts.most_common(1)[0][0] if fonts else ''
    pages = choose_scanned(doc) if args.scanned else choose(doc)
    order = [x['page'] for x in pages if x['page']]
    os.makedirs(args.out_dir, exist_ok=True)
    sub = pymupdf.open()
    for page_no in order:
        sub.insert_pdf(doc, from_page=page_no - 1, to_page=page_no - 1)
    sub.save(os.path.join(args.out_dir, 'testset.pdf'))
    with open(os.path.join(args.out_dir, 'testset.json'), 'w') as fh:
        bands = ({'header_share': SCAN_HEADER, 'footer_share': SCAN_FOOTER} if args.scanned else
                 {'header_band': HEADER_BAND, 'footer_band': FOOTER_BAND})
        json.dump({'source_pages': doc.page_count, 'scanned': args.scanned, **bands,
                   'order': order, 'pages': pages}, fh, indent=1)
    for item in pages:
        print(item['page'], '; '.join(item['reasons']))
    print(f'{len(order)} pages -> testset.pdf')
    return 0


if __name__ == '__main__':
    sys.exit(main())
