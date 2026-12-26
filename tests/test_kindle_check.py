"""Tests for scripts/verify/kindle_check.py and its use in the export check."""

import re
import zipfile

import pytest

from scripts.verify import kindle_check
from tests.test_verify_scripts import _export_projects, _ExportCheckBase

CONTAINER = ('<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>'
             '<rootfile full-path="OPS/book.opf"/></rootfiles></container>')
CSS = ('/* .old { text-combine: horizontal } */ .plain { color: red }\n'
       '@media all { p.x > span.tcy, .up { -webkit-text-combine: horizontal } }\n'
       '.std { text-combine-upright: all } .num { text-combine-upright: digits 4 }')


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

    def test_compared_with_the_source(self, tmp_path, monkeypatch):
        """A cause the source has is not the export's, except the language."""
        found = {'source': ['ops_switch', 'long_text_combine', 'no_language'],
                 'export': ['ops_switch', 'no_language', 'svg_stretched']}
        monkeypatch.setattr(kindle_check, 'findings', lambda path: [
            (c, 'm', 1) for c in found['export' if '/exports/' in path else 'source']])
        root = _export_projects(tmp_path / 'projects', schema_1=False)
        lines = []
        monkeypatch.setattr('builtins.print', lambda *a: lines.append(a[0]))
        assert self._main(root) == 1
        assert ', Kindle causes kept from the source: long_text_combine, ops_switch; ' in lines[1]
        assert 'chinese-only: Kindle: no_language, svg_stretched;' in lines[1]
        assert lines[1].count('ops_switch') == 1
