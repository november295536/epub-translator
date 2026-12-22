"""Step 3, structure → structure.json: the book's headings, decided once,
before any page (plan/05-pdf2epub.md section 3.3; prototype:
scripts/verify/pdf_book_structure.py).

Source: contents pages the user gave; else the PDF outline (no call); else
the contents pages found in the text, or by the rebuild model from the first
pages' images (a request that gives no usable reply stops the step) →
rebuild model → JSON, checked by the check model, fixed once; else
`inferred` (no entries: each page decides its heading levels)."""

from __future__ import annotations

import collections
import json
import re

from src.llm import Image, Message
from src.pdf.calls import Caller
from src.pdf.extract import render_png
from src.pdf.probe import MUPDF_LOCK, serialized

STRUCTURE_VERSION = 1
# Contents pages are looked for among the first this many pages
TOC_SEARCH_PAGES = 30
TOC_FIND_DPI = 50

FIND = """These images are the first {count} pages of a book: image 1 is PDF page 1, image 2 PDF page 2, and so on.
Which PDF pages are the book's table of contents (the list of parts, chapters and sections with their page numbers)?
Reply with JSON only: {{"pages": [7, 8]}}. No contents pages: {{"pages": []}}.
"""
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

_CONTENTS_HEADING = re.compile(r'^\s*(table of\s+)?contents(\s+at a glance)?\s*$|^\s*brief contents\s*$', re.I)
_NUMBERED_LINE = re.compile(r'[A-Za-z].*?(\d{1,4}|\b[ivxlc]{1,7})\s*$', re.I)


class StructureError(Exception):
    """No usable structure from the contents pages."""


def json_object(text: str):
    """The first JSON object in a reply (code fences allowed), or None."""
    text = (text or '').strip()
    m = re.search(r'\{.*\}', text, re.S)
    if not m:
        return None
    try:
        data = json.loads(m.group(0))
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def parse_issues(text: str):
    """(issues, None) from a check reply, or (None, 'unusable_reply')."""
    data = json_object(text)
    issues = data.get('issues') if data else None
    # an issue that is not an object (a bare sentence) is a finding the
    # page would lose: the reply is unusable, so it is asked again
    if not isinstance(issues, list) or not all(isinstance(i, dict) for i in issues):
        return None, 'unusable_reply'
    return issues, None


def parse_entries(text: str):
    data = json_object(text)
    entries = data.get('entries') if data else None
    if not isinstance(entries, list) or not entries:
        return None, 'unusable_reply'
    return [e for e in entries if isinstance(e, dict)], None


@serialized
def outline_entries(doc) -> list[dict]:
    """Entries from the PDF outline. Its top level is taken as chapters
    (level 2) unless a top-level title is a part ("Part ..."): then as parts."""
    toc = doc.get_toc(simple=True)
    parts = any(lvl == 1 and re.match(r'\s*part\b', title, re.I) for lvl, title, _p in toc)
    shift = 0 if parts else 1
    entries = []
    for n, (lvl, title, page) in enumerate(toc, start=1):
        entries.append({'id': f'e{n}', 'level': min(4, lvl + shift), 'label': '', 'title': title.strip(),
                        'printed_page': '', 'pdf_page': page if page and page > 0 else None})
    return entries


def find_toc_pages(texts: list[str]) -> list[int] | None:
    """[first, last] of the contents pages found in the page texts: a page
    with a "Contents" line and at least 3 lines ending in a page number, and
    the pages after it that have at least 5 such lines (one page between two
    such pages counts too: a scan's OCR can lose a page's numbers)."""
    def numbered(text):
        return sum(1 for line in text.splitlines() if _NUMBERED_LINE.search(line))

    limit = min(TOC_SEARCH_PAGES, len(texts))
    for i in range(limit):
        lines = texts[i].splitlines()
        if any(_CONTENTS_HEADING.match(line) for line in lines[:15]) and numbered(texts[i]) >= 3:
            last = i
            while last - i < 10:
                if last + 1 < len(texts) and numbered(texts[last + 1]) >= 5:
                    last += 1
                elif last + 2 < len(texts) and numbered(texts[last + 2]) >= 5:
                    last += 2   # one page between whose reading lost its numbers
                else:
                    break
            return [i + 1, last + 1]
    return None


def find_offset(entries: list[dict], texts: list[str]) -> tuple[int | None, dict]:
    """The most common difference between an entry's PDF page (whose text
    starts with the entry's title words) and its printed page."""
    diffs: collections.Counter = collections.Counter()
    heads = [' '.join(t.lower().split()[:40]) for t in texts]
    for e in entries:
        printed = str(e.get('printed_page', ''))
        if not printed.isdigit():
            continue
        printed = int(printed)
        title_words = re.findall(r'[a-z]{3,}', e.get('title', '').lower())[:3]
        if len(title_words) < 2:
            continue
        for p in range(max(1, printed - 5), min(len(texts), printed + 40) + 1):
            if all(w in heads[p - 1] for w in title_words):
                diffs[p - printed] += 1
    return (diffs.most_common(1)[0][0] if diffs else None), dict(diffs.most_common(5))


def _normalise(raw: list[dict]) -> list[dict]:
    entries = []
    for n, e in enumerate(raw, start=1):
        try:
            level = min(4, max(1, int(e.get('level', 2))))
        except (TypeError, ValueError):
            level = 2
        entries.append({'id': f'e{n}', 'level': level, 'label': str(e.get('label') or '').strip(),
                        'title': str(e.get('title') or '').strip(),
                        'printed_page': str(e.get('page') if e.get('page') is not None
                                            else e.get('printed_page') or '').strip(),
                        'pdf_page': None})
    return entries


def build(doc, texts: list[str], work, settings: dict, caller: Caller, progress=None) -> dict:
    """The structure of the book (the dict written to structure.json).
    Contents pages the user gave win over the outline. Raises
    StructureError."""
    entries = [] if settings.get('toc_pages') else outline_entries(doc)
    if entries:
        return {'version': STRUCTURE_VERSION, 'source': 'outline', 'toc_pages': None, 'offset': None,
                'entries': entries, 'check': None, 'calls': []}
    log: list = []
    toc = settings.get('toc_pages') or find_toc_pages(texts)
    if toc is None:
        toc = _find_with_model(doc, settings, caller, log)
    if toc is None:
        return {'version': STRUCTURE_VERSION, 'source': 'inferred', 'toc_pages': None, 'offset': None,
                'entries': [], 'check': None, 'calls': log}
    first, last = toc[0], min(toc[1], doc.page_count)
    if progress:
        progress(f'目錄頁：{first}–{last}')
    images = [Image(_png(work, doc, p, settings['dpi']), 'image/png') for p in range(first, last + 1)]
    reading = '\n\n'.join(texts[p - 1] for p in range(first, last + 1))
    messages = [Message('user', BUILD + f'\nMACHINE READING:\n{reading}\n')]
    model, effort = settings['rebuild_model'], settings['rebuild_effort']
    built = caller.call(kind='structure', segment=None, model=model, effort=effort, messages=messages,
                        images=images, log=log, parse=parse_entries)
    if built is None:
        raise StructureError('the contents pages gave no usable structure (see events.jsonl)')
    raw = built.value
    check_messages = [Message('user', CHECK + '\n' + json.dumps({'entries': raw}, ensure_ascii=False))]
    checked = caller.call(kind='structure_check', segment=None, model=settings['check_model'],
                          effort=settings['check_effort'], messages=check_messages, images=images, log=log,
                          parse=parse_issues)
    issues = checked.value if checked else None
    fixed = False
    if issues:
        messages += [Message('assistant', built.text),
                     Message('user', FIX.format(issues=json.dumps(issues, ensure_ascii=False, indent=0)))]
        reply = caller.call(kind='structure_fix', segment=None, model=model, effort=effort, messages=messages,
                            images=images, log=log, parse=parse_entries)
        if reply is not None:
            raw, fixed = reply.value, True
    entries = _normalise(raw)
    offset, votes = find_offset(entries, texts)
    for e in entries:
        if offset is not None and e['printed_page'].isdigit():
            page = int(e['printed_page']) + offset
            e['pdf_page'] = page if 1 <= page <= doc.page_count else None
    return {'version': STRUCTURE_VERSION, 'source': 'contents', 'toc_pages': [first, last], 'offset': offset,
            'offset_votes': votes, 'entries': entries,
            'check': {'issues': None if issues is None else len(issues), 'fixed': fixed,
                      'issue_list': issues or []},
            'calls': log}


@serialized
def _png(work, doc, page: int, dpi: int) -> bytes:
    import os
    path = work.page_png(page)
    if os.path.exists(path):
        with open(path, 'rb') as f:
            return f.read()
    return render_png(doc[page - 1], dpi)


def _find_with_model(doc, settings: dict, caller: Caller, log: list) -> list[int] | None:
    count = min(TOC_SEARCH_PAGES, doc.page_count)
    with MUPDF_LOCK:
        images = [Image(render_png(doc[i], TOC_FIND_DPI), 'image/png') for i in range(count)]

    def parse(text):
        data = json_object(text)
        pages = data.get('pages') if data else None
        if not isinstance(pages, list) or not all(isinstance(p, int) for p in pages):
            return None, 'unusable_reply'
        return sorted(p for p in pages if 1 <= p <= count), None

    reply = caller.call(kind='structure', segment=None, model=settings['rebuild_model'],
                        effort=settings['rebuild_effort'], messages=[Message('user', FIND.format(count=count))],
                        images=images, log=log, parse=parse)
    if reply is None:
        # not "no contents": nothing is decided (or cached) without a reply
        raise StructureError('finding the contents pages gave no usable reply (see events.jsonl)')
    if not reply.value:
        return None
    return [reply.value[0], reply.value[-1]]


def page_label(structure: dict | None, page: int) -> str:
    """`PDF page N, printed page P` for the prompts."""
    offset = (structure or {}).get('offset')
    if offset is None:
        return f'PDF page {page}'
    printed = page - offset
    return f'PDF page {page}, printed page {printed if printed > 0 else "(front matter, not numbered in arabic)"}'


def prompt_entries(structure: dict | None) -> list[dict]:
    """The entries as given to the page prompts."""
    return [{'level': e['level'], 'label': e['label'], 'title': e['title'], 'printed_page': e['printed_page'],
             'pdf_page': e['pdf_page']} for e in (structure or {}).get('entries', [])]
