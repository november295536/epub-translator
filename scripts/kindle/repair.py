#!/usr/bin/env python3
"""Kindle repair: a corrected copy of an EPUB that cannot be resized on Kindle.

Repairs the causes scripts/verify/kindle_check.py looks for, in any EPUB, with
the exporter's own repairs (`_make_resizable` in src/epub/exporter.py):

- no_language: `--language` is written as the book's language. It is never
  guessed: without the option such a book is refused (exit 2).
- svg_stretched: the picture keeps its proportions ("xMidYMid meet").
- ops_switch: replaced by the content of its <ops:default>; left without one.
- table_caption (zh-TW / zh-Hant): the caption moves in front of its table.
- long_text_combine: the class or style that sets the text in the space of one
  character is taken off that text. Anything else that class did (a font, a
  size) goes with it.

The book itself is never written; every member that needs no repair keeps its
bytes. A page that is no well-formed XML, or has a DOCTYPE with an internal
subset, is left as it is. The copy is checked again at the end. That check knows
the known causes only: confirm with scripts/kindle/previewer.py convert.

Usage:
    python3 scripts/kindle/repair.py EPUB [-o OUT.epub] [--language LANG] [--force]

OUT defaults to `<name>-kindle.epub` beside the book; an existing file is
refused without --force. Prints file names inside the EPUB and counts, never
text of the book.

Exit code: 0 repaired, or nothing to repair (no file written); 1 a finding is
left, in the copy or in a book none of whose findings could be repaired; 2 an
error, nothing written.
"""

from __future__ import annotations

import argparse
import os
import re
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
sys.path.insert(0, ROOT)

from lxml import etree  # noqa: E402

from scripts.verify import kindle_check  # noqa: E402
from src.epub import exporter  # noqa: E402
from src.epub.extractor import (  # noqa: E402
    EPUBError, open_archive, package_path, read_member, read_package,
)

COMBINE_DECLARATION = re.compile(
    r'(?:^|(?<=;))\s*(?:-[a-z]+-)*text-combine(?:-upright|-horizontal)?\s*:[^;]*(?:;|$)', re.I)


class RepairError(Exception):
    """The book cannot be repaired (nothing was written)."""


def uncombine(root, classes: set) -> bool:
    """Take the combining classes and declarations off every element whose
    text is too long for them; True when something changed."""
    changed = False
    for e in root.iter(etree.Element):
        if not kindle_check.combines_long_text(e, classes):
            continue
        for name, value in (
                ('class', ' '.join(c for c in (e.get('class') or '').split() if c not in classes)),
                ('style', COMBINE_DECLARATION.sub('', e.get('style') or '').strip())):
            if value:
                e.set(name, value)
            else:
                e.attrib.pop(name, None)
        changed = True
    return changed


def repair(source: str, output: str, language: str | None = None) -> list:
    """Write the repaired copy; returns the members changed ([]: nothing to
    repair, nothing written). Raises RepairError or EPUBError."""
    if os.path.exists(output) and os.path.samefile(source, output):
        raise RepairError('the output is the book itself')
    with open_archive(source) as archive:
        opf_path = package_path(archive)
        opf, manifest, _ = read_package(archive)
        package = etree.tostring(opf)
        if not kindle_check.languages(opf):
            if not language:
                raise RepairError('the package names no language: give it with --language '
                                  '(zh-TW, zh-CN, ja, en, ...)')
            exporter._set_language(opf, language)
        chinese = kindle_check.is_traditional(opf)
        pages, classes, _ = kindle_check.read_pages(archive, manifest)
        ids = {member: item_id for item_id, (member, _, _) in manifest.items()}
        replaced = {}
        for member, root in pages.items():
            if exporter.has_internal_subset(root, read_member(archive, member)):
                continue
            resizable = exporter._make_resizable(root, chinese)
            if uncombine(root, classes) or resizable:
                replaced[member] = exporter._serialize(root)
                if next(root.iter(exporter.OPS_SWITCH), None) is None:
                    exporter._drop_switch_property(opf, ids[member])
        if etree.tostring(opf) != package:
            if exporter.has_internal_subset(opf, read_member(archive, opf_path)):
                raise RepairError('the package has a DOCTYPE with an internal subset, '
                                  'which cannot be written back')
            replaced[opf_path] = exporter._serialize(opf)
        if replaced:
            try:
                exporter._write_archive(archive, output, replaced, None)
            except (exporter.ExportError, OSError) as e:
                raise RepairError(f'cannot write the copy: {e}') from e
    return sorted(replaced)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('epub', metavar='EPUB')
    parser.add_argument('-o', '--output', help='default: <name>-kindle.epub beside the book')
    parser.add_argument('--language', help='language of a book that names none; else not used')
    parser.add_argument('--force', action='store_true', help='replace an existing output file')
    args = parser.parse_args(argv)
    output = args.output or os.path.splitext(args.epub)[0] + '-kindle.epub'
    if os.path.exists(output) and not args.force:
        print(f'ERROR {output} exists (--force replaces it)')
        return 2
    try:
        found = kindle_check.findings(args.epub)
        changed = repair(args.epub, output, args.language)
    except (RepairError, EPUBError) as e:
        print(f'ERROR {args.epub}: {e}')
        return 2
    for code, member, n in found:
        print(f'found {code} {n}: {member}')
    if not changed:
        print('Nothing written: ' + ('no finding could be repaired' if found
                                     else 'none of the known causes'))
        return 1 if found else 0
    for member in changed:
        print(f'changed {member}')
    print(f'Written: {output}')
    left = kindle_check.findings(output)
    for code, member, n in left:
        print(f'STILL THERE {code} {n}: {member}')
    return 1 if left else 0


if __name__ == '__main__':
    sys.exit(main())
