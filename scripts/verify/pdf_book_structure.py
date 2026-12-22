#!/usr/bin/env python3
"""PDF input spike: the heading structure of a whole book, decided once,
before any page is rebuilt.

Source, in this order:
  1. the PDF outline (bookmarks), when it has one: no model call;
  2. else the contents pages (`--toc-pages FIRST-LAST`): their images (and the
     text layer of those pages as a hint marked "may be wrong" on a scan) go to
     a rebuild model, which returns JSON entries {level, label, title, page}
     (level 1 part, 2 chapter, 3 section, 4 subsection; page as printed);
     a model of another vendor checks the JSON against the images; one fix
     call when it reports issues (same pattern as pdf_rebuild_verify.py).
Then the offset between printed page numbers and PDF pages: for every entry
with an arabic page number, the PDF pages within 40 of it whose text (the
text layer) starts with the entry's title words; the most common difference
wins (`offset` = PDF page - printed page).

Makes REAL model calls through the Copilot SDK when there is no outline. Writes
the structure to `--out` (it holds the book's headings: scratch only, never
commit); prints numbers only.

Usage:
    PYTHONPATH=<checkout with images> python3 scripts/verify/pdf_book_structure.py BOOK.pdf \\
        --toc-pages 7-10 --out STRUCTURE.json
"""

from __future__ import annotations

import argparse
import collections
import json
import os
import re
import sys
import tempfile
import threading

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pdf_rebuild_verify as rv  # noqa: E402
import pdf_repair_trial as rt  # noqa: E402
import pymupdf  # noqa: E402

BUILD = """These images are the contents pages of a book. Write the book's heading structure as JSON:
{"entries": [{"level": 1, "label": "Part I", "title": "...", "page": "45"}, ...]}
- One entry per line of the contents, in order. level: 1 part, 2 chapter (or a front/back matter item such as Foreword, Preface, Index), 3 section, 4 subsection: decide from the layout of the contents (indentation, type size, numbering).
- label: the number or label printed with the title ("Part I", "1", "Chapter 3", "Appendix A"), "" if none. title: exactly as printed (no corrections). page: the page number as printed (roman or arabic), "" if none.
- The text below is a machine reading of the same pages; it may be wrong: the images decide.
Reply with the JSON only.
"""
CHECK = """These images are the contents pages of a book. Below is a JSON heading structure made from them.
Compare it with the images entry by entry and list every difference: a missing or extra entry, a wrong title (any character), label, page number, level (1 part, 2 chapter or front/back matter item, 3 section, 4 subsection, judged from indentation, type size and numbering) or order.
Reply with JSON only: {"issues": [{"kind": "missing|extra|title|label|page|level|order", "found": "...", "expected": "...", "where": "..."}]}. No issues: {"issues": []}.
"""
FIX = ('A check against the images reported these issues:\n{issues}\nLook at the images again, fix what they confirm, '
       'keep the rest. Reply with the complete corrected JSON only.')


def outline_structure(doc) -> list[dict]:
    return [{'level': lvl, 'label': '', 'title': title, 'page': '', 'pdf_page': page}
            for lvl, title, page in doc.get_toc(simple=True)]


def parse_entries(text: str) -> list[dict] | None:
    text = rt.clean_reply(text)
    m = re.search(r'\{.*\}', text, re.S)
    try:
        data = json.loads(m.group(0)) if m else None
    except json.JSONDecodeError:
        return None
    entries = data.get('entries') if isinstance(data, dict) else None
    return entries if isinstance(entries, list) else None


def find_offset(doc, entries: list[dict]) -> tuple[int | None, dict]:
    diffs = collections.Counter()
    for e in entries:
        if not str(e.get('page', '')).isdigit():
            continue
        printed = int(e['page'])
        words = re.findall(r'[a-z]{3,}', e.get('title', '').lower())[:3]
        if len(words) < 2:
            continue
        for p in range(max(1, printed - 5), min(doc.page_count, printed + 40) + 1):
            head = ' '.join(doc[p - 1].get_text().lower().split()[:40])
            if all(w in head for w in words):
                diffs[p - printed] += 1
    return (diffs.most_common(1)[0][0] if diffs else None), dict(diffs.most_common(5))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('pdf')
    ap.add_argument('--toc-pages', help='FIRST-LAST (PDF pages) when the PDF has no outline')
    ap.add_argument('--build-model', default='claude-opus-5.5')
    ap.add_argument('--check-model', default='gpt-6.2-sol')
    ap.add_argument('--effort', default='high')
    ap.add_argument('--dpi', type=int, default=200)
    ap.add_argument('--timeout', type=float, default=900)
    ap.add_argument('--out', required=True)
    args = ap.parse_args(argv)
    doc = pymupdf.open(args.pdf)
    report = {}
    entries = outline_structure(doc)
    if entries:
        report['source'] = 'outline'
        offset, votes = None, {}
    else:
        from src.llm import Image, Message
        from src.llm.copilot_sdk import CopilotSDK
        if not args.toc_pages:
            ap.error('no outline: give --toc-pages')
        first, last = map(int, args.toc_pages.split('-'))
        tmp = tempfile.mkdtemp(prefix='structure-')
        images = [Image(rv.page_png(args.pdf, p, args.dpi, tmp), 'image/png') for p in range(first, last + 1)]
        layer = '\n\n'.join(doc[p - 1].get_text() for p in range(first, last + 1))
        backend = CopilotSDK()
        before = rt.session_counts()
        log = []
        messages = [Message('user', BUILD + f'\nMACHINE READING:\n{layer}\n')]
        reply = rv.call(backend, args.build_model, args.effort, args.timeout, messages, images, log)
        entries = parse_entries(reply or '')
        built = len(entries or [])
        check_reply = rv.call(backend, args.check_model, args.effort, args.timeout,
                              [Message('user', CHECK + '\n' + json.dumps({'entries': entries}, ensure_ascii=False))],
                              images, log)
        issues = rv.parse_issues(check_reply or '') or []
        if issues:
            messages += [Message('assistant', reply), Message('user', FIX.format(
                issues=json.dumps(issues, ensure_ascii=False, indent=0)))]
            fixed = parse_entries(rv.call(backend, args.build_model, args.effort, args.timeout, messages, images, log) or '')
            if fixed:
                entries = fixed
        report.update(source='contents pages', toc_pages=[first, last], entries_built=built,
                      check_issues=len(issues), check_kinds=dict(collections.Counter(str(i.get('kind')) for i in issues)),
                      calls=log, sessions_before=before, sessions_after=rt.session_counts())
        offset, votes = find_offset(doc, entries or [])
        with open(args.out + '.check.json', 'w') as fh:
            json.dump({'issues': issues}, fh, ensure_ascii=False, indent=1)
    levels = collections.Counter(e.get('level') for e in entries or [])
    report.update(entries=len(entries or []), levels=dict(sorted(levels.items())), offset=offset, offset_votes=votes)
    with open(args.out, 'w') as fh:
        json.dump({'entries': entries, 'offset': offset}, fh, ensure_ascii=False, indent=1)
    print(json.dumps(report, indent=1))
    return 0


if __name__ == '__main__':
    sys.exit(main())
