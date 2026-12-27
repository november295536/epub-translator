"""Tests for scripts/kindle/ (repair.py, previewer.py). Kindle Previewer itself
is never started: a stand-in program writes what it would."""

import fcntl
import os
import stat
import subprocess
import sys
import zipfile

import pytest
from lxml import etree

from scripts.kindle import previewer, repair
from scripts.verify import kindle_check
from src.epub.extractor import open_archive, read_package
from tests.test_kindle_check import _book, _svg

ALL = (_svg('none') + '<p>a<ops:switch><ops:case>no</ops:case><ops:default>yes</ops:default></ops:switch>b</p>'
       '<p><i class="tcy big">12345</i><i class="tcy">12</i></p>'
       '<table><caption>T</caption><tr><td>x</td></tr></table>')
TW = '<dc:language>zh-TW</dc:language>'


def _page(path, member='OPS/a.xhtml'):
    with zipfile.ZipFile(path) as z:
        return z.read(member).decode()


# --- repair -------------------------------------------------------------------

def test_every_known_cause_is_repaired(tmp_path, capsys):
    book = _book(tmp_path / 'b.epub', ALL, TW)
    before = open(book, 'rb').read()
    assert {c for c, _, _ in kindle_check.findings(book)} == {
        'svg_stretched', 'ops_switch', 'long_text_combine', 'table_caption'}
    assert repair.main([book]) == 0
    out = tmp_path / 'b-kindle.epub'
    assert kindle_check.findings(str(out)) == []
    page = _page(out)
    assert '<p>ayesb</p>' in page
    assert '<i class="big">12345</i><i class="tcy">12</i>' in page  # the short one is meant so
    assert open(book, 'rb').read() == before
    assert _page(out, 'OPS/c.css') == _page(book, 'OPS/c.css')
    assert _page(out, 'OPS/book.opf') == _page(book, 'OPS/book.opf')
    printed = capsys.readouterr().out
    assert 'changed OPS/a.xhtml\n' in printed and f'Written: {out}\n' in printed
    assert 'STILL' not in printed


def test_caption_stays_in_a_book_of_another_language(tmp_path):
    book = _book(tmp_path / 'b.epub', ALL)
    assert repair.repair(book, str(tmp_path / 'o.epub')) == ['OPS/a.xhtml']
    assert '<caption>T</caption>' in _page(tmp_path / 'o.epub')


def test_language_is_asked_for_not_guessed(tmp_path, capsys):
    book = _book(tmp_path / 'b.epub', '<table><caption>T</caption></table>', '')
    assert repair.main([book]) == 2
    assert '--language' in capsys.readouterr().out
    assert os.listdir(tmp_path) == ['b.epub']
    out = str(tmp_path / 'o.epub')
    assert repair.main([book, '-o', out, '--language', 'zh-Hant']) == 0
    with open_archive(out) as z:
        assert kindle_check.languages(read_package(z)[0]) == ['zh-Hant']
    assert '<caption>' not in _page(out)  # judged by the language given


def test_named_language_is_kept(tmp_path):
    book = _book(tmp_path / 'b.epub', _svg('none'))
    repair.repair(book, str(tmp_path / 'o.epub'), 'ja')
    assert _page(tmp_path / 'o.epub', 'OPS/book.opf') == _page(book, 'OPS/book.opf')


def test_nothing_to_repair_writes_nothing(tmp_path, capsys):
    assert repair.main([_book(tmp_path / 'b.epub')]) == 0
    assert 'none of the known causes' in capsys.readouterr().out
    assert os.listdir(tmp_path) == ['b.epub']


def test_existing_output_and_the_book_itself_are_refused(tmp_path):
    book = _book(tmp_path / 'b.epub', _svg('none'))
    before = open(book, 'rb').read()
    out = tmp_path / 'b-kindle.epub'
    out.write_text('mine')
    assert repair.main([book]) == 2
    assert out.read_text() == 'mine'
    assert repair.main([book, '--force']) == 0
    assert kindle_check.findings(str(out)) == []
    assert repair.main([book, '-o', book, '--force']) == 2
    assert open(book, 'rb').read() == before


def test_unrepairable_finding_fails(tmp_path, capsys):
    book = _book(tmp_path / 'b.epub', '<ops:switch/>')
    assert repair.main([book]) == 1
    assert 'no finding could be repaired' in capsys.readouterr().out
    assert os.listdir(tmp_path) == ['b.epub']
    assert repair.main([_book(tmp_path / 'c.epub', '<ops:switch/>' + _svg('none'))]) == 1
    assert 'STILL THERE ops_switch 1: OPS/a.xhtml' in capsys.readouterr().out


def test_page_with_internal_subset_is_left(tmp_path):
    page = ('<!DOCTYPE html [<!ENTITY x "y">]><html xmlns="http://www.w3.org/1999/xhtml"><body>'
            + _svg('none') + '</body></html>')
    assert repair.repair(_book(tmp_path / 'b.epub', page=page), str(tmp_path / 'o.epub')) == []


def test_unreadable_book(tmp_path, capsys):
    (tmp_path / 'b.epub').write_text('no zip')
    assert repair.main([str(tmp_path / 'b.epub')]) == 2
    assert capsys.readouterr().out.startswith('ERROR')


@pytest.mark.parametrize('style, left', [
    ('text-combine: horizontal', None),
    ('color: red; -webkit-text-combine: horizontal; font-size: 1em', 'color: red; font-size: 1em'),
    ('-epub-text-combine-horizontal:all;text-combine-upright:all;color:red', 'color:red'),
])
def test_combining_style_is_removed(style, left):
    root = etree.fromstring(f'<p><i style="{style}">12345</i></p>')
    assert repair.uncombine(root, set())
    assert root[0].get('style') == left


def _rewrite(path, member, change):
    """The book with one member changed."""
    with zipfile.ZipFile(path) as z:
        members = {n: z.read(n).decode() for n in z.namelist()}
    members[member] = change(members[member])
    with zipfile.ZipFile(path, 'w') as z:
        for name, data in members.items():
            z.writestr(name, data)


@pytest.mark.parametrize('body, dropped', [
    ('<ops:switch><ops:default>x</ops:default></ops:switch>', True),
    ('<ops:switch/>' + _svg('none'), False)])
def test_switch_property_goes_with_the_last_switch(tmp_path, body, dropped):
    book = _book(tmp_path / 'b.epub', body)
    _rewrite(book, 'OPS/book.opf', lambda s: s.replace('id="a"', 'id="a" properties="switch"'))
    repair.repair(book, str(tmp_path / 'o.epub'))
    assert ('switch' not in _page(tmp_path / 'o.epub', 'OPS/book.opf')) == dropped


def test_package_with_internal_subset_is_refused(tmp_path, capsys):
    book = _book(tmp_path / 'b.epub', language='')
    _rewrite(book, 'OPS/book.opf', lambda s: '<!DOCTYPE package [<!ENTITY x "y">]>' + s)
    assert repair.main([book, '--language', 'en']) == 2
    assert 'internal subset' in capsys.readouterr().out
    assert os.listdir(tmp_path) == ['b.epub']


def test_pages_after_one_left_alone_are_repaired(tmp_path):
    page = ('<html xmlns="http://www.w3.org/1999/xhtml"><body>' + _svg('none') + '</body></html>')
    book = _book(tmp_path / 'b.epub', page='<!DOCTYPE html [<!ENTITY x "y">]>' + page)
    _rewrite(book, 'OPS/book.opf', lambda s: s.replace(
        '<item id="c"', '<item id="z" href="z.xhtml" media-type="application/xhtml+xml"/><item id="c"'))
    with zipfile.ZipFile(book, 'a') as z:
        z.writestr('OPS/z.xhtml', page)
    assert repair.repair(book, str(tmp_path / 'o.epub')) == ['OPS/z.xhtml']


def test_other_classes_are_kept():
    root = etree.fromstring('<p><!-- c --><i class="a tcy b">12345</i></p>')
    assert repair.uncombine(root, {'tcy'})
    assert root[1].get('class') == 'a b'


def test_only_the_first_language_counts(tmp_path):
    book = _book(tmp_path / 'b.epub', '<table><caption>T</caption></table>',
                 '<dc:language>en</dc:language>' + TW)
    assert kindle_check.findings(book) == []


# --- previewer ----------------------------------------------------------------

HEAD = ('"Book Name","Enhanced Typesetting Status","Conversion Status","Error Count"\n')


@pytest.fixture
def program(tmp_path, monkeypatch):
    """A stand-in for Previewer: Not Supported when a page of the book holds
    BAD, refused with a code when one holds REFUSE, silent for SILENT."""
    path = tmp_path / 'previewer'
    path.write_text(f'''#!{sys.executable}
import os, sys, zipfile
book, convert, output, out = sys.argv[1:]
assert (convert, output) == ('--convert', '--output') and os.path.isdir(out)
z = zipfile.ZipFile(book)
text = ''.join(z.read(n).decode() for n in z.namelist() if n.endswith('.xhtml'))
if 'REFUSE' in text:
    print('Error E23005: x')
    os.mkdir(out + '/Logs')
    open(out + '/Logs/b_log.csv', 'w', encoding='utf-8-sig').write('"E24001","y"')
elif 'SILENT' not in text:
    answer = 'Not Supported' if 'BAD' in text else 'Supported'
    open(out + '/Summary_Log.csv', 'w', encoding='utf-8-sig').write(
        {HEAD!r} + f'"b","{{answer}}","Success","0"')
''')
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv('KINDLE_PREVIEWER', str(path))
    monkeypatch.setattr(previewer, 'CACHE', str(tmp_path / 'cache' / 'kp'))
    monkeypatch.setattr(previewer, 'free_percent', lambda: 90)
    return path


def _pages(path, texts):
    """A book with one page per text, an NCX and a nav that link to each."""
    ns = 'xmlns="http://www.w3.org/1999/xhtml"'
    n = range(1, len(texts) + 1)
    with zipfile.ZipFile(path, 'w') as z:
        z.writestr('META-INF/container.xml', (
            '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>'
            '<rootfile full-path="OPS/b.opf"/></rootfiles></container>'))
        z.writestr('OPS/b.opf', (
            '<package xmlns="http://www.idpf.org/2007/opf"><metadata/><manifest>'
            '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>'
            '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>'
            + ''.join(f'<item id="p{i}" href="t/p{i}.xhtml" media-type="application/xhtml+xml"/>'
                      for i in n)
            + '</manifest><spine toc="ncx" page-map="m">' + ''.join(f'<itemref idref="p{i}"/>' for i in n)
            + '</spine><guide><reference href="t/p1.xhtml"/></guide></package>'))
        z.writestr('OPS/nav.xhtml', f'<html {ns}><body><nav><h1>C</h1><ol>' + ''.join(
            f'<li><a href="t/p{i}.xhtml#x">{i}</a></li>' for i in n)
            + '</ol></nav><nav><a href="t/p1.xhtml">landmark</a></nav></body></html>')
        z.writestr('OPS/toc.ncx', '<ncx><navMap><navPoint>' + ''.join(
            f'<navPoint><content src="t/p{i}.xhtml"/></navPoint>' for i in n)
            + '</navPoint></navMap><pageList><content src="t/p1.xhtml"/></pageList></ncx>')
        for i, text in zip(n, texts):
            z.writestr(f'OPS/t/p{i}.xhtml', f'<html {ns}><body><p>{text}</p></body></html>')
    return str(path)


def test_convert_answers(tmp_path, program, capsys):
    good, bad, refused, silent = (_pages(tmp_path / f'{t}.epub', [t])
                                  for t in ('ok', 'BAD', 'REFUSE', 'SILENT'))
    assert previewer.main(['convert', good]) == 0
    assert previewer.main(['convert', bad, good]) == 1
    assert previewer.main(['convert', refused]) == 1
    assert previewer.main(['convert', silent, bad]) == 2
    lines = capsys.readouterr().out.splitlines()
    assert [line.split(':')[0].split(' ')[0] for line in lines] == [
        'PASS', 'FAIL', 'PASS', 'FAIL', 'ERROR', 'FAIL']
    assert 'refused E23005 E24001 ' in lines[3]


def test_too_little_memory_is_no_answer(tmp_path, program, monkeypatch, capsys):
    monkeypatch.setattr(previewer, 'free_percent', lambda: 34)
    monkeypatch.setattr(previewer, 'MEMORY_WAIT_SECONDS', 0)
    assert previewer.main(['convert', _pages(tmp_path / 'b.epub', ['ok'])]) == 2
    assert 'only 34%' in capsys.readouterr().out


def test_waits_until_the_memory_is_free(monkeypatch):
    free, slept = [10, 34, 35, 90], []
    monkeypatch.setattr(previewer, 'free_percent', lambda: free.pop(0))
    monkeypatch.setattr(previewer.time, 'sleep', slept.append)
    previewer.wait_for_memory()
    assert free == [90] and len(slept) == 2


@pytest.mark.parametrize('text, free', [
    ('x 1\nSystem-wide memory free percentage: 37%\n', 37), ('nothing', None)])
def test_free_memory_is_read(monkeypatch, text, free):
    monkeypatch.setattr(previewer, '_output', lambda *command: text)
    if free is None:
        with pytest.raises(previewer.PreviewerError, match='memory'):
            previewer.free_percent()
    else:
        assert previewer.free_percent() == free


def test_output_of_a_command():
    assert previewer._output('sh', '-c', 'echo " a "; echo err >&2') == 'a'
    with pytest.raises(previewer.PreviewerError, match='^sh failed: last$'):
        previewer._output('sh', '-c', 'echo first >&2; echo last >&2; exit 1')
    with pytest.raises(previewer.PreviewerError, match='^no-such-program failed: .'):
        previewer._output('no-such-program')


def test_conversions_hold_one_lock(program, tmp_path):
    with previewer.one_at_a_time():
        with open(tmp_path / 'cache' / 'kindle-previewer.lock') as f:
            with pytest.raises(BlockingIOError):
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    with open(tmp_path / 'cache' / 'kindle-previewer.lock') as f:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_program_that_ignores_the_stop_is_killed(tmp_path, program, monkeypatch):
    program.write_text(f"""#!{sys.executable}
import signal, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
time.sleep(30)
""")
    monkeypatch.setattr(previewer, 'TIMEOUT_SECONDS', 2)
    monkeypatch.setattr(previewer, 'STOP_SECONDS', 0.2)
    start = previewer.time.monotonic()
    with pytest.raises(previewer.PreviewerError, match='no result'):
        previewer.convert(_pages(tmp_path / 'b.epub', ['ok']))
    assert previewer.time.monotonic() - start < 20


def test_time_out_stops_the_whole_group(tmp_path, program, monkeypatch):
    pid = tmp_path / 'pid'
    program.write_text(f'#!/bin/sh\nsleep 60 &\necho $! > {pid}.tmp; mv {pid}.tmp {pid}\nwait\n')
    monkeypatch.setattr(previewer, 'TIMEOUT_SECONDS', 2)
    with pytest.raises(previewer.PreviewerError, match='no result'):
        previewer.convert(_pages(tmp_path / 'b.epub', ['ok']))
    state = subprocess.run(['ps', '-o', 'stat=', '-p', pid.read_text().strip()],
                           capture_output=True, text=True).stdout.strip()
    assert state == '' or state.startswith('Z')


def test_program_missing(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv('KINDLE_PREVIEWER', str(tmp_path / 'none'))
    assert previewer.main(['bisect', 'b.epub']) == 2
    assert 'does not exist' in capsys.readouterr().out


@pytest.mark.parametrize('row, answer', [
    ('"b","Supported","Success","0"', 'Supported'),
    ('"b","Not Supported","Success","0"', 'Not Supported'),
    ('"b","Supported","Failed","1"', 'refused'),
])
def test_summary(row, answer):
    assert previewer.read_summary(HEAD + row) == answer


@pytest.mark.parametrize('text', [HEAD, HEAD + '"b","Maybe","Success","0"'])
def test_summary_without_an_answer(text):
    with pytest.raises(previewer.PreviewerError):
        previewer.read_summary(text)


def test_bisect_finds_every_page(tmp_path, program, capsys):
    book = _pages(tmp_path / 'b.epub', ['a', 'BAD', 'c', 'd', 'BAD'])
    keep = tmp_path / 'keep'
    assert previewer.main(['bisect', book, '--keep', str(keep)]) == 1
    faults = [x for x in capsys.readouterr().out.splitlines() if x.startswith('AT FAULT')]
    assert faults == ['AT FAULT OPS/t/p2.xhtml', 'AT FAULT OPS/t/p5.xhtml']
    assert sorted(os.listdir(keep)) == ['pages-2-2.epub', 'pages-5-5.epub']


def test_bisect_reports_pages_bad_only_together():
    def supported(part):
        return not {2, 3} <= set(part)
    assert previewer.bisect([1, 2, 3, 4], supported) == [[1, 2, 3, 4]]


def test_bisect_of_a_good_or_refused_book(tmp_path, program, capsys):
    assert previewer.main(['bisect', _pages(tmp_path / 'g.epub', ['a', 'b'])]) == 0
    assert previewer.main(['bisect', _pages(tmp_path / 'r.epub', ['a', 'REFUSE'])]) == 1
    assert 'refused as a whole' in capsys.readouterr().out


def test_part_has_one_table_of_contents_entry(tmp_path):
    out = tmp_path / 'o.epub'
    previewer.write_part(_pages(tmp_path / 'b.epub', ['a', 'b', 'c']), str(out), ['p2'])
    with zipfile.ZipFile(out) as z:
        assert [n for n in z.namelist() if '/t/' in n] == ['OPS/t/p2.xhtml']
        opf = z.read('OPS/b.opf').decode()
        assert 'p1' not in opf and 'p3' not in opf and 'guide' not in opf and '"p2"' in opf
        assert 'page-map' not in opf
        assert '<itemref idref="p2"/>' in opf and 'id="nav"' in opf and 'id="ncx"' in opf
        assert z.read('OPS/toc.ncx').decode().endswith(
            '<ncx><navMap><navPoint id="start" playOrder="1"><navLabel><text>Start</text></navLabel>'
            '<content src="t/p2.xhtml"/></navPoint></navMap></ncx>')
        assert '<body><nav><ol><li><a href="t/p2.xhtml">Start</a></li></ol></nav></body>' in (
            z.read('OPS/nav.xhtml').decode())
    assert sorted(os.listdir(tmp_path)) == ['b.epub', 'o.epub']


def _setup(monkeypatch, tmp_path, signer):
    monkeypatch.delenv('KINDLE_PREVIEWER', raising=False)
    monkeypatch.setattr(previewer, 'CACHE', str(tmp_path / 'kp'))
    monkeypatch.setattr(previewer, 'PROGRAM', os.path.join(previewer.APP, 'cli'))
    real, calls = os.path.isfile, []
    monkeypatch.setattr(previewer.os.path, 'isfile',
                        lambda p: not str(p).startswith('/Applications') and real(p))

    def output(*command):
        calls.append(command)
        if command[0] == 'brew':
            return str(tmp_path / 'x.pkg')
        if command[1] == '--check-signature':
            return f'1. Developer ID Installer: {signer} (X)'
        app = os.path.join(command[3], 'component.pkg', previewer.APP)
        os.makedirs(app)
        open(os.path.join(app, 'cli'), 'w').close()
        return ''
    monkeypatch.setattr(previewer, '_output', output)
    return calls


def test_setup_and_clean(monkeypatch, tmp_path):
    calls = _setup(monkeypatch, tmp_path, 'AMZN Mobile LLC')
    assert previewer.main(['setup']) == 0
    package = str(tmp_path / 'x.pkg')
    assert calls[:3] == [('brew', '--cache', '--cask', 'kindle-previewer'),
                         ('brew', 'fetch', '--cask', 'kindle-previewer'),
                         ('pkgutil', '--check-signature', package)]
    assert calls[3][:3] == ('pkgutil', '--expand-full', package)
    assert calls[3][3].startswith(str(tmp_path / 'kp'))  # same disk: renamed, not copied
    assert previewer.find_program() == str(tmp_path / 'kp' / previewer.PROGRAM)
    assert os.listdir(tmp_path / 'kp') == [previewer.APP]
    n = len(calls)
    assert previewer.main(['setup']) == 0 and len(calls) == n  # there already
    assert previewer.main(['clean']) == 0
    with pytest.raises(previewer.PreviewerError, match='setup'):
        previewer.find_program()


def test_setup_refuses_another_signer(monkeypatch, tmp_path):
    _setup(monkeypatch, tmp_path, 'Somebody')
    assert previewer.main(['setup']) == 2
    assert not (tmp_path / 'kp').exists()
