#!/usr/bin/env python3
"""PDF input spike: does a model pass repair what Docling gets wrong, and
how much does the page image add?

Makes REAL model calls through the Copilot SDK (they count against the Copilot
quota); run it only on purpose. Needs the image-capable SDK backend (the
`images` field of `LLMRequest`, PR #20: put a checkout that has it first on
PYTHONPATH), PyMuPDF and poppler (`pdftoppm`, `pdftotext`). It imports
`pdf_bakeoff` from this folder for the reference text and the bake-off
metrics. It never imports `run_process`: the only model path is
`CopilotSDK().complete` (its session options, abort and delete).

Per page (`--page DOC:SUB`, SUB = page of the test PDF of `pdf_testset.py`)
the model gets:
  (a) Docling's items on that page (from Docling's JSON, page provenance)
      as HTML;
  (b) the PDF text layer of that page from PyMuPDF, one printed line per
      line: `x y size font | text` (points, top-left origin; a line with
      several fonts has one `| font: text` part per font run);
  (c) variant `img` only: the page rendered by `pdftoppm -r 150 -gray` as
      PNG.
and is asked (PROMPT below) for the page's body as XHTML in a fixed tag set,
running header and page number removed, code exact but print-wrapped lines
joined back, no added or reworded text.

Check of each reply (`check`): well-formed XML, allowed tags only (and
attributes only `alt` on img, `href` on a), word recall and precision
against the page reference (`pdf_bakeoff.reference` on that page alone; the
scanner's OCR layer for a scanned book, itself imperfect), code tokens in
order (pages with monospace text). Thresholds (THRESHOLDS): text-based
recall >= 0.95, precision >= 0.97, code tokens in order >= 0.97; scanned
recall >= 0.85 (chart labels are in the OCR layer but should stay in the
figure), precision >= 0.95. A reply that fails gets one retry with the
problems listed (as `translate_segment`'s retry: the first prompt, the
reply, then the feedback, with the image again for `img`).

Scores (the bake-off's `pdf_bakeoff.score` plus):
  - code: `<pre>` blocks and how many have more than one line; logical lines
    (`logical_lines`: printed monospace lines with their print-wrapped
    continuations joined: a line indented deeper than the first line of the
    statement whose first token would not have fitted at the end of the line
    before (the right edge of the page's code) is a continuation; a hyphen
    after a letter at the break is dropped) found
    as one output line (whitespace ignored), the wrapped ones among them
    (continuations joined back), those whose wrap is inside a comment, and
    the indentation of matched lines;
  - table: rows x cols of the reference table (PyMuPDF `find_tables` on the
    page) and of the output's table, and the share of reference cells whose
    text (whitespace and minus signs normalised) is in the same row and
    column of the output;
  - scanned pages: output words not in the OCR layer (`extra`) and OCR-layer
    words not in the output (`missing`), counts only. Whether an extra word
    is a correction or a new error needs the page image: `--out DIR` writes
    the per-page word lists there for that manual check.
The same scores are computed for Docling's own HTML of the page (baseline).

Before and after the calls: folders in `~/.copilot/session-state/` and rows
of `sessions` and `turns` in `~/.copilot/session-store.db` (read only,
counts only). Another Copilot program running at the same time can add some.

Prints numbers only, never book text. `--out DIR` (scratch only, never
commit: it holds book text) keeps each reply and the word lists;
`--replay DIR` scores the replies kept there instead of calling the model;
`--pages-only` prints the page references and the Docling baseline only.

Usage:
    PYTHONPATH=<checkout with images> python3 scripts/verify/pdf_repair_trial.py \\
        --doc A=SUB.pdf,testset.json,docling.json --doc B=... \\
        --page A:7 --page B:3 ... [--models claude-sonnet-5.5 gpt-6.2-sol] \\
        [--variants text img] [--effort low] [--workers 4] [--out DIR | --replay DIR] [--json FILE]
"""

from __future__ import annotations

import argparse
import collections
import concurrent.futures
import html
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import xml.etree.ElementTree as ET

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pdf_bakeoff as pb  # noqa: E402
import pymupdf  # noqa: E402

PROMPT = """You rebuild one printed book page as XHTML body content.
Inputs:
(1) DOCLING: the blocks an extractor found on the page, as HTML. Paragraphs, headings and tables are usually right; code blocks lost their line breaks; table cells may be merged or lost; OCR words may be wrong.
(2) TEXT LAYER: the PDF's text, one printed line per line: `x y size font | text` (points from the top left). Monospace fonts (Courier, Mono) are code. On a scanned book this is the scanner's OCR.
{image_line}
Reply with the XHTML fragment only: no code fences, no comments, no <html>/<body>.
Tags allowed: p h1 h2 h3 h4 pre code table tr th td ul ol li figure img figcaption em strong sup sub a. No attributes except alt="" on img and href on a.
Rules:
- Leave out the running header, the page number and any page footer.
- Keep the printed words exactly: do not add, drop, reword, translate or complete text. A paragraph cut off at the page end stays cut off. Where the inputs disagree on a word, take {disagree}.
- Join a word hyphenated at a line end in prose.
- Code: one <pre><code> per code block, one printed line per line, characters and indentation exactly as printed. The print layout wrapped long lines: a continuation (indented under the line it continues) is joined back onto that line (no hyphen added at the break; a hyphen the layout inserted is dropped). Program output printed in the code stays on its own lines.
- A chart or drawing: <figure><img alt=""/><figcaption>its caption</figcaption></figure>; do not write out text inside the chart.
- A table: one <tr> per printed row, one cell per column, header cells as <th>.
"""
IMAGE_LINE = '(3) IMAGE: the page itself, rendered at 150 dpi.'
DISAGREE = {'text': 'the one that fits the context', 'img': 'the one the page image shows'}
ALLOWED = {'p', 'h1', 'h2', 'h3', 'h4', 'pre', 'code', 'table', 'tr', 'th', 'td', 'ul', 'ol', 'li',
           'figure', 'img', 'figcaption', 'em', 'strong', 'sup', 'sub', 'a'}
THRESHOLDS = {'text': {'recall': 0.95, 'precision': 0.97, 'tokens_in_order': 0.97},
              'scanned': {'recall': 0.85, 'precision': 0.95, 'tokens_in_order': 0.97}}
SESSION_STATE = os.path.expanduser('~/.copilot/session-state')
SESSION_STORE = os.path.expanduser('~/.copilot/session-store.db')
MONO = ('Courier', 'Mono')


# ---------------------------------------------------------------- inputs

def docling_page_html(doc: dict, page: int) -> str:
    """Docling's body items whose provenance is on `page`, in body order, as HTML."""
    def resolve(ref):
        _, kind, idx = ref['$ref'].split('/')
        return doc[kind][int(idx)]

    out, seen = [], set()

    def on_page(item):
        return any(p['page_no'] == page for p in item.get('prov', []))

    def text_of(item):
        # A paragraph Docling merged across a page break has one provenance
        # per page; keep this page's character span only
        text = item.get('text', '')
        provs = item.get('prov', [])
        if len(provs) > 1:
            text = ' '.join(text[p['charspan'][0]:p['charspan'][1]] for p in provs if p['page_no'] == page)
        return html.escape(text.strip())

    def walk(item):
        ref = item.get('self_ref')
        if ref in seen:
            return
        seen.add(ref)
        if item.get('content_layer', 'body') != 'body':
            return
        label = item.get('label')
        if ref.startswith('#/groups/'):
            tag = {'list': 'ul', 'ordered_list': 'ol'}.get(label)
            inner_start = len(out)
            for child in item.get('children', []):
                walk(resolve(child))
            if tag and len(out) > inner_start:
                out.insert(inner_start, f'<{tag}>')
                out.append(f'</{tag}>')
            return
        if not on_page(item):
            for child in item.get('children', []):
                walk(resolve(child))
            return
        if ref.startswith('#/tables/'):
            out.append(table_html(item['data']))
        elif ref.startswith('#/pictures/'):
            caps = [resolve(c) for c in item.get('captions', [])]
            for c in caps:
                seen.add(c['self_ref'])
            out.append('<figure><img alt=""/>' + ''.join(f'<figcaption>{text_of(c)}</figcaption>' for c in caps)
                       + '</figure>')
        elif label == 'section_header' or label == 'title':
            out.append(f'<h2>{text_of(item)}</h2>')
        elif label == 'code':
            out.append(f'<pre><code>{text_of(item)}</code></pre>')
        elif label == 'list_item':
            out.append(f'<li>{text_of(item)}</li>')
        elif label == 'caption':
            out.append(f'<figcaption>{text_of(item)}</figcaption>')
        elif item.get('text', '').strip():
            out.append(f'<p>{text_of(item)}</p>')
        for child in item.get('children', []):
            walk(resolve(child))

    for child in doc['body']['children']:
        walk(resolve(child))
    return '\n'.join(out)


def table_html(data: dict) -> str:
    rows = []
    for r, row in enumerate(data['grid']):
        cells = []
        for c, cell in enumerate(row):
            if cell['start_row_offset_idx'] != r or cell['start_col_offset_idx'] != c:
                continue
            tag = 'th' if cell.get('column_header') else 'td'
            cells.append(f'<{tag}>{html.escape(cell["text"])}</{tag}>')
        rows.append('<tr>' + ''.join(cells) + '</tr>')
    return '<table>' + ''.join(rows) + '</table>'


def text_layer(page) -> str:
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


def page_png(pdf: str, page: int, tmp: str) -> bytes:
    base = os.path.join(tmp, f'p{page}')
    subprocess.run(['pdftoppm', '-r', '150', '-gray', '-f', str(page), '-l', str(page), '-png', '-singlefile',
                    pdf, base], check=True)
    with open(base + '.png', 'rb') as fh:
        return fh.read()


# ---------------------------------------------------------------- reference

def page_reference(pdf: str, page: int, testset: dict, tmp: str) -> dict:
    one = os.path.join(tmp, f'one{page}.pdf')
    src = pymupdf.open(pdf)
    dst = pymupdf.open()
    dst.insert_pdf(src, from_page=page - 1, to_page=page - 1)
    dst.save(one)
    ref = pb.reference(one, testset)
    ref['logical'] = logical_lines(src[page - 1], testset)
    tables = src[page - 1].find_tables().tables
    ref['table'] = [[norm_cell(c or '') for c in row] for row in tables[0].extract()] if tables else None
    return ref


def logical_lines(page, testset: dict) -> list[dict]:
    """Monospace lines with print-wrapped continuations joined (see the docstring)."""
    top = testset['header_band'] if not testset.get('scanned') else testset['header_share'] * page.rect.height
    raw = []
    for block in page.get_text('dict')['blocks']:
        for line in block.get('lines', []):
            if line['bbox'][1] < top:
                continue
            spans = [s for s in line['spans'] if any(m in s['font'] for m in MONO)]
            text = ''.join(s['text'] for s in spans)
            if text.strip():
                x0 = spans[0]['bbox'][0]
                x1 = spans[-1]['bbox'][2]
                width = (x1 - x0) / max(1, len(text))
                raw.append({'x0': x0, 'x1': x1, 'cw': width, 'text': text.rstrip()})
    if not raw:
        return []
    cw = sorted(r['cw'] for r in raw)[len(raw) // 2]
    right = max(r['x1'] for r in raw)
    left = min(r['x0'] for r in raw)
    out = []
    for r in raw:
        first = r['text'].strip().split(' ')[0]
        prev = out[-1] if out else None
        if prev and r['x0'] > prev['first_x0'] + 1 and prev['last_x1'] + cw * (1 + len(first)) > right + cw / 2:
            tail = prev['text']
            cont = r['text'].strip()
            if re.search(r'[A-Za-z]-$', tail) and cont[:1].islower():
                tail = tail[:-1]
            sep = ' ' if not tail.endswith(('_', '-', '.', '(', '[', ',')) else ''
            prev['text'] = tail + sep + cont
            prev['parts'] += 1
            prev['comment_wrap'] = prev['comment_wrap'] or bool(re.search(r'(^|\s)[#%]', tail))
            prev['last_x0'], prev['last_x1'] = r['x0'], r['x1']
        else:
            out.append({'text': r['text'], 'parts': 1, 'comment_wrap': False,
                        'indent': round((r['x0'] - left) / cw), 'first_x0': r['x0'], 'last_x0': r['x0'],
                        'last_x1': r['x1']})
    return [{k: v for k, v in d.items() if not k.startswith(('last_', 'first_'))} for d in out]


def norm_cell(text: str) -> str:
    text = unicodedata.normalize('NFKC', text).replace('−', '-').replace('–', '-')
    return ' '.join(text.split())


# ---------------------------------------------------------------- check and score

def clean_reply(text: str) -> str:
    text = text.strip()
    m = re.fullmatch(r'```[a-zA-Z]*\n(.*?)\n?```', text, re.S)
    return m.group(1) if m else text


def structure_problems(xhtml: str) -> tuple[list[str], ET.Element | None]:
    try:
        root = ET.fromstring(f'<body>{xhtml}</body>')
    except ET.ParseError as e:
        return [f'not well-formed XML ({e})'], None
    problems = []
    bad = collections.Counter(el.tag for el in root.iter() if el.tag != 'body' and el.tag not in ALLOWED)
    if bad:
        problems.append('tags not allowed: ' + ', '.join(sorted(bad)))
    attrs = collections.Counter(f'{el.tag}@{a}' for el in root.iter() for a in el.attrib
                                if (el.tag, a) not in (('img', 'alt'), ('a', 'href')))
    if attrs:
        problems.append('attributes not allowed: ' + ', '.join(sorted(attrs)))
    return problems, root


def score_output(ref: dict, xhtml: str) -> dict:
    blocks, images = pb.parse_html(xhtml)
    s = pb.score(ref, {'files': 1, 'format': 'html', 'blocks': blocks, 'images': images}, [], {})
    ow = s.pop('_words')
    out = {k: s[k] for k in ('recall', 'precision', 'bigram_recall', 'header_residue', 'bare_page_numbers',
                             'paragraphs', 'tables', 'images')}
    out['extra_words'] = sum((ow - ref['words']).values())
    out['missing_words'] = sum((ref['words'] - ow).values())
    if s['code']:
        pres = [b['text'] for b in blocks if b['kind'] == 'code']
        out['code'] = {'pre_blocks': len(pres), 'pre_multiline': sum(1 for t in pres if '\n' in t.strip('\n')),
                       'tokens_in_order': s['code']['tokens_in_order'],
                       'bakeoff_wrapped_source': s['code']['wrapped_comments_source'],
                       'bakeoff_wrapped_joined': s['code']['wrapped_joined'],
                       **logical_metrics(ref['logical'], pres)}
    if ref['table'] is not None:
        out['table'] = table_metrics(ref['table'], xhtml)
    return out


def logical_metrics(logical: list[dict], pres: list[str]) -> dict:
    lines = [ln for t in pres for ln in t.split('\n') if ln.strip()]
    squeezed = collections.defaultdict(list)
    for ln in lines:
        squeezed[re.sub(r'\s', '', ln)].append(len(ln) - len(ln.lstrip(' ')))
    found = wrapped = wrapped_found = comment = comment_found = indent_ok = 0
    base = min((min(v) for v in squeezed.values()), default=0)
    for ll in logical:
        key = re.sub(r'\s', '', ll['text'])
        hit = key in squeezed
        found += hit
        if ll['parts'] > 1:
            wrapped += 1
            wrapped_found += hit
            if ll['comment_wrap']:
                comment += 1
                comment_found += hit
        if hit and (squeezed[key][0] - base) == ll['indent']:
            indent_ok += 1
    return {'logical_lines': len(logical), 'logical_found': found, 'wrapped_lines': wrapped,
            'wrapped_joined': wrapped_found, 'comment_wraps': comment, 'comment_wraps_joined': comment_found,
            'indent_ok': indent_ok}


def table_metrics(ref_rows: list[list[str]], xhtml: str) -> dict:
    try:
        root = ET.fromstring(f'<body>{xhtml}</body>')
    except ET.ParseError:
        root = None
    rows = []
    if root is not None:
        for table in root.iter('table'):
            for tr in table.iter('tr'):
                rows.append([norm_cell(''.join(td.itertext())) for td in tr if td.tag in ('td', 'th')])
            break
    else:  # fall back to a lenient parse of the first table
        m = re.search(r'<table.*?</table>', xhtml, re.S)
        for tr in re.findall(r'<tr.*?</tr>', m.group(0) if m else '', re.S):
            rows.append([norm_cell(re.sub(r'<[^>]+>', '', c)) for c in re.findall(r'<t[dh][^>]*>(.*?)</t[dh]>', tr, re.S)])
    match = total = 0
    for r, row in enumerate(ref_rows):
        for c, cell in enumerate(row):
            total += 1
            match += r < len(rows) and c < len(rows[r]) and rows[r][c] == cell
    return {'ref_rows': len(ref_rows), 'ref_cols': max(map(len, ref_rows)), 'rows': len(rows),
            'cols': max(map(len, rows), default=0), 'cells_matched': match, 'cells': total}


def check(ref: dict, xhtml: str, scanned: bool) -> list[str]:
    problems, _root = structure_problems(xhtml)
    s = score_output(ref, xhtml)
    th = THRESHOLDS['scanned' if scanned else 'text']
    blocks, _ = pb.parse_html(xhtml)
    ow = pb.words('\n'.join(b['text'] for b in blocks))
    if (s['recall'] or 0) < th['recall']:
        missing = [w for w, _n in (ref['words'] - ow).most_common(40)]
        problems.append(f'words of the page missing ({s["missing_words"]}), e.g.: ' + ' '.join(missing))
    if (s['precision'] or 0) < th['precision']:
        extra = [w for w, _n in (ow - ref['words']).most_common(40)]
        problems.append(f'words not on the page ({s["extra_words"]}), e.g.: ' + ' '.join(extra))
    if s.get('code') and (s['code']['tokens_in_order'] or 0) < th['tokens_in_order']:
        problems.append('code differs from the printed code (characters changed, dropped or reordered); '
                        'reproduce it exactly')
    return problems


# ---------------------------------------------------------------- calls

def session_counts() -> dict:
    out = {'session_dirs': len(os.listdir(SESSION_STATE)) if os.path.isdir(SESSION_STATE) else None}
    if os.path.exists(SESSION_STORE):
        con = sqlite3.connect(f'file:{SESSION_STORE}?mode=ro', uri=True)
        try:
            for table in ('sessions', 'turns'):
                out[f'store_{table}'] = con.execute(f'SELECT count(*) FROM {table}').fetchone()[0]
        finally:
            con.close()
    return out


def run_case(case: dict, args, backend, replay: str | None, out_dir: str | None) -> dict:
    from src.llm import Image, LLMRequest, Message
    key = case['key']
    prompt = (f'{PROMPT.format(image_line=IMAGE_LINE if case["variant"] == "img" else "", disagree=DISAGREE[case["variant"]])}'
              f'\nDOCLING:\n{case["docling"]}\n\nTEXT LAYER:\n{case["layer"]}\n')
    images = [Image(case['png'], 'image/png')] if case['variant'] == 'img' else []
    calls, replies = [], []
    saved = json.load(open(os.path.join(replay, key + '.json'))) if replay else None
    messages = [Message('user', prompt)]
    for attempt in (1, 2):
        if saved:
            if attempt > len(saved['replies']):
                break
            reply = saved['replies'][attempt - 1]
            calls.append(saved['calls'][attempt - 1])
        else:
            t0 = time.monotonic()
            req = LLMRequest(system='', messages=list(messages), model=case['model'], timeout=args.timeout,
                             effort=case['effort'], images=images)
            try:
                resp = backend.complete(req, threading.Event())
            except Exception as e:  # recorded, not raised: one failed call does not stop the trial
                calls.append({'seconds': round(time.monotonic() - t0, 1), 'error': type(e).__name__})
                break
            reply = resp.text
            calls.append({'seconds': round(time.monotonic() - t0, 1), 'stop': resp.stop_reason,
                          'tokens_in': resp.usage.input_tokens if resp.usage else None,
                          'tokens_out': resp.usage.output_tokens if resp.usage else None})
        replies.append(reply)
        problems = check(case['ref'], clean_reply(reply), case['scanned'])
        calls[-1]['problems'] = [p.split(' (')[0].split(':')[0] for p in problems]
        if not problems or attempt == 2:
            break
        messages += [Message('assistant', reply),
                     Message('user', 'Your reply has these problems:\n- ' + '\n- '.join(problems)
                             + '\nReply again with the corrected XHTML fragment only.')]
    if out_dir and not replay:
        with open(os.path.join(out_dir, key + '.json'), 'w') as fh:
            json.dump({'replies': replies, 'calls': calls}, fh)
    final = clean_reply(replies[-1]) if replies else ''
    result = {'calls': calls, 'retried': len(calls) > 1}
    if replies:
        problems, _ = structure_problems(final)
        result.update(score_output(case['ref'], final), structure_ok=not problems,
                      passed=not check(case['ref'], final, case['scanned']))
        if out_dir:
            blocks, _ = pb.parse_html(final)
            ow = pb.words('\n'.join(b['text'] for b in blocks))
            with open(os.path.join(out_dir, key + '.words.txt'), 'w') as fh:
                fh.write('EXTRA ' + ' '.join(sorted((ow - case['ref']['words']).elements())) + '\n')
                fh.write('MISSING ' + ' '.join(sorted((case['ref']['words'] - ow).elements())) + '\n')
    return result


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('--doc', action='append', required=True, metavar='NAME=PDF,TESTSET,DOCLING_JSON')
    ap.add_argument('--page', action='append', required=True, metavar='NAME:SUB')
    ap.add_argument('--models', nargs='+', default=['claude-sonnet-5.5', 'gpt-6.2-sol'])
    ap.add_argument('--variants', nargs='+', default=['text', 'img'], choices=['text', 'img'])
    ap.add_argument('--effort', default='low')
    ap.add_argument('--timeout', type=float, default=300)
    ap.add_argument('--workers', type=int, default=4)
    ap.add_argument('--out', help='keep replies and word lists here (book text: scratch only)')
    ap.add_argument('--replay', help='score the replies kept in this folder; no model call')
    ap.add_argument('--json', help='write the numbers to this file')
    ap.add_argument('--pages-only', action='store_true', help='print the page references and the Docling baseline; no call')
    args = ap.parse_args(argv)
    docs = {}
    for spec in args.doc:
        name, _, paths = spec.partition('=')
        pdf, ts, dj = paths.split(',')
        docs[name] = {'pdf': pdf, 'testset': json.load(open(ts)), 'docling': json.load(open(dj))}
    if args.out:
        os.makedirs(args.out, exist_ok=True)
    tmp = tempfile.mkdtemp(prefix='repair-')
    pages, cases = {}, []
    for spec in args.page:
        name, _, sub = spec.partition(':')
        d, sub = docs[name], int(sub)
        scanned = bool(d['testset'].get('scanned'))
        ref = page_reference(d['pdf'], sub, d['testset'], tmp)
        dl_html = docling_page_html(d['docling'], sub)
        page = pymupdf.open(d['pdf'])[sub - 1]
        pages[spec] = {'scanned': scanned, 'ref_words': sum(ref['words'].values()),
                       'mono_lines': len(ref['mono_lines']), 'logical_lines': len(ref['logical']),
                       'wrapped_lines': sum(1 for x in ref['logical'] if x['parts'] > 1),
                       'comment_wraps': sum(1 for x in ref['logical'] if x['comment_wrap']),
                       'ref_table': [len(ref['table']), max(map(len, ref['table']))] if ref['table'] else None,
                       'docling': score_output(ref, dl_html)}
        png = page_png(d['pdf'], sub, tmp)
        for model in args.models:
            for variant in args.variants:
                cases.append({'key': f'{name}{sub}-{model}-{variant}-{args.effort}', 'page': spec, 'model': model,
                              'variant': variant, 'effort': args.effort, 'scanned': scanned, 'ref': ref,
                              'docling': dl_html, 'layer': text_layer(page), 'png': png})
    if args.pages_only:
        print(json.dumps({'pages': pages}, indent=1))
        return 0
    backend = None
    before = after = None
    if not args.replay:
        from src.llm.copilot_sdk import CopilotSDK
        backend = CopilotSDK()
        before = session_counts()
    results = {}
    with concurrent.futures.ThreadPoolExecutor(args.workers) as pool:
        futures = {pool.submit(run_case, c, args, backend, args.replay, args.out): c for c in cases}
        for fut in concurrent.futures.as_completed(futures):
            c = futures[fut]
            results[c['key']] = {'page': c['page'], 'model': c['model'], 'variant': c['variant'],
                                 'effort': c['effort'], **fut.result()}
            print(f'done {c["key"]}', file=sys.stderr)
    if not args.replay:
        time.sleep(2)
        after = session_counts()
    report = {'pages': pages, 'results': dict(sorted(results.items())), 'sessions_before': before,
              'sessions_after': after}
    print(json.dumps(report, indent=1))
    if args.json:
        with open(args.json, 'w') as fh:
            json.dump(report, fh, indent=1)
    return 0


if __name__ == '__main__':
    sys.exit(main())
