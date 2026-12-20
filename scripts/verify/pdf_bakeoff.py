#!/usr/bin/env python3
"""PDF input spike: score PDF extractors' outputs against the PDF text layer.

For one test PDF (a sub-PDF cut by `pdf_testset.py`, or any PDF) and the
output folders of several extractors (Calibre, Docling, Marker, MinerU, ...),
prints per tool:

- text fidelity: the output's word multiset against the reference words,
  recall (share of reference words found: low = dropped text) and precision
  (share of output words found in the reference: low = invented, garbled or
  repeated text). The reference is the PDF text layer (`pdftotext`, per page,
  the header band of `testset.json` cut off, a line that is only a page
  number in the bottom 12% of the page dropped). For a scanned book the text layer is the scanner's OCR, so
  both numbers then measure agreement with that OCR, not truth. Both sides
  are NFKC-normalised, de-hyphenated the same way (`ex- ample` -> `example`
  when the second part is lowercase) and lowercased;
- reading order: the share of the reference's adjacent word pairs found in
  the output (bigram recall; pdftotext's order is the reference, so lines of
  two columns interleaved, or a block moved, lower it);
- residue: running-header strings found in the output beyond their count in
  the reference body, and paragraphs that are only a printed page number;
- broken joins: a paragraph that ends without terminal punctuation followed
  by a paragraph that starts lowercase (a paragraph cut at a line or page
  break);
- code (when the PDF has monospace text): code blocks in the output
  (`<pre>` or fenced), the share of the monospace source tokens matched in
  source order by tokens inside code blocks (difflib matching blocks), lines
  inside code blocks, the share of source monospace lines found as an
  identical line (whitespace collapsed) inside a code block (0 when a tool
  joins code lines into one), lines inside code blocks that end in a hyphen followed by a lowercase line (print
  hyphenation left in), and wrapped comment lines (a source monospace line after a `#`/`%`
  comment line that has no comment marker and is indented deeper): how many
  are still a line of their own inside a code block (left split) and how
  many were joined to the line before;
- tables, images and headings: `<table>`/pipe tables, `<img>`/`![]()`
  against distinct caption labels in the reference (or the counts given with
  `--tables-expected` / `--figures-expected`), and headings against the outline entries of the chosen pages (`--source` and
  `testset.json`): found, and pairs whose level order disagrees;
- seconds per page and peak memory from `time.txt` (`/usr/bin/time -l`) in
  each output folder: maximum resident set size and macOS's peak memory
  footprint (which also counts memory the GPU (MPS) side holds);
- with two or more tools, the pairwise agreement of their word multisets
  (F1), which is the only text measure without a reference.

Prints numbers only, never book text; `--json FILE` writes the same numbers.

Each `--result NAME=DIR` folder is searched for the tool's main output:
`.html`/`.xhtml` files (Calibre's `titlepage.xhtml` left out; several files
are read in name order), else `.md` files.

Needs PyMuPDF and poppler's `pdftotext`; run it from a separate environment.

Usage:
    python3 -I scripts/verify/pdf_bakeoff.py --pdf SUB.pdf [--testset testset.json]
        [--source BOOK.pdf] --result calibre=DIR --result docling=DIR ... [--json OUT]
"""

from __future__ import annotations

import argparse
import collections
import difflib
import glob
import html
import html.parser
import json
import os
import re
import subprocess
import sys
import unicodedata

import pymupdf

TERMINAL = tuple('.?!:;"”)’]')
WORD = re.compile(r"[a-z0-9]+(?:'[a-z]+)?")
BLOCK_TAGS = {'p', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'pre', 'li', 'table', 'figcaption', 'blockquote', 'dt', 'dd'}
CAPTION = re.compile(r'^\s*(FIGURE|Figure|Fig\.|TABLE|Table)\s*([0-9]+(?:\.[0-9]+)?)', re.M)


# ---------------------------------------------------------------- text helpers

def norm(text: str) -> str:
    text = unicodedata.normalize('NFKC', text)
    text = text.replace('’', "'").replace('‘', "'").replace('­', '')
    text = re.sub(r'(\w)[-‐‑]\s+([a-z])', r'\1\2', text)
    return text.lower()


def words(text: str) -> collections.Counter:
    return collections.Counter(WORD.findall(norm(text)))


def bigrams(text: str) -> collections.Counter:
    seq = WORD.findall(norm(text))
    return collections.Counter(zip(seq, seq[1:]))


def overlap(a: collections.Counter, b: collections.Counter) -> int:
    return sum((a & b).values())


def f1(a: collections.Counter, b: collections.Counter) -> float:
    common = overlap(a, b)
    total = sum(a.values()) + sum(b.values())
    return 2 * common / total if total else 0.0


# ---------------------------------------------------------------- reference

def is_page_number(text: str) -> bool:
    t = text.strip().lower()
    return bool(re.fullmatch(r'\d{1,4}|[ivxlc]{1,7}', t))


def reference(pdf: str, testset: dict | None) -> dict:
    doc = pymupdf.open(pdf)
    body, headers, numbers, mono_lines = [], [], set(), []
    for i, page in enumerate(doc):
        w, h = page.rect.width, page.rect.height
        if testset and testset.get('scanned'):
            top = testset['header_share'] * h
        elif testset:
            top = testset['header_band']
        else:
            top = 0
        def crop(y0, y1):
            out = subprocess.run(['pdftotext', '-f', str(i + 1), '-l', str(i + 1), '-x', '0', '-y', str(int(y0)),
                                  '-W', str(int(w) + 1), '-H', str(int(y1 - y0)), pdf, '-'],
                                 capture_output=True, text=True, check=True).stdout
            return out
        text = crop(top, h + 1)
        lines = [ln for ln in text.splitlines() if ln.strip()]
        by_line = collections.defaultdict(list)
        for wd in page.get_text('words'):
            by_line[(wd[5], wd[6])].append(wd)
        for line_words in by_line.values():
            if len(line_words) == 1 and line_words[0][1] > 0.88 * h and is_page_number(line_words[0][4]):
                token = line_words[0][4].strip()
                for j in range(len(lines) - 1, -1, -1):
                    if lines[j].strip() == token:
                        numbers.add(lines.pop(j).strip().lower())
                        break
        body.append('\n'.join(lines))
        if top:
            head = ' '.join(crop(0, top).split())
            for part in re.split(r'\s*\b(\d{1,4}|[ivxlc]{1,7})\b\s*', head):
                if is_page_number(part):
                    numbers.add(part.strip().lower())
                elif len(part.strip()) > 3:
                    headers.append(part.strip())
        for block in page.get_text('dict')['blocks']:
            for line in block.get('lines', []):
                if line['bbox'][1] < top:
                    continue
                text_m = ''.join(s['text'] for s in line['spans'] if 'Courier' in s['font'] or 'Mono' in s['font'])
                if text_m.strip():
                    mono_lines.append((line['bbox'][0], text_m))
    full = '\n'.join(body)
    return {'text': full, 'words': words(full), 'bigrams': bigrams(full), 'headers': sorted(set(headers)), 'numbers': numbers,
            'mono_lines': mono_lines, 'pages': doc.page_count,
            'captions': caption_labels(full)}


def caption_labels(text: str) -> dict:
    out = {'figure': set(), 'table': set()}
    for kind, label in CAPTION.findall(text):
        out['table' if kind.lower().startswith('t') else 'figure'].add(label)
    return {k: len(v) for k, v in out.items()}


# ---------------------------------------------------------------- outputs

class Blocks(html.parser.HTMLParser):
    """HTML -> list of blocks (kind, level, text)."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.blocks: list[dict] = []
        self.stack: list[str] = []
        self.current: dict | None = None
        self.depth = 0
        self.loose: list[str] = []
        self.images = 0
        self.skip = 0

    def flush_loose(self):
        text = ''.join(self.loose).strip()
        if text:
            self.blocks.append({'kind': 'para', 'level': 0, 'text': text})
        self.loose = []

    def handle_starttag(self, tag, attrs):
        if tag in ('script', 'style', 'head', 'title'):
            self.skip += 1
            return
        if tag == 'img':
            self.images += 1
            return
        if tag == 'br':
            (self.current['parts'] if self.current else self.loose).append('\n')
            return
        if self.current is not None:
            if tag == self.current['tag']:
                self.depth += 1
            if tag in ('td', 'th', 'tr'):
                self.current['parts'].append(' ')
            return
        if tag in BLOCK_TAGS:
            self.flush_loose()
            kind = 'heading' if re.fullmatch(r'h[1-6]', tag) else {'pre': 'code', 'table': 'table'}.get(tag, 'para')
            self.current = {'tag': tag, 'kind': kind, 'level': int(tag[1]) if kind == 'heading' else 0, 'parts': []}
            self.depth = 1
        elif tag in ('div', 'section', 'figure', 'body', 'article'):
            self.flush_loose()

    def handle_endtag(self, tag):
        if tag in ('script', 'style', 'head', 'title'):
            self.skip = max(0, self.skip - 1)
            return
        if self.current is not None:
            if tag == self.current['tag']:
                self.depth -= 1
                if self.depth == 0:
                    text = ''.join(self.current['parts'])
                    if self.current['kind'] != 'code':
                        text = ' '.join(text.split())
                    if text.strip():
                        self.blocks.append({'kind': self.current['kind'], 'level': self.current['level'], 'text': text})
                    elif self.current['kind'] == 'table':
                        self.blocks.append({'kind': 'table', 'level': 0, 'text': ''})
                    self.current = None
            return
        if tag in ('div', 'section', 'figure', 'body', 'article'):
            self.flush_loose()

    def handle_data(self, data):
        if self.skip:
            return
        if self.current is not None:
            self.current['parts'].append(data)
        else:
            self.loose.append(data)


def parse_html(text: str) -> tuple[list[dict], int]:
    parser = Blocks()
    parser.feed(text)
    parser.close()
    parser.flush_loose()
    return parser.blocks, parser.images


def md_inline(text: str) -> str:
    text = re.sub(r'!\[[^\]]*\]\([^)]*\)', ' ', text)
    text = re.sub(r'\[([^\]]*)\]\([^)]*\)', r'\1', text)
    text = re.sub(r'<[^>]+>', ' ', text)
    text = re.sub(r'(\*\*|__|\*|`)', '', text)
    text = re.sub(r'(?<!\w)_(?!\s)|(?<!\s)_(?!\w)', '', text)
    return html.unescape(text)


def parse_md(text: str) -> tuple[list[dict], int]:
    blocks, images = [], len(re.findall(r'!\[[^\]]*\]\([^)]*\)', text)) + len(re.findall(r'<img\b', text))
    lines = text.splitlines()
    i, para = 0, []

    def flush():
        if para:
            joined = ' '.join(x.strip() for x in para)
            if joined.strip():
                blocks.append({'kind': 'para', 'level': 0, 'text': md_inline(joined)})
            para.clear()

    while i < len(lines):
        line = lines[i]
        if line.strip().startswith('```'):
            flush()
            code = []
            i += 1
            while i < len(lines) and not lines[i].strip().startswith('```'):
                code.append(lines[i])
                i += 1
            blocks.append({'kind': 'code', 'level': 0, 'text': '\n'.join(code)})
        elif re.match(r'#{1,6}\s', line):
            flush()
            level = len(line) - len(line.lstrip('#'))
            blocks.append({'kind': 'heading', 'level': level, 'text': md_inline(line.lstrip('#').strip())})
        elif '<table' in line.lower():
            flush()
            buf = [line]
            while '</table>' not in buf[-1].lower() and i + 1 < len(lines):
                i += 1
                buf.append(lines[i])
            blocks.append({'kind': 'table', 'level': 0, 'text': ' '.join(md_inline(' '.join(buf)).split())})
        elif line.lstrip().startswith('|'):
            flush()
            rows = []
            while i < len(lines) and lines[i].lstrip().startswith('|'):
                if not re.fullmatch(r'[\s|:\-]+', lines[i]):
                    rows.append(lines[i].replace('|', ' '))
                i += 1
            i -= 1
            blocks.append({'kind': 'table', 'level': 0, 'text': ' '.join(md_inline(' '.join(rows)).split())})
        elif not line.strip():
            flush()
        elif re.match(r'\s*([-*+]|\d+[.)])\s', line):
            flush()
            para.append(re.sub(r'^\s*([-*+]|\d+[.)])\s', '', line))
            flush()
        elif line.startswith('    ') and not para:
            code = []
            while i < len(lines) and (lines[i].startswith('    ') or not lines[i].strip()):
                code.append(lines[i][4:])
                i += 1
            i -= 1
            blocks.append({'kind': 'code', 'level': 0, 'text': '\n'.join(code).strip('\n')})
        else:
            para.append(line)
        i += 1
    flush()
    return blocks, images


def load_output(directory: str) -> dict:
    files = sorted(p for p in glob.glob(os.path.join(directory, '**', '*'), recursive=True)
                   if p.endswith(('.html', '.xhtml', '.htm')) and os.path.basename(p) != 'titlepage.xhtml')
    kind = 'html'
    if not files:
        files = sorted(glob.glob(os.path.join(directory, '**', '*.md'), recursive=True))
        kind = 'md'
    blocks, images = [], 0
    for path in files:
        with open(path, encoding='utf-8', errors='replace') as fh:
            b, n = (parse_html if kind == 'html' else parse_md)(fh.read())
        blocks += b
        images += n
    return {'files': len(files), 'format': kind, 'blocks': blocks, 'images': images}


def timing(directory: str) -> dict:
    path = os.path.join(directory, 'time.txt')
    out = {'seconds': None, 'peak_mb': None, 'footprint_mb': None}
    if os.path.exists(path):
        text = open(path, errors='replace').read()
        m = re.search(r'([\d.]+) real', text)
        r = re.search(r'(\d+)\s+maximum resident set size', text)
        out['seconds'] = float(m.group(1)) if m else None
        f = re.search(r'(\d+)\s+peak memory footprint', text)
        out['peak_mb'] = round(int(r.group(1)) / 1048576) if r else None
        out['footprint_mb'] = round(int(f.group(1)) / 1048576) if f else None
    return out


# ---------------------------------------------------------------- metrics

def code_tokens(text: str) -> list[str]:
    return re.findall(r'[A-Za-z_][A-Za-z_0-9]*|\d+(?:\.\d+)?|[^\sA-Za-z_0-9]', unicodedata.normalize('NFKC', text))


def wrapped_comments(lines: list[tuple[float, str]]) -> list[tuple[str, str]]:
    """Source lines after a comment line that carry no marker and are indented
    deeper (a comment the print layout wrapped), with the line before them."""
    found, prev, prev_text = [], None, ''
    for indent, text in lines:
        body = text.strip()
        if prev is not None and body and not re.match(r'[#%]', body) and indent > prev + 1:
            found.append((prev_text, text))
            prev_text = text
            continue  # a wrapped line keeps the comment open
        m = re.search(r'(?<![\'"])\s[#%]|^\s*[#%]', text)
        prev = indent if m else None
        prev_text = text
    return found


def code_metrics(ref: dict, blocks: list[dict]) -> dict | None:
    if not ref['mono_lines']:
        return None
    src = code_tokens('\n'.join(t for _x, t in ref['mono_lines']))
    code_blocks = [b['text'] for b in blocks if b['kind'] == 'code']
    out = code_tokens('\n'.join(code_blocks))
    sm = difflib.SequenceMatcher(None, src, out, autojunk=False)
    matched = sum(m.size for m in sm.get_matching_blocks())
    hyph = 0
    out_lines = []
    for block in code_blocks:
        lines = block.split('\n')
        for a, b in zip(lines, lines[1:]):
            if a.rstrip().endswith('-') and b.strip()[:1].islower():
                hyph += 1
        out_lines += [(len(ln) - len(ln.lstrip()), ln) for ln in lines]
    src_hyph = sum(1 for (_x, a), (_y, b) in zip(ref['mono_lines'], ref['mono_lines'][1:])
                   if a.rstrip().endswith('-') and b.strip()[:1].islower())
    # source indents are in points; output indents in characters (Courier 9 pt ~ 5.4 pt per char)
    src_lines = [(x / 5.4, t) for x, t in ref['mono_lines']]
    src_set = collections.Counter(' '.join(t.split()) for _x, t in ref['mono_lines'])
    out_set = collections.Counter(' '.join(t.split()) for _i, t in out_lines if t.strip())
    return {'code_blocks': len(code_blocks), 'source_tokens': len(src),
            'source_lines': len(ref['mono_lines']), 'code_lines_out': sum(out_set.values()),
            'source_lines_kept': round(overlap(src_set, out_set) / len(ref['mono_lines']), 3),
            'tokens_in_order': round(matched / len(src), 3) if src else None,
            'hyphen_splits': hyph, 'hyphen_splits_source': src_hyph,
            **wrap_metrics(wrapped_comments(src_lines), out_lines)}


def wrap_metrics(wraps: list[tuple[str, str]], out_lines: list[tuple[int, str]]) -> dict:
    """Per wrapped source comment line: still a line of its own in the output
    (left split: a syntax error when run), or joined to the line before it."""
    out = [' '.join(t.split()) for _i, t in out_lines if t.strip()]
    lines, joined_text = set(out), '\n'.join(out)
    split = joined = 0
    for before, cont in wraps:
        b, c = ' '.join(before.split()), ' '.join(cont.split())
        if c in lines:
            split += 1
        elif f'{b} {c}' in joined_text or f'{b}{c}' in joined_text:
            joined += 1
    return {'wrapped_comments_source': len(wraps), 'wrapped_left_split': split, 'wrapped_joined': joined}


def heading_metrics(outline: list[tuple[int, str]], blocks: list[dict]) -> dict:
    heads = [b for b in blocks if b['kind'] == 'heading']
    found, pairs = [], []
    for level, title in outline:
        t = ' '.join(norm(title).split())
        best, best_ratio = None, 0.0
        for h in heads:
            ratio = difflib.SequenceMatcher(None, t, ' '.join(norm(h['text']).split())).ratio()
            if ratio > best_ratio:
                best, best_ratio = h, ratio
        if best is not None and best_ratio >= 0.8:
            found.append((level, best['level']))
    disorder = sum(1 for (a, x), (b, y) in [(p, q) for i, p in enumerate(found) for q in found[i + 1:]]
                   if (a < b and x >= y) or (a > b and x <= y))
    return {'headings': len(heads), 'outline_expected': len(outline), 'outline_found': len(found),
            'level_order_disagreements': disorder, 'levels_used': sorted({h['level'] for h in heads})}


def score(ref: dict, out: dict, outline, expected: dict) -> dict:
    blocks = out['blocks']
    text = '\n'.join(b['text'] for b in blocks)
    ow = words(text)
    common = overlap(ref['words'], ow)
    ref_n, out_n = sum(ref['words'].values()), sum(ow.values())
    norm_out = ' '.join(norm(text).split())
    norm_ref = ' '.join(norm(ref['text']).split())
    header_residue = 0
    for header in ref['headers']:
        h = ' '.join(norm(header).split())
        header_residue += max(0, norm_out.count(h) - norm_ref.count(h))
    bare_numbers = sum(1 for b in blocks if b['kind'] in ('para', 'heading') and b['text'].strip().lower() in ref['numbers'])
    paras = [b['text'].strip() for b in blocks if b['kind'] == 'para']
    joins = sum(1 for a, b in zip(paras, paras[1:]) if a and b and not a.endswith(TERMINAL) and b[:1].islower())
    return {
        'output_files': out['files'], 'format': out['format'], 'blocks': len(blocks), 'paragraphs': len(paras),
        'ref_words': ref_n, 'out_words': out_n,
        'recall': round(common / ref_n, 3) if ref_n else None,
        'precision': round(common / out_n, 3) if out_n else None,
        'bigram_recall': round(overlap(ref['bigrams'], bigrams(text)) / max(1, sum(ref['bigrams'].values())), 3),
        'header_residue': header_residue, 'bare_page_numbers': bare_numbers, 'broken_joins': joins,
        'code': code_metrics(ref, blocks),
        'tables': sum(1 for b in blocks if b['kind'] == 'table'), 'tables_expected': expected.get('tables', ref['captions']['table']),
        'images': out['images'], 'figures_expected': expected.get('figures', ref['captions']['figure']),
        'headings': heading_metrics(outline, blocks),
        '_words': ow,
    }


def outline_for(source: str | None, testset: dict | None) -> list[tuple[int, str]]:
    if not source or not testset:
        return []
    chosen = set(testset['order'])
    return [(lvl, title) for lvl, title, page in pymupdf.open(source).get_toc() if page in chosen]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('--pdf', required=True, help='the PDF the tools were run on')
    ap.add_argument('--testset', help='testset.json of pdf_testset.py (header band, chosen pages)')
    ap.add_argument('--source', help='the full book PDF, for its outline')
    ap.add_argument('--result', action='append', required=True, metavar='NAME=DIR')
    ap.add_argument('--json', help='write the numbers to this file')
    ap.add_argument('--tables-expected', type=int, help='tables on the pages (default: distinct TABLE captions)')
    ap.add_argument('--figures-expected', type=int, help='figures on the pages (default: distinct FIGURE captions)')
    args = ap.parse_args(argv)
    testset = json.load(open(args.testset)) if args.testset else None
    ref = reference(args.pdf, testset)
    outline = outline_for(args.source, testset)
    results = {}
    for item in args.result:
        name, _, directory = item.partition('=')
        out = load_output(directory)
        expected = {k: v for k, v in (('tables', args.tables_expected), ('figures', args.figures_expected))
                    if v is not None}
        results[name] = {**score(ref, out, outline, expected), **timing(directory)}
        t = results[name]
        t['sec_per_page'] = round(t['seconds'] / ref['pages'], 2) if t['seconds'] else None
    names = list(results)
    agreement = {f'{a}~{b}': round(f1(results[a]['_words'], results[b]['_words']), 3)
                 for i, a in enumerate(names) for b in names[i + 1:]}
    for r in results.values():
        del r['_words']
    report = {'pages': ref['pages'], 'ref_words': sum(ref['words'].values()), 'header_strings': len(ref['headers']),
              'mono_lines': len(ref['mono_lines']), 'captions': ref['captions'], 'outline_entries': len(outline),
              'tools': results, 'agreement_f1': agreement}
    print(json.dumps(report, indent=1))
    if args.json:
        with open(args.json, 'w') as fh:
            json.dump(report, fh, indent=1)
    return 0


if __name__ == '__main__':
    sys.exit(main())
