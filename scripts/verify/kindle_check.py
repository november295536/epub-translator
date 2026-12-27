#!/usr/bin/env python3
"""Kindle check: what kept a book from being resized on Kindle, looked for in EPUBs.

Reads any EPUB (an export of this application or not) and reports the five
causes found so far with Kindle Previewer 4, each isolated by converting the
same book with only that thing changed:

- no_language: the package names no language (`dc:language` missing or
  empty). Previewer refuses the book (E23005).
- svg_stretched: an <svg> with preserveAspectRatio="none" (calibre writes
  such cover pages). Fix: "xMidYMid meet".
- ops_switch: an <ops:switch> element (EPUB 2/3.0, since removed). Fix: keep
  only the content of its <ops:default>.
- long_text_combine: more than MAX_COMBINED characters set in the space of
  one by a `text-combine` style (tate-chu-yoko, meant for "12" or "!?").
  Fix: take the class or style off that text.
- table_caption: a table with a <caption> in a book whose first language is
  zh-TW or zh-Hant (not zh, zh-CN, ja or en). Fix: put the caption's content in
  front of the table.

With one of the last four the book converts, but with "Enhanced Typesetting:
Not Supported": the reader cannot change its font or layout. svg_stretched does
not do this in every book (three calibre covers converted well with it; the
same page with another picture did not); when it does was not found out.

The exporter repairs all but long_text_combine; scripts/kindle/repair.py repairs
all five in any EPUB.

This is a list of known causes, not a proof: a book that passes can still be
refused for another reason. The full test is Kindle Previewer on the whole
book (scripts/kindle/previewer.py), and in the end the delivery
itself. Approximations: a style is matched by the class names in the last part
of its selector, in every stylesheet of the book, linked by the page or not.

It prints file names inside the EPUB and counts, never text of the book. With
--anonymize: book-N labels and counts only. The files are only read.

Usage:
    python3 scripts/verify/kindle_check.py [--anonymize] EPUB [EPUB ...]

Exit code: 0 when nothing was found, 1 when a book has a finding, 2 when a
file cannot be read as an EPUB.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from collections import Counter

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
# At index 0, ahead of everything (see phase2_roundtrip.py)
sys.path.insert(0, ROOT)

from lxml import etree  # noqa: E402

from src.epub.blocks import localname  # noqa: E402
from src.epub.extractor import (  # noqa: E402
    XHTML_MEDIA_TYPE, EPUBError, open_archive, package_path, parse_xml, read_member,
    read_package,
)

DC_LANGUAGE = '{http://purl.org/dc/elements/1.1/}language'
OPS_SWITCH = '{http://www.idpf.org/2007/ops}switch'
CAPTION = '{http://www.w3.org/1999/xhtml}caption'
SVG = '{http://www.w3.org/2000/svg}svg'
# 2 characters convert well and 16 do not; between them nothing was measured.
MAX_COMBINED = 4

RULE = re.compile(r'([^{}]*)\{([^{}]*)\}')
# `digits N` is left out: it combines only runs of up to N digits.
COMBINE = re.compile(r'text-combine(?:-upright|-horizontal)?\s*:\s*(?:all|horizontal)\b', re.I)


def combining_classes(css: str) -> set:
    """Class names whose elements a stylesheet sets in the space of one character."""
    out = set()
    for selectors, body in RULE.findall(re.sub(r'(?s)/\*.*?\*/', '', css)):
        if COMBINE.search(body):
            for selector in selectors.split(','):
                last = re.split(r'[\s>+~]+', selector.strip())[-1]
                out.update(re.findall(r'\.([\w-]+)', last))
    return out


def combines_long_text(e, classes: set) -> bool:
    """True when `e` sets more than MAX_COMBINED characters in the space of one."""
    return (bool(classes.intersection((e.get('class') or '').split())
                 or COMBINE.search(e.get('style') or ''))
            and len(''.join(''.join(e.itertext()).split())) > MAX_COMBINED)


def page_findings(root, classes: set, traditional: bool = False) -> Counter:
    """Finding codes of one parsed page, with how often each occurs."""
    found = Counter()
    for e in root.iter(etree.Element):
        if e.tag == SVG and (e.get('preserveAspectRatio') or '').split()[:1] == ['none']:
            found['svg_stretched'] += 1
        elif e.tag == OPS_SWITCH:
            found['ops_switch'] += 1
        elif e.tag == CAPTION and traditional:
            found['table_caption'] += 1
        if combines_long_text(e, classes):
            found['long_text_combine'] += 1
    return found


def languages(opf) -> list:
    """The languages the package names, in order."""
    return [v for e in opf.iter(DC_LANGUAGE) if (v := (e.text or '').strip())]


def is_traditional(opf) -> bool:
    """True when the book's first language is Traditional Chinese."""
    return any(v.lower().startswith(('zh-tw', 'zh-hant')) for v in languages(opf)[:1])


def read_pages(archive, manifest: dict) -> tuple:
    """(pages, classes, unreadable): member -> root of every page that is
    well-formed XML, the combining classes of every stylesheet of the book,
    and the members of the pages that could not be parsed."""
    names = set(archive.namelist())
    classes, pages, unreadable = set(), {}, []
    for member, media_type, _ in manifest.values():
        if member not in names:
            continue
        if media_type == 'text/css':
            classes |= combining_classes(read_member(archive, member).decode('utf-8', 'replace'))
        elif media_type == XHTML_MEDIA_TYPE:
            try:
                pages[member] = parse_xml(read_member(archive, member))
            except etree.XMLSyntaxError:
                unreadable.append(member)
    for root in pages.values():
        for e in root.iter(etree.Element):
            if localname(e) == 'style':
                classes |= combining_classes(e.text or '')
    return pages, classes, unreadable


def findings(path: str) -> list:
    """(code, member, count) of everything found in the EPUB; a page that is
    not well-formed XML is reported as `unreadable_page`, since it was not
    checked. Raises EPUBError when the file is no readable EPUB."""
    with open_archive(path) as archive:
        opf, manifest, _ = read_package(archive)
        pages, classes, unreadable = read_pages(archive, manifest)
        out = [('unreadable_page', member, 1) for member in unreadable]
        if not languages(opf):
            out.append(('no_language', package_path(archive), 1))
        for member, root in pages.items():
            out += [(code, member, n)
                    for code, n in page_findings(root, classes, is_traditional(opf)).items()]
    return sorted(out)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('epubs', nargs='+', metavar='EPUB')
    parser.add_argument('--anonymize', action='store_true',
                        help='Print book-N labels and counts; omit all file names')
    args = parser.parse_args(argv)
    status = 0
    for index, path in enumerate(args.epubs, 1):
        label = f'book-{index}' if args.anonymize else path
        try:
            found = findings(path)
        except EPUBError as e:
            print(f'ERROR {label}: not a readable EPUB'
                  + ('' if args.anonymize else f' ({e})'))
            status = 2
            continue
        if not found:
            print(f'PASS {label}: none of the known causes')
            continue
        status = max(status, 1)
        totals = Counter()
        for code, _, n in found:
            totals[code] += n
        print(f'FAIL {label}: ' + ', '.join(f'{c} {n}' for c, n in sorted(totals.items())))
        if not args.anonymize:
            for code, member, n in found:
                print(f'  {code} {n}: {member}')
    return status


if __name__ == '__main__':
    sys.exit(main())
