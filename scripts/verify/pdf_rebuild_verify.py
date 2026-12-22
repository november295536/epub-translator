#!/usr/bin/env python3
"""PDF input spike: one model rebuild per page, one check by a model of
another vendor, one fix; how much does that leave wrong, and how many
planted errors does the check catch?

Makes REAL model calls through the Copilot SDK; run it only on purpose. Needs the
image-capable SDK backend (PR #20) first on PYTHONPATH, PyMuPDF and poppler.
Reuses `pdf_repair_trial` (Docling HTML of a page, the text layer listing,
the reference of a page, the scores) and `pdf_bakeoff` from this folder. The
only model path is `CopilotSDK().complete`.

Documents (`--doc NAME=PDF,TESTSET,DOCLING_JSON[,TRUTH_PDF]`): pages are
pages of PDF. With TRUTH_PDF (same page count) the reference is that PDF's
text layer, so an image-only render of a text-based test PDF is scored
against the exact printed text; the model never sees TRUTH_PDF.

Per page (`--page NAME:N`):
  1. rebuild (`--rebuild-model`, default claude-opus-5.5): the page image
     (pdftoppm, `--dpi`, gray PNG) as the authority, plus hints labelled by
     trust: the PDF text layer as "exact characters" when PDF has one, else
     Docling's OCR as "may be wrong"; and Docling's blocks. Reply: XHTML in
     the fixed tag set of the repair trial. Malformed XHTML or a tag outside
     the set gets one retry (the only deterministic gate).
  2. check (`--check-model`, default gpt-6.2-sol): the same image, the same
     hints and the rebuilt XHTML; reply: JSON `{"issues": [{"kind",
     "found", "expected", "where"}]}`, every difference between the XHTML
     and what is printed (wording, characters, code, missing/extra text,
     structure).
  3. fix: when there are issues, the rebuild conversation continues with the
     issue list (fix what the image confirms, keep the rest); one call.
  4. planted (pages without TRUTH_PDF whose PDF has a text layer, or all
     with `--plant-all`): from the final XHTML, up to four errors are planted
     (seeded): letters swapped in a prose word, a digit changed, a sentence
     dropped, the case of a code identifier changed; a fresh check call
     (step 2 prompt) on that XHTML. A planted error is caught when an issue
     names the changed word / token (or, for the sentence, three of its
     words). The other issues of that call are counted as `other`.

Scores against the reference, for Docling's page HTML, the rebuild and the
final XHTML: recall, precision, extra and missing words, code tokens in
order and logical lines joined (code pages), table cells (table pages);
plus issues per check, catches, tokens, seconds. Prints numbers only, never
book text; `--out DIR` (scratch only, book text: never commit) keeps the
replies.

Usage:
    PYTHONPATH=<checkout with images> python3 scripts/verify/pdf_rebuild_verify.py \\
        --doc A=SUB.pdf,testset.json,docling.json --doc S=SCAN.pdf,testset.json,docling_scan.json,SUB.pdf \\
        --page A:1 ... --page S:1 ... [--out DIR] [--json FILE] [--workers 6]
"""

from __future__ import annotations

import argparse
import collections
import concurrent.futures
import json
import os
import random
import re
import subprocess
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pdf_bakeoff as pb  # noqa: E402
import pdf_repair_trial as rt  # noqa: E402
import pymupdf  # noqa: E402

TAGS = ('p h1 h2 h3 h4 pre code table tr th td ul ol li figure img figcaption em strong sup sub a')

REBUILD = """You rebuild one printed book page as XHTML body content.
The PAGE IMAGE is the authority: your output must say exactly what is printed on it.
Hints (use them, but the image decides):
{hints}
Reply with the XHTML fragment only: no code fences, no comments, no <html>/<body>.
Tags allowed: """ + TAGS + """. No attributes except alt="" on img, href on a and class="smallcaps" on h1-h4.
Rules:
- Leave out the running header, the page number and any page footer.
- Keep the printed words exactly: do not add, drop, reword, translate, correct or complete text (keep the author's misspellings). A paragraph cut off at the page end stays cut off.
- Join a word hyphenated at a line end in prose.
- Italic and bold as printed: <em>, <strong>. Heading levels: from the BOOK STRUCTURE when given, else h1 chapter title, h2 section, h3 subsection.
- Code: one <pre><code> per code block, one printed line per line, characters and indentation exactly as printed. The print layout wrapped long lines: a continuation (indented under the line it continues) is joined back onto that line (no hyphen added at the break; a hyphen the layout inserted is dropped). Program output printed in the code stays on its own lines.
- A chart or drawing: <figure><img alt=""/><figcaption>its caption</figcaption></figure>; do not write out text inside the chart.
- A table: one <tr> per printed row, one cell per column, header cells as <th>.
"""
HINT_LAYER = ('- TEXT LAYER: the characters the publisher typeset, one printed line per line: `x y size font | text` '
              '(points from the top left; Courier/Mono fonts are code). Its characters are exact; its line order may not be '
              'the reading order.')
HINT_OCR = ('- OCR: a machine reading of the image (from the extractor below). It may be wrong anywhere: misread letters, '
            'dropped letters, words run together, wrong digits.')
HINT_DOCLING = ('- DOCLING: the blocks an extractor found on the page, as HTML. Block types are usually right; code blocks '
                'lost their line breaks; headings are all h2.')

HINT_SCAN_LAYER = ('- SCANNER OCR LAYER: the invisible text the scanner added, one line per line: `x y size font | text`. '
                   'A machine reading, so it may be wrong anywhere; it is a second reading next to the one below.')
HINT_STRUCTURE = ('- BOOK STRUCTURE: the headings of the book, decided once for the whole book from its contents pages: '
                  'title, level (1 part, 2 chapter, 3 section, 4 subsection) and printed page. THIS PAGE gives the PDF '
                  'page and its printed page number. A heading on this page that is in the structure takes exactly that '
                  'level (h1 for level 1 ... h4 for level 4); the chapter number or label printed with a chapter title is '
                  'part of the same heading. A heading not in the structure (a level below the contents) is one level '
                  'below the nearest heading above it. A heading printed in capitals or small capitals whose title is in '
                  'the structure is written with the capitalisation of the structure and class="smallcaps" on the heading '
                  'element (the only class allowed).')

CHECK = """You check a rebuilt book page against the PAGE IMAGE.
Below: the hints the rebuild had, then the REBUILT XHTML. The rebuild was asked to: leave out running headers, page numbers and footers; keep every printed word exactly (no corrections); join prose words hyphenated at line ends; join print-wrapped code lines back; put charts in <figure> without their inner text; write a heading printed in capitals with the capitalisation of the BOOK STRUCTURE plus class="smallcaps" (not an issue); use the heading levels of the BOOK STRUCTURE when given (else h1/h2/h3 for chapter/section/subsection).
{hints}
Read the image line by line and list EVERY place where the XHTML differs from what is printed, judged by those rules: a wrong, missing or extra character, word, digit or symbol (code above all), a missing or extra line, sentence or block, wrong reading order, wrong structure (table cells, list, heading level, code block, figure), italic/bold lost or added.
Do not report differences the rules ask for. Report only what you can see in the image.
Reply with JSON only: {{"issues": [{{"kind": "text|code|missing|extra|structure|format", "found": "the XHTML's text (short, exact)", "expected": "what the image shows (short, exact)", "where": "a few words of context"}}]}}. No issues: {{"issues": []}}.
"""

DIFF_NOTE = """
WORD DIFFERENCES (computed by a program, case and punctuation ignored): words a machine reading of this page has but the rebuilt XHTML lacks: {missing}
Words in the rebuilt XHTML that no machine reading has: {extra}
The readings can be wrong too. Look up EACH of these words on the page image and report every one where the XHTML is wrong (a word dropped or added, a misreading kept or introduced). Words the rules leave out (running header, page number, text inside a chart) are not issues.
"""

FIX = ('A check of your XHTML against the page image reported these issues:\n{issues}\n'
       'Look at the image again. Fix each issue the image confirms; keep your text where the image shows the report is wrong. '
       'Reply again with the complete corrected XHTML fragment only.')


def structure_problems(xhtml: str):
    """The repair trial's gate, with class="smallcaps" on headings allowed."""
    return rt.structure_problems(re.sub(r'<(h[1-4]) class="smallcaps">', r'<\1>', xhtml))


def page_png(pdf: str, page: int, dpi: int, tmp: str) -> bytes:
    base = os.path.join(tmp, f'{os.path.basename(pdf)}-{page}-{dpi}')
    subprocess.run(['pdftoppm', '-r', str(dpi), '-gray', '-f', str(page), '-l', str(page), '-png', '-singlefile',
                    pdf, base], check=True)
    with open(base + '.png', 'rb') as fh:
        return fh.read()


def hints_for(case: dict) -> tuple[str, str]:
    parts = []
    if case['layer'] and not case.get('scanned'):
        parts += [HINT_LAYER, HINT_DOCLING]
        body = f'TEXT LAYER:\n{case["layer"]}\n\nDOCLING:\n{case["docling"]}'
    elif case['layer']:
        parts += [HINT_SCAN_LAYER, HINT_OCR, HINT_DOCLING.replace('blocks an extractor', 'blocks the OCR extractor')]
        body = f'SCANNER OCR LAYER:\n{case["layer"]}\n\nOCR / DOCLING:\n{case["docling"]}'
    else:
        parts += [HINT_OCR, HINT_DOCLING.replace('blocks an extractor', 'blocks the OCR extractor')]
        body = f'OCR / DOCLING:\n{case["docling"]}'
    if case.get('structure'):
        parts.append(HINT_STRUCTURE)
        body = (f'BOOK STRUCTURE:\n{json.dumps(case["structure"], ensure_ascii=False)}\n'
                f'THIS PAGE: {case["page_label"]}\n\n' + body)
    return '\n'.join(parts), body


def parse_issues(text: str) -> list[dict] | None:
    text = rt.clean_reply(text)
    m = re.search(r'\{.*\}', text, re.S)
    if not m:
        return None
    try:
        data = json.loads(m.group(0))
    except json.JSONDecodeError:
        return None
    issues = data.get('issues') if isinstance(data, dict) else None
    return [i for i in issues if isinstance(i, dict)] if isinstance(issues, list) else None


def call(backend, model, effort, timeout, messages, images, log):
    from src.llm import LLMRequest
    t0 = time.monotonic()
    req = LLMRequest(system='', messages=list(messages), model=model, timeout=timeout, effort=effort, images=images)
    try:
        resp = backend.complete(req, threading.Event())
    except Exception as e:  # recorded: one failed call does not stop the trial
        log.append({'model': model, 'seconds': round(time.monotonic() - t0, 1), 'error': type(e).__name__})
        return None
    log.append({'model': model, 'seconds': round(time.monotonic() - t0, 1), 'stop': resp.stop_reason,
                'tokens_in': resp.usage.input_tokens if resp.usage else None,
                'tokens_out': resp.usage.output_tokens if resp.usage else None})
    return resp.text


def reading_texts(case: dict) -> list[str]:
    """The machine readings of the page as plain text: the text layer (or scanner OCR) and Docling's text."""
    out = [re.sub(r'\| [^|:]+: ', '', re.sub(r'^\S+ \S+ \S+ ', '', ln)) for ln in case['layer'].split('\n')] if case['layer'] else []
    texts = ['\n'.join(out)] if out else []
    blocks, _ = pb.parse_html(case['docling'])
    texts.append('\n'.join(b['text'] for b in blocks))
    return texts


def word_diff(case: dict, xhtml: str) -> tuple[list[str], list[str]]:
    """Words a reading has more often than the rebuild, and rebuild words no reading has."""
    blocks, _ = pb.parse_html(xhtml)
    out = pb.words('\n'.join(b['text'] for b in blocks))
    readings = [pb.words(t) for t in reading_texts(case)]
    union = collections.Counter()
    missing = collections.Counter()
    for r in readings:
        union |= r
        missing |= (r - out)
    extra = out - union
    return sorted(missing.elements()), sorted(extra.elements())


def check_call(backend, args, case, xhtml, log):
    from src.llm import Image, Message
    legend, body = hints_for(case)
    prompt = CHECK.format(hints=legend) + f'\n{body}\n\nREBUILT XHTML:\n{xhtml}\n'
    if args.diff_list:
        missing, extra = word_diff(case, xhtml)
        prompt += DIFF_NOTE.format(missing=' '.join(missing) or '(none)', extra=' '.join(extra) or '(none)')
    reply = call(backend, args.check_model, args.check_effort, args.timeout, [Message('user', prompt)],
                 [Image(case['png'], 'image/png')], log)
    if reply is None:
        return None, None
    return parse_issues(reply), reply


# ---------------------------------------------------------------- planting

def plant(xhtml: str, seed: str) -> tuple[str, list[dict]]:
    """Up to four errors in the text of `xhtml`; returns the new XHTML and what was planted."""
    rnd = random.Random(seed)
    planted = []
    paras = [m for m in re.finditer(r'<p>(.*?)</p>', xhtml, re.S)]
    words = [(m.start(1) + w.start(), w.group(0)) for m in paras for w in re.finditer(r'\b[a-z]{7,}\b', m.group(1))]
    out = xhtml
    edits = []  # (start, end, new)
    if words:
        pos, w = rnd.choice(words)
        i = rnd.randrange(1, len(w) - 2)
        new = w[:i] + w[i + 1] + w[i] + w[i + 2:]
        edits.append((pos, pos + len(w), new))
        planted.append({'kind': 'swap', 'mark': new.lower()})
    nums = [(m.start(), m.group(0)) for m in re.finditer(r'(?<![\w.])\d{2,}(?:\.\d+)?(?![\w])', out)
            if not any(m.start() < e and m.end() > s for s, e, _ in edits)
            and '<' not in out[max(0, m.start() - 1):m.start()]]
    if nums:
        pos, n = rnd.choice(nums)
        k = rnd.randrange(len(n))
        while not n[k].isdigit():
            k = (k + 1) % len(n)
        d = str((int(n[k]) + rnd.randrange(1, 9)) % 10)
        new = n[:k] + d + n[k + 1:]
        edits.append((pos, pos + len(n), new))
        planted.append({'kind': 'digit', 'mark': new})
    long_p = sorted((m for m in paras if not any(m.start() < e and m.end() > s for s, e, _ in edits)),
                    key=lambda m: -len(m.group(1)))
    if long_p:
        m = long_p[0]
        sents = [s for s in re.finditer(r'(?<=[.!?] )[A-Z][^<]{30,}?[.!?](?= )', m.group(1))]
        if sents:
            s = rnd.choice(sents)
            a, b = m.start(1) + s.start(), m.start(1) + s.end() + 1
            edits.append((a, b, ''))
            planted.append({'kind': 'drop', 'mark': [w.lower() for w in re.findall(r'[A-Za-z]{4,}', s.group(0))]})
    pres = [m for m in re.finditer(r'<pre>(.*?)</pre>', out, re.S)]
    idents = [(m.start(1) + t.start(), t.group(0)) for m in pres for t in re.finditer(r'\b[a-z][a-z_]{3,}\b', m.group(1))
              if not any(m.start(1) + t.start() < e and m.start(1) + t.end() > s for s, e, _ in edits)]
    if idents:
        pos, t = rnd.choice(idents)
        k = rnd.randrange(len(t))
        while not t[k].isalpha():
            k = (k + 1) % len(t)
        new = t[:k] + t[k].upper() + t[k + 1:]
        edits.append((pos, pos + len(t), new))
        planted.append({'kind': 'code_case', 'mark': new})
    for s, e, new in sorted(edits, reverse=True):
        out = out[:s] + new + out[e:]
    return out, planted


SHORT = ('not', 'no', 'never', 'only', 'all', 'more')


def plant_subtle(xhtml: str, seed: str) -> tuple[str, list[dict]]:
    """Up to five small errors in prose text: a punctuation mark, the case of a
    word, a look-alike letter pair, a short meaning word dropped, a digit."""
    rnd = random.Random(seed + 'subtle')
    planted, edits = [], []
    spans = [(m.start(1), m.group(1)) for m in re.finditer(r'<(?:p|li|td)>(.*?)</(?:p|li|td)>', xhtml, re.S)]

    def free(a, b):
        return not any(a < e and b > s for s, e, _ in edits)

    def pick(pattern, flags=0):
        found = [(base + m.start(), m) for base, text in spans for m in re.finditer(pattern, text, flags)
                 if free(base + m.start(), base + m.end())]
        return rnd.choice(found) if found else (None, None)

    pos, m = pick(r'([a-z]{3,}),( [a-z]{3,})')
    if m:
        edits.append((pos, pos + len(m.group(0)), m.group(1) + m.group(2)))
        planted.append({'kind': 'comma_dropped', 'mark': m.group(1).lower()})
    pos, m = pick(r'(?<=[a-z] )([a-z]{5,})(?= [a-z])')
    if m:
        w = m.group(1)
        edits.append((pos, pos + len(w), w[0].upper() + w[1:]))
        planted.append({'kind': 'case', 'mark': w[0].upper() + w[1:]})
    pos, m = pick(r'\b[a-z]*m[a-z]*\b')
    if m and len(m.group(0)) >= 4:
        w = m.group(0)
        new = w.replace('m', 'rn', 1)
        edits.append((pos, pos + len(w), new))
        planted.append({'kind': 'lookalike', 'mark': new.lower()})
    pos, m = pick(r'\b(' + '|'.join(SHORT) + r') ')
    if m:
        edits.append((pos, pos + len(m.group(0)), ''))
        after = re.findall(r'[A-Za-z]{3,}', xhtml[pos + len(m.group(0)):pos + len(m.group(0)) + 40])[:2]
        planted.append({'kind': 'short_word_dropped', 'mark': m.group(1).lower(), 'context': [a.lower() for a in after]})
    pos, m = pick(r'(?<![\w.,])\d{2,}(?![\w])')
    if m:
        n = m.group(0)
        k = rnd.randrange(len(n))
        new = n[:k] + str((int(n[k]) + rnd.randrange(1, 9)) % 10) + n[k + 1:]
        edits.append((pos, pos + len(n), new))
        planted.append({'kind': 'digit', 'mark': new})
    out = xhtml
    for a, b, new in sorted(edits, reverse=True):
        out = out[:a] + new + out[b:]
    return out, planted


def caught(planted: list[dict], issues: list[dict]) -> tuple[list[bool], int]:
    texts = [' '.join(str(i.get(k, '')) for k in ('found', 'expected', 'where')) for i in issues]
    used = set()
    hits = []
    for p in planted:
        hit = False
        for n, t in enumerate(texts):
            low = t.lower()
            if p['kind'] == 'short_word_dropped':
                ok = p['mark'] in low.split() and any(c in low for c in p.get('context', [])) or \
                    re.search(r'\b' + p['mark'] + r'\b', str(issues[n].get('expected', '')).lower()) is not None
            elif p['kind'] in ('comma_dropped', 'lookalike'):
                ok = p['mark'] in low
            elif p['kind'] == 'case':
                ok = p['mark'] in t
            elif p['kind'] == 'drop':
                ok = sum(w in t.lower() for w in p['mark']) >= 3
            elif p['kind'] == 'code_case':
                ok = p['mark'] in str(issues[n].get('found', '')) or p['mark'] in t
            else:
                ok = p['mark'] in t.lower() if p['kind'] == 'swap' else p['mark'] in t
            if ok:
                hit = True
                used.add(n)
        hits.append(hit)
    return hits, len(issues) - len(used)


# ---------------------------------------------------------------- one page

def run_case(case: dict, args, backend) -> dict:
    from src.llm import Image, Message
    log, result = [], {}
    legend, body = hints_for(case)
    images = [Image(case['png'], 'image/png')]
    messages = [Message('user', REBUILD.format(hints=legend) + f'\n{body}\n')]
    reply = None
    for attempt in (1, 2):
        reply = call(backend, args.rebuild_model, args.rebuild_effort, args.timeout, messages, images, log)
        if reply is None:
            break
        problems, _ = structure_problems(rt.clean_reply(reply))
        if not problems or attempt == 2:
            break
        messages += [Message('assistant', reply), Message('user', 'Your reply has these problems:\n- '
                                                          + '\n- '.join(problems) + '\nReply again with the XHTML fragment only.')]
    if reply is None:
        return {'calls': log, 'failed': 'rebuild'}
    rebuilt = rt.clean_reply(reply)
    result['rebuild'] = rt.score_output(case['ref'], rebuilt)
    result['rebuild_retried'] = len(log) > 1
    issues, check_reply = check_call(backend, args, case, rebuilt, log)
    result['check_issues'] = None if issues is None else len(issues)
    result['check_kinds'] = None if issues is None else dict(sorted(
        __import__('collections').Counter(str(i.get('kind')) for i in issues).items()))
    final = rebuilt
    if issues:
        messages += [Message('assistant', reply),
                     Message('user', FIX.format(issues=json.dumps(issues, ensure_ascii=False, indent=0)))]
        fixed = call(backend, args.rebuild_model, args.rebuild_effort, args.timeout, messages, images, log)
        if fixed is not None and not structure_problems(rt.clean_reply(fixed))[0]:
            final = rt.clean_reply(fixed)
            result['fixed'] = True
        else:
            result['fixed'] = False
    result['final'] = rt.score_output(case['ref'], final)
    saved = {'rebuilt': rebuilt, 'check': check_reply, 'final': final}
    if case['plant']:
        bad, planted = (plant_subtle if args.plant == 'subtle' else plant)(final, case['key'])
        p_issues, p_reply = check_call(backend, args, case, bad, log)
        saved.update(planted_xhtml=bad, planted=planted, planted_check=p_reply)
        if p_issues is not None:
            hits, other = caught(planted, p_issues)
            result['planted'] = {'kinds': [p['kind'] for p in planted], 'caught': hits, 'other_issues': other}
        else:
            result['planted'] = {'kinds': [p['kind'] for p in planted], 'caught': None}
    result['calls'] = log
    if args.out:
        with open(os.path.join(args.out, case['key'] + '.json'), 'w') as fh:
            json.dump(saved, fh, ensure_ascii=False, indent=1)
    return result


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('--doc', action='append', required=True, metavar='NAME=PDF,TESTSET,DOCLING_JSON[,TRUTH_PDF]')
    ap.add_argument('--page', action='append', required=True, metavar='NAME:N')
    ap.add_argument('--rebuild-model', default='claude-opus-5.5')
    ap.add_argument('--rebuild-effort', default='high')
    ap.add_argument('--check-model', default='gpt-6.2-sol')
    ap.add_argument('--check-effort', default='high')
    ap.add_argument('--dpi', type=int, default=200)
    ap.add_argument('--timeout', type=float, default=900)
    ap.add_argument('--workers', type=int, default=6)
    ap.add_argument('--plant-all', action='store_true')
    ap.add_argument('--diff-list', action='store_true', help='give the check call the word differences against the readings')
    ap.add_argument('--plant', choices=['obvious', 'subtle'], default='obvious')
    ap.add_argument('--structure', help='BOOK STRUCTURE JSON from pdf_book_structure.py: {"entries": [...], "offset": N}')
    ap.add_argument('--out')
    ap.add_argument('--json')
    args = ap.parse_args(argv)
    docs = {}
    for spec in args.doc:
        name, _, paths = spec.partition('=')
        parts = paths.split(',')
        docs[name] = {'pdf': parts[0], 'testset': json.load(open(parts[1])), 'docling': json.load(open(parts[2])),
                      'truth': parts[3] if len(parts) > 3 else None}
    if args.out:
        os.makedirs(args.out, exist_ok=True)
    tmp = tempfile.mkdtemp(prefix='rebuild-')
    structure = json.load(open(args.structure)) if args.structure else None
    cases, pages = [], {}
    for spec in args.page:
        name, _, n = spec.partition(':')
        d, n = docs[name], int(n)
        ref = rt.page_reference(d['truth'] or d['pdf'], n, d['testset'], tmp)
        page = pymupdf.open(d['pdf'])[n - 1]
        layer = rt.text_layer(page) if page.get_text().strip() else ''
        dl = rt.docling_page_html(d['docling'], n)
        pages[spec] = {'ref_words': sum(ref['words'].values()), 'text_layer': bool(layer),
                       'truth_from_other_pdf': bool(d['truth']), 'docling': rt.score_output(ref, dl)}
        src_page = (d['testset'].get('order') or [None] * n)[n - 1]
        label = None
        if structure and src_page:
            printed = src_page - structure['offset']
            label = f'PDF page {src_page} of the book, printed page {printed if printed > 0 else "(front matter)"}'
        cases.append({'key': f'{name}{n}', 'page': spec, 'ref': ref, 'layer': layer, 'docling': dl,
                      'scanned': bool(d['testset'].get('scanned')), 'structure': structure and structure['entries'],
                      'page_label': label,
                      'png': page_png(d['pdf'], n, args.dpi, tmp),
                      'plant': args.plant_all or (bool(layer) and not d['truth'])})
    from src.llm.copilot_sdk import CopilotSDK
    backend = CopilotSDK()
    before = rt.session_counts()
    results = {}
    with concurrent.futures.ThreadPoolExecutor(args.workers) as pool:
        futs = {pool.submit(run_case, c, args, backend): c for c in cases}
        for fut in concurrent.futures.as_completed(futs):
            c = futs[fut]
            results[c['page']] = fut.result()
            print(f'done {c["key"]}', file=sys.stderr)
    time.sleep(2)
    report = {'settings': {k: getattr(args, k) for k in ('rebuild_model', 'rebuild_effort', 'check_model',
                                                         'check_effort', 'dpi', 'plant', 'structure', 'diff_list')},
              'pages': pages, 'results': dict(sorted(results.items())),
              'sessions_before': before, 'sessions_after': rt.session_counts()}
    print(json.dumps(report, indent=1))
    if args.json:
        with open(args.json, 'w') as fh:
            json.dump(report, fh, indent=1)
    return 0


if __name__ == '__main__':
    sys.exit(main())
