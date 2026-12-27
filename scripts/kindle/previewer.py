#!/usr/bin/env python3
"""Kindle Previewer 4 from the command line: does Kindle let a book be resized?

    python3 scripts/kindle/previewer.py setup
    python3 scripts/kindle/previewer.py convert EPUB [EPUB ...]
    python3 scripts/kindle/previewer.py bisect EPUB [--keep DIR]
    python3 scripts/kindle/previewer.py clean

convert: the full test. A book passes only with "Enhanced Typesetting:
Supported"; "Not Supported" means a fixed layout, font and size included.
bisect: finds the pages at fault in a book that converts as Not Supported, by
converting ever smaller parts of its spine. --keep saves each such page as a
small book, to try changes on quickly.
setup: unpacks the program from Amazon's package (Homebrew's download cache,
downloaded with `brew fetch` when it is not there, about 470 MB) into CACHE,
without installing it; needs no administrator rights. convert and bisect do not
start it by themselves. A program in /Applications, or named by the environment
variable KINDLE_PREVIEWER, is used first.
clean: deletes the unpacked program (Homebrew's download stays).

macOS only. Previewer takes much memory and CPU: conversions run one at a time,
also between several runs of this script (a lock file), and each waits until
MIN_FREE_PERCENT of the memory is free. A book takes about 0.5 to 4 minutes.
Books are only read; what Previewer writes goes to a temporary directory.

Exit code: 0 every book Supported (bisect: also when the whole book is), 1 a
book is Not Supported or was refused, 2 no answer (program missing, too little
memory, time out, no result).
"""

from __future__ import annotations

import argparse
import contextlib
import csv
import fcntl
import os
import posixpath
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import zipfile
from urllib.parse import quote

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
sys.path.insert(0, ROOT)

from lxml import etree  # noqa: E402

from src.epub import exporter  # noqa: E402
from src.epub.blocks import localname  # noqa: E402
from src.epub.extractor import (  # noqa: E402
    EPUBError, open_archive, package_path, parse_xml, read_member, read_package,
)

CACHE = os.path.expanduser('~/Library/Caches/epub-translator/kindle-previewer')
APP = 'Kindle Previewer 4.app'
PROGRAM = os.path.join(APP, 'Contents', 'MacOS', 'KindlePreviewer4CLI')
MIN_FREE_PERCENT = 35
MEMORY_WAIT_SECONDS = 300
TIMEOUT_SECONDS = 900
STOP_SECONDS = 10  # from SIGTERM to SIGKILL
SUPPORTED, NOT_SUPPORTED = 'Supported', 'Not Supported'


class PreviewerError(Exception):
    """Previewer gave no answer about a book."""


# --- The program ------------------------------------------------------------

def find_program() -> str:
    named = os.environ.get('KINDLE_PREVIEWER')
    for path in ([named] if named else [os.path.join('/Applications', PROGRAM),
                                        os.path.join(CACHE, PROGRAM)]):
        if os.path.isfile(path):
            return path
    raise PreviewerError(f'{named} does not exist' if named else
                         'Kindle Previewer 4 not found: run '
                         '`python3 scripts/kindle/previewer.py setup`')


def _output(*command) -> str:
    try:
        return subprocess.run(command, check=True, capture_output=True, text=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError) as e:
        detail = (getattr(e, 'stderr', '') or str(e)).strip().splitlines()
        raise PreviewerError(f'{command[0]} failed: {detail[-1] if detail else e}') from e


def setup() -> str:
    """Unpack the program into CACHE; returns its path."""
    with contextlib.suppress(PreviewerError):
        return find_program()
    package = _output('brew', '--cache', '--cask', 'kindle-previewer')
    if not os.path.exists(package):
        print('Downloading Kindle Previewer (about 470 MB)', flush=True)
        _output('brew', 'fetch', '--cask', 'kindle-previewer')
    signature = _output('pkgutil', '--check-signature', package)
    if not re.search(r'1\. Developer ID Installer: (AMZN|Amazon)\b', signature):
        raise PreviewerError('the package is not signed by Amazon')
    os.makedirs(CACHE, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=CACHE) as tmp:
        unpacked = os.path.join(tmp, 'package')
        _output('pkgutil', '--expand-full', package, unpacked)
        app = next((os.path.join(d, APP) for d, names, _ in os.walk(unpacked) if APP in names), None)
        if app is None:
            raise PreviewerError(f'{APP} is not in the package')
        os.rename(app, os.path.join(CACHE, APP))
    return find_program()


def clean() -> None:
    shutil.rmtree(CACHE, ignore_errors=True)


# --- One conversion ---------------------------------------------------------

def free_percent() -> int:
    match = re.search(r'free percentage:\s*(\d+)', _output('memory_pressure'))
    if match is None:
        raise PreviewerError('memory_pressure did not tell the free memory')
    return int(match[1])


def wait_for_memory() -> None:
    deadline = time.monotonic() + MEMORY_WAIT_SECONDS
    while (free := free_percent()) < MIN_FREE_PERCENT:
        if time.monotonic() >= deadline:
            raise PreviewerError(f'only {free}% of the memory is free '
                                 f'({MIN_FREE_PERCENT}% needed): close something and try again')
        time.sleep(5)


@contextlib.contextmanager
def one_at_a_time():
    os.makedirs(os.path.dirname(CACHE), exist_ok=True)
    with open(os.path.join(os.path.dirname(CACHE), 'kindle-previewer.lock'), 'w') as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def _run(command: list, log: str) -> None:
    """Run in a process group of its own and stop the whole group at the end:
    Previewer leaves helper processes behind."""
    with open(log, 'wb') as f:
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=f,
                                   stderr=subprocess.STDOUT, start_new_session=True)
        try:
            process.wait(TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            raise PreviewerError(f'no result after {TIMEOUT_SECONDS} s') from None
        finally:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(process.pid, signal.SIGTERM)
            try:
                process.wait(STOP_SECONDS)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()


def read_summary(text: str) -> str:
    """The answer in Summary_Log.csv: SUPPORTED, NOT_SUPPORTED, or `refused`
    when the book was not converted."""
    rows = list(csv.DictReader(text.splitlines()))
    if not rows:
        raise PreviewerError('Summary_Log.csv names no book')
    if rows[-1].get('Conversion Status') != 'Success':
        return 'refused'
    answer = rows[-1].get('Enhanced Typesetting Status')
    if answer not in (SUPPORTED, NOT_SUPPORTED):
        raise PreviewerError(f'unknown answer in Summary_Log.csv: {answer!r}')
    return answer


def convert(epub: str) -> tuple:
    """(answer, codes of the errors Previewer names) for one book."""
    program = find_program()
    with one_at_a_time(), tempfile.TemporaryDirectory(prefix='kindle-') as tmp:
        wait_for_memory()
        out, log = os.path.join(tmp, 'out'), os.path.join(tmp, 'log')
        os.mkdir(out)
        _run([program, os.path.abspath(epub), '--convert', '--output', out], log)
        with open(log, encoding='utf-8', errors='replace') as f:
            text = f.read()
        for directory, _, names in os.walk(out):
            for name in names:
                if name.endswith('_log.csv'):
                    with open(os.path.join(directory, name), encoding='utf-8-sig',
                              errors='replace') as f:
                        text += f.read()
        codes = sorted(set(re.findall(r'\bE\d{5}\b', text)))
        summary = os.path.join(out, 'Summary_Log.csv')
        if not os.path.exists(summary):
            if codes:
                return 'refused', codes
            raise PreviewerError('no Summary_Log.csv')
        with open(summary, encoding='utf-8-sig') as f:
            return read_summary(f.read()), codes


# --- Bisect -----------------------------------------------------------------

def _one_entry(root, target: str) -> None:
    """Cut a table of contents (NCX or nav document) down to one entry, which
    leads to `target`. Previewer refuses links to missing files, and also
    several nested entries that lead to one page (E24001, E24011)."""
    entries = 0
    for e in list(root.iter(etree.Element)):
        name = localname(e)
        if name in ('navMap', 'nav'):
            entries += 1
            if entries > 1:  # landmarks, page list
                e.getparent().remove(e)
                continue
            for child in list(e):
                e.remove(child)
            ns = e.tag[:-len(name)]
            if name == 'nav':
                item = etree.SubElement(etree.SubElement(e, f'{ns}ol'), f'{ns}li')
                etree.SubElement(item, f'{ns}a', href=target).text = 'Start'
            else:
                point = etree.SubElement(e, f'{ns}navPoint', id='start', playOrder='1')
                label = etree.SubElement(point, f'{ns}navLabel')
                etree.SubElement(label, f'{ns}text').text = 'Start'
                etree.SubElement(point, f'{ns}content', src=target)
        elif name == 'pageList':
            e.getparent().remove(e)


def write_part(source: str, output: str, keep: list) -> None:
    """A copy of the book with only the spine entries `keep` (manifest ids)
    and a table of contents of one entry."""
    with open_archive(source) as archive:
        opf_path = package_path(archive)
        opf, manifest, spine = read_package(archive)
        first = manifest[keep[0]][0]
        gone = {i.id for i in spine if i.id not in keep and not i.is_nav}
        dropped = {manifest[i][0] for i in gone}
        for e in list(opf.iter(etree.Element)):
            name = localname(e)
            if name == 'spine':
                e.attrib.pop('page-map', None)  # Adobe's page list: links to every page
            if ((name == 'item' and e.get('id') in gone)
                    or (name == 'itemref' and e.get('idref') not in keep)
                    or name == 'guide'):
                e.getparent().remove(e)
        replaced = {opf_path: exporter._serialize(opf)}
        for member, media_type, is_nav in manifest.values():
            if is_nav or media_type == exporter.NCX_MEDIA_TYPE:
                root = parse_xml(read_member(archive, member))
                _one_entry(root, quote(posixpath.relpath(first, posixpath.dirname(member) or '.')))
                replaced[member] = exporter._serialize(root)
        whole = os.path.join(os.path.dirname(output), '.whole.epub')
        exporter._write_archive(archive, whole, replaced, None)
    try:
        _without(whole, output, dropped)
    finally:
        os.remove(whole)


def _without(source: str, output: str, dropped: set) -> None:
    with zipfile.ZipFile(source) as z, zipfile.ZipFile(output, 'w') as out:
        for info in z.infolist():
            if info.filename not in dropped:
                out.writestr(info, z.read(info))


def bisect(ids: list, supported) -> list:
    """The smallest parts of `ids` (known to be Not Supported as a whole) that
    are Not Supported: single pages, or a longer part both of whose halves are
    Supported. `supported(part)` converts one."""
    if len(ids) == 1:
        return [ids]
    middle = len(ids) // 2
    bad = []
    for half in (ids[:middle], ids[middle:]):
        if not supported(half):
            bad += bisect(half, supported)
    return bad or [ids]


def run_bisect(epub: str, keep: str | None) -> int:
    answer, codes = convert(epub)
    print(f'whole book: {answer} {" ".join(codes)}'.rstrip(), flush=True)
    if answer == SUPPORTED:
        return 0
    if answer != NOT_SUPPORTED:
        print('bisect is for a book that converts as Not Supported; this one is refused as a whole')
        return 1
    with open_archive(epub) as archive:
        _, manifest, spine = read_package(archive)
    ids = [i.id for i in spine]
    with tempfile.TemporaryDirectory(prefix='kindle-bisect-') as tmp:
        part = os.path.join(tmp, 'part.epub')

        def supported(some: list) -> bool:
            write_part(epub, part, some)
            answer, codes = convert(part)
            print(f'pages {ids.index(some[0]) + 1}-{ids.index(some[-1]) + 1} of {len(ids)}: '
                  f'{answer} {" ".join(codes)}'.rstrip(), flush=True)
            if answer == 'refused':
                raise PreviewerError('Previewer refuses this part of the book, so it tells nothing')
            return answer == SUPPORTED

        for bad in bisect(ids, supported):
            pages = [manifest[i][0] for i in bad]
            print('AT FAULT ' + (pages[0] if len(pages) == 1 else
                                 f'only together: {pages[0]} ... {pages[-1]} ({len(pages)} pages)'))
            if keep:
                os.makedirs(keep, exist_ok=True)
                path = os.path.join(keep, f'pages-{ids.index(bad[0]) + 1}-{ids.index(bad[-1]) + 1}.epub')
                write_part(epub, path, bad)
                print(f'  saved: {path}')
    return 1


def run_convert(epubs: list) -> int:
    status = 0
    for epub in epubs:
        start = time.monotonic()
        try:
            answer, codes = convert(epub)
        except PreviewerError as e:
            print(f'ERROR {epub}: {e}', flush=True)
            status = 2
            continue
        print(f'{"PASS" if answer == SUPPORTED else "FAIL"} {epub}: {answer} '
              + ''.join(f'{c} ' for c in codes) + f'({time.monotonic() - start:.0f} s)', flush=True)
        if answer != SUPPORTED:
            status = max(status, 1)
    return status


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('setup', help='unpack the program')
    commands.add_parser('clean', help='delete the unpacked program')
    commands.add_parser('convert', help='the full test').add_argument(
        'epubs', nargs='+', metavar='EPUB')
    command = commands.add_parser('bisect', help='find the pages at fault')
    command.add_argument('epub', metavar='EPUB')
    command.add_argument('--keep', metavar='DIR', help='save each part at fault as a small book')
    args = parser.parse_args(argv)
    try:
        if args.command == 'setup':
            print(f'Ready: {setup()}')
        elif args.command == 'clean':
            clean()
        elif args.command == 'convert':
            return run_convert(args.epubs)
        else:
            return run_bisect(args.epub, args.keep)
    except (PreviewerError, EPUBError, exporter.ExportError) as e:
        print(f'ERROR {e}')
        return 2
    return 0


if __name__ == '__main__':
    sys.exit(main())
