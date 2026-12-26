"""Tests for scripts/verify/kindle_check.py and its use in the export check."""

import re
import zipfile

import pytest
from lxml import etree

from scripts.verify import kindle_check
from src.epub.exporter import FORMATS
from tests.test_exporter import (
    RAW_CHAPTER_ONE, RAW_CHAPTER_TWO, RAW_TRANSLATIONS, _export, _project, _raw_book,
)
from tests.test_verify_scripts import _edit, _export_projects, _ExportCheckBase, _tamper, export_check

CONTAINER = ('<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>'
             '<rootfile full-path="OPS/book.opf"/></rootfiles></container>')
CSS = ('/* .old { text-combine: horizontal } */ .plain { color: red }\n'
       '@media all { p.x > span.tcy, .up { -webkit-text-combine: horizontal } }\n'
       '.std { text-combine-upright: all } .num { text-combine-upright: digits 4 }')


@pytest.fixture(autouse=True)
def no_epubcheck(monkeypatch):
    monkeypatch.setattr(export_check.shutil, 'which', lambda name: None)  # slow, not tested here


def _book(path, body='<p>Text</p>', language='<dc:language>en</dc:language>', css=CSS, page=None):
    with zipfile.ZipFile(path, 'w') as z:
        z.writestr('META-INF/container.xml', CONTAINER)
        z.writestr('OPS/book.opf', (
            '<package xmlns="http://www.idpf.org/2007/opf">'
            f'<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">{language}</metadata>'
            '<manifest><item id="gone" href="gone.xhtml" media-type="application/xhtml+xml"/>'
            '<item id="a" href="a.xhtml" media-type="application/xhtml+xml"/>'
            '<item id="c" href="c.css" media-type="text/css"/>'
            '<item id="d" href="d.css" media-type="text/css"/></manifest>'
            '<spine><itemref idref="a"/></spine></package>'))
        z.writestr('OPS/c.css', css)
        z.writestr('OPS/d.css', '.second { text-combine: horizontal }')
        z.writestr('OPS/a.xhtml', page or (
            '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:ops="http://www.idpf.org/2007/ops">'
            '<head><style>.inpage { text-combine: horizontal }</style></head>'
            f'<body>{body}</body></html>'))
    return str(path)


def _svg(value):
    return f'<svg xmlns="http://www.w3.org/2000/svg" preserveAspectRatio="{value}"/>'


@pytest.mark.parametrize('language', [
    '', '<dc:language/>', '<dc:language> </dc:language>'])
def test_missing_language(tmp_path, language):
    assert kindle_check.findings(_book(tmp_path / 'b.epub', language=language)) == [
        ('no_language', 'OPS/book.opf', 1)]


@pytest.mark.parametrize('language, found', [
    ('zh-TW', True), ('zh-Hant-HK', True), ('zh', False), ('zh-CN', False), ('en', False)])
def test_table_caption_by_language(tmp_path, language, found):
    book = _book(tmp_path / 'b.epub', '<table><caption>T</caption><tr><td>x</td></tr></table>' * 2,
                 f'<dc:language>{language}</dc:language>')
    assert kindle_check.findings(book) == (
        [('table_caption', 'OPS/a.xhtml', 2)] if found else [])


def test_one_named_language_is_enough(tmp_path):
    book = _book(tmp_path / 'b.epub', language='<dc:language/><dc:language>ja</dc:language>')
    assert kindle_check.findings(book) == []


@pytest.mark.parametrize('body, expected', [
    (_svg('none'), [('svg_stretched', 'OPS/a.xhtml', 1)]),
    (_svg('none') * 2, [('svg_stretched', 'OPS/a.xhtml', 2)]),
    (_svg('xMidYMid meet'), []),
    ('<svg xmlns="http://www.w3.org/2000/svg"/>', []),
    ('<ops:switch><ops:default><p>x</p></ops:default></ops:switch>',
     [('ops_switch', 'OPS/a.xhtml', 1)]),
    ('<ops:switch/><ops:switch/>', [('ops_switch', 'OPS/a.xhtml', 2)]),
    ('<!-- c --><p><i class="tcy">12345</i><i class="tcy">12345</i></p>',
     [('long_text_combine', 'OPS/a.xhtml', 2)]),
    (_svg('none meet'), [('svg_stretched', 'OPS/a.xhtml', 1)]),
    ('<switch/>', []),
])
def test_markup(tmp_path, body, expected):
    assert kindle_check.findings(_book(tmp_path / 'b.epub', body)) == expected


@pytest.mark.parametrize('attribute, combined', [
    ('class="a tcy"', True), ('class="up"', True), ('class="std"', True),
    ('class="inpage"', True), ('class="second"', True), ('style="text-combine-upright: all"', True),
    ('class="num"', False), ('class="old"', False), ('class="plain"', False),
    ('class="x"', False), ('style="color: red"', False), ('', False),
])
def test_text_combine_styles(tmp_path, attribute, combined):
    long = _book(tmp_path / 'long.epub', f'<p><span {attribute}>12<b>34</b>5</span></p>')
    short = _book(tmp_path / 'short.epub', f'<p><span {attribute}> 12 <b>34</b> </span></p>')
    assert kindle_check.findings(long) == (
        [('long_text_combine', 'OPS/a.xhtml', 1)] if combined else [])
    assert kindle_check.findings(short) == []


def test_unreadable_page_is_not_a_pass(tmp_path):
    assert kindle_check.findings(_book(tmp_path / 'b.epub', page='<html><p></html>')) == [
        ('unreadable_page', 'OPS/a.xhtml', 1)]


def test_total_over_pages(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(kindle_check, 'findings', lambda path: [
        ('ops_switch', 'a', 1), ('ops_switch', 'b', 2)])
    assert kindle_check.main(['--anonymize', 'x']) == 1
    assert capsys.readouterr().out == 'FAIL book-1: ops_switch 3\n'


def test_output_and_exit_codes(tmp_path, capsys):
    good = _book(tmp_path / 'good.epub')
    bad = _book(tmp_path / 'bad.epub', _svg('none') * 2, language='')
    broken = tmp_path / 'broken.epub'
    broken.write_text('no archive')
    assert kindle_check.main([good]) == 0
    assert capsys.readouterr().out == f'PASS {good}: none of the known causes\n'
    assert kindle_check.main([bad, good]) == 1
    assert capsys.readouterr().out.splitlines() == [
        f'FAIL {bad}: no_language 1, svg_stretched 2',
        '  no_language 1: OPS/book.opf', '  svg_stretched 2: OPS/a.xhtml',
        f'PASS {good}: none of the known causes']
    assert kindle_check.main([good, bad]) == 1  # a pass does not end the run
    assert capsys.readouterr().out.count('FAIL') == 1
    assert kindle_check.main([str(broken), bad]) == 2
    assert capsys.readouterr().out.startswith(f'ERROR {broken}: not a readable EPUB (')
    assert kindle_check.main(['--anonymize', str(broken), bad, good]) == 2
    assert capsys.readouterr().out.splitlines() == [
        'ERROR book-1: not a readable EPUB', 'FAIL book-2: no_language 1, svg_stretched 2',
        'PASS book-3: none of the known causes']


class TestExportCheck(_ExportCheckBase):

    def test_export_without_language_fails(self, tmp_path, capsys, monkeypatch):
        def change(members):
            return [(i, re.sub(rb'(?s)<dc:language.*?</dc:language>', b'', d)
                     if i.filename.endswith('.opf') else d) for i, d in members]
        self._fails_with(tmp_path, capsys, monkeypatch, change,
                         'chinese-only: Kindle: no_language')

    def test_a_cause_from_the_source_fails_too(self, tmp_path, capsys, monkeypatch):
        monkeypatch.setattr(kindle_check, 'findings', lambda path: [('long_text_combine', 'm', 1)])
        root = _export_projects(tmp_path / 'projects', schema_1=False)
        assert self._main(root) == 1
        assert 'chinese-only: Kindle: long_text_combine;' in capsys.readouterr().out

    @pytest.mark.parametrize('old, new, problem', [
        (b'', b'', None),
        (b'Cover', b'Other', 'chinese-only: 1 repaired pages differ in more than the repair'),
        (b'xMidYMid meet', b'none', 'chinese-only: 1 repaired pages differ in more than the '
         'repair; chinese-only: Kindle: svg_stretched')])
    def test_repaired_page(self, tmp_path, capsys, monkeypatch, old, new, problem):
        root = tmp_path / 'projects'
        root.mkdir()
        _project(root, _cover_book(tmp_path), RAW_TRANSLATIONS)
        if old:
            _tamper(monkeypatch, _edit('OEBPS/cover.xhtml', old, new))
        assert self._main(root) == (1 if problem else 0)
        line = capsys.readouterr().out.splitlines()[1]
        assert line.split('; ', 1)[1:] == ([problem] if problem else [])


PAGE = ('<html xmlns="http://www.w3.org/1999/xhtml" xmlns:o="http://www.idpf.org/2007/ops">'
        '<head><title>Cover</title></head><body>{}</body></html>')


def _cover_book(tmp_path, body=None, properties=None, member='OEBPS/cover.xhtml'):
    page = PAGE.format(_svg('none') if body is None else body)
    return _raw_book(tmp_path, extra={member: (
        ('cover', 'cover.xhtml', 'application/xhtml+xml', properties), page)})


def _switch(default):
    return f'<o:switch><o:case required-namespace="x"><b>case</b></o:case>{default}</o:switch>'


@pytest.mark.parametrize('body, expected', [
    (_svg('none'), _svg('xMidYMid meet')),
    ('a' + _switch('<o:default>b<i>c</i>d</o:default>') + 'e', 'ab<i>c</i>de'),
    ('<p/>a' + _switch('<o:default>b</o:default>') + 'c<p/>', '<p/>abc<p/>'),
    (_switch('<o:default><i/><b/></o:default>') + 'c', '<i/><b/>c'),
    ('<p/>' + _switch('<o:default>b</o:default>'), '<p/>b'),
    (_switch('<o:default>' + _switch('<o:default>x</o:default>') + '</o:default>'), 'x'),
])
@pytest.mark.parametrize('fmt', FORMATS)
def test_exporter_repairs_an_untranslated_page(tmp_path, body, expected, fmt):
    project = _project(tmp_path, _cover_book(tmp_path, body, 'switch svg'), RAW_TRANSLATIONS)
    _, z = _export(tmp_path, project, fmt)
    canonical = [etree.tostring(etree.fromstring(x), method='c14n', exclusive=True)
                 for x in (z.read('OEBPS/cover.xhtml'), PAGE.format(expected))]
    assert canonical[0] == canonical[1]
    opf = z.read(next(n for n in z.namelist() if n.endswith('.opf'))).decode()
    assert 'properties="svg"' in opf and 'switch' not in opf
    assert kindle_check.findings(str(tmp_path / f'{fmt}.epub')) == []


def test_only_property_switch_is_removed_whole(tmp_path):
    project = _project(tmp_path, _cover_book(tmp_path, _switch('<o:default/>'), 'switch'),
                       RAW_TRANSLATIONS)
    _, z = _export(tmp_path, project, 'chinese-only')
    opf = z.read(next(n for n in z.namelist() if n.endswith('.opf'))).decode()
    assert 'properties="switch"' not in opf and 'properties=""' not in opf


@pytest.mark.parametrize('page', [
    PAGE.format('<p>Nothing  to  repair</p>' + _svg('xMinYMin meet')),
    PAGE.format(_switch('')),
    '<!DOCTYPE html [<!ENTITY a "b">]>' + PAGE.format(_svg('none')),
    '<html><p></html>',
])
def test_page_left_byte_for_byte(tmp_path, page):
    book = _raw_book(tmp_path, extra={'OEBPS/cover.xhtml': (
        ('cover', 'cover.xhtml', 'application/xhtml+xml', 'switch'), page)})
    _, z = _export(tmp_path, _project(tmp_path, book, RAW_TRANSLATIONS), 'chinese-only')
    assert z.read('OEBPS/cover.xhtml').decode() == page
    opf = z.read(next(n for n in z.namelist() if n.endswith('.opf'))).decode()
    assert 'properties="switch"' in opf


@pytest.mark.parametrize('fmt', FORMATS)
def test_exporter_repairs_a_translated_chapter(tmp_path, fmt):
    chapter = RAW_CHAPTER_ONE.replace('</body>', _svg('none') + '</body>')
    assert chapter != RAW_CHAPTER_ONE
    book = _raw_book(tmp_path, chapters={'one': ('one.xhtml', chapter),
                                         'two': ('chapter%20two.xhtml', RAW_CHAPTER_TWO)})
    report, z = _export(tmp_path, _project(tmp_path, book, RAW_TRANSLATIONS), fmt)
    page = z.read('OEBPS/Text/one.xhtml').decode()
    assert 'xMidYMid meet' in page and '"none"' not in page
    assert next(c for c in report.chapters if c.chapter_id == 'one').translated
    plain = _raw_book(tmp_path, name='plain.epub')
    _, z = _export(tmp_path, _project(tmp_path, plain, RAW_TRANSLATIONS, name='plain'), fmt, 'p.epub')
    assert page.replace(_svg('xMidYMid meet'), '') == z.read('OEBPS/Text/one.xhtml').decode()


TABLE = ('x<table class="t"> <caption id="c" class="k"><b>T</b> 1</caption> '
         '<tr><td><table><caption>U</caption><tr><td>y</td></tr></table></td></tr></table>z')


@pytest.mark.parametrize('fmt', FORMATS)
def test_caption_moves_only_in_chinese_only(tmp_path, fmt):
    moved = ('x<div id="c" class="k"><b>T</b> 1</div> <table class="t"> '
             '<tr><td><div>U</div><table><tr><td>y</td></tr></table></td></tr></table>z')
    _, z = _export(tmp_path, _project(tmp_path, _cover_book(tmp_path, TABLE), RAW_TRANSLATIONS), fmt)
    page = z.read('OEBPS/cover.xhtml')
    if fmt != 'chinese-only':
        assert page.decode() == PAGE.format(TABLE)
        return
    assert etree.tostring(etree.fromstring(page), method='c14n', exclusive=True) == etree.tostring(
        etree.fromstring(PAGE.format(moved)), method='c14n', exclusive=True)
    assert kindle_check.findings(str(tmp_path / f'{fmt}.epub')) == []


def test_export_check_accepts_a_moved_caption(tmp_path, capsys):
    root = tmp_path / 'projects'
    root.mkdir()
    _project(root, _cover_book(tmp_path, TABLE), RAW_TRANSLATIONS)
    assert export_check.main(['--projects-dir', str(root), '--anonymize']) == 0


def test_what_cannot_be_repaired_does_not_stop_the_rest(tmp_path):
    """A switch without default and a caption outside a table are left alone."""
    body = ('<div><caption>stray</caption></div><table><caption>T</caption><tr><td>x</td></tr>'
            '</table>' + _switch('<o:default>good</o:default>') + _switch(''))
    book = _cover_book(tmp_path, body, 'scripted switch svg')
    _, z = _export(tmp_path, _project(tmp_path, book, RAW_TRANSLATIONS), 'chinese-only')
    page = z.read('OEBPS/cover.xhtml').decode()
    assert '<div><caption>stray</caption></div><div>T</div><table>' in page
    assert '</table>good<o:switch>' in page
    opf = z.read(next(n for n in z.namelist() if n.endswith('.opf'))).decode()
    assert 'properties="scripted switch svg"' in opf


def test_only_the_repaired_page_loses_the_property(tmp_path):
    pages = {f'OEBPS/{n}.xhtml': ((n, f'{n}.xhtml', 'application/xhtml+xml', 'scripted switch svg'),
                                  PAGE.format(_switch(default)))
             for n, default in (('good', '<o:default>x</o:default>'), ('bad', ''))}
    book = _raw_book(tmp_path, extra=pages)
    _, z = _export(tmp_path, _project(tmp_path, book, RAW_TRANSLATIONS), 'chinese-only')
    opf = etree.fromstring(z.read(next(n for n in z.namelist() if n.endswith('.opf'))))
    properties = {e.get('id'): e.get('properties') for e in opf.iter('{*}item')}
    assert properties['good'] == 'scripted svg' and properties['bad'] == 'scripted switch svg'


@pytest.mark.parametrize('body, fmt, problem', [
    (_switch('<o:default>x</o:default>'), 'chinese-only', 'repaired pages differ'),
    (TABLE, 'chinese-only', 'repaired pages differ'),
    (TABLE, 'bilingual-vertical', 'members outside the allowed set differ'),
    ('<p>x</p>', 'chinese-only', 'members outside the allowed set differ')])
def test_export_check_sees_another_change(tmp_path, capsys, monkeypatch, body, fmt, problem):
    root = tmp_path / 'projects'
    root.mkdir()
    _project(root, _cover_book(tmp_path, body), RAW_TRANSLATIONS)
    _tamper(monkeypatch, _edit('OEBPS/cover.xhtml', b'Cover', b'Other'), (fmt,))
    assert export_check.main(['--projects-dir', str(root), '--anonymize']) == 1
    assert f'{fmt}: 1 {problem}' in capsys.readouterr().out
