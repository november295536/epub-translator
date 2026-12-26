"""Tests for the ZIP exporter (Phase 3). Books are raw ZIP archives with
invented text; every assertion reads the output members from the ZIP."""

import json
import os
import zipfile

import pytest
from click.testing import CliRunner
from lxml import etree

from src.core.migrate import migrate_project
from src.core.project import Issue, ProjectManager, SegmentStatus, sha256_file
from src.core.segmenter import Segmenter
import src.core.validation as validation
from src.epub import exporter
from src.epub.blocks import serialize
from src.epub.exporter import (
    AMBIGUOUS_SOURCE, BILINGUAL_CSS, CHAPTER_MISMATCH, CHAPTER_UNREADABLE, CODE_MARKUP,
    CHAPTER_DOCTYPE, FORMATS, NOT_WELL_FORMED, SCHEMA_1_MESSAGE, STRUCTURE_MISMATCH, ExportError,
    export_project,
)
from src.epub.extractor import EPUBExtractor, parse_xml
from tests.conftest import RAW_CHAPTER_ONE, RAW_CHAPTER_TWO, RAW_NAV, RAW_NCX, write_raw_epub, xhtml

XHTML_NS = '{http://www.w3.org/1999/xhtml}'
XML_LANG = '{http://www.w3.org/XML/1998/namespace}lang'
BILINGUAL = ('bilingual-horizontal', 'bilingual-vertical')


def _replace_language(epub, markup):
    """Rewrite the book with `markup` in place of its dc:language element."""
    with zipfile.ZipFile(epub) as src:
        members = [(i, src.read(i)) for i in src.infolist()]
    with zipfile.ZipFile(epub, 'w') as dst:
        for info, data in members:
            if info.filename == 'OEBPS/content.opf':
                assert b'<dc:language>en</dc:language>' in data
                data = data.replace(b'<dc:language>en</dc:language>', markup.encode())
            dst.writestr(info, data)


# Translations of the raw_epub fixture's segments (see test_segments_of_the_fixture)
RAW_TRANSLATIONS = {
    'one_seg0001': '<h1 id="c1">守燈人</h1>',
    'one_seg0002': ('<p class="first">米拉在黃昏爬上<em>螺旋</em>樓梯。</p>\n'
                    '身體下的一行文字。<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10">'
                    '<rect width="5" height="5"/></svg>\n歌的第一行\n歌的第二行\n歌的第三行'),
    'two_seg0001': '<h2>第二晚</h2>',
    'two_seg0002': '<p>港口的鐘響了兩次。</p>',
}


def _raw_book(tmp_path, chapters=None, nav=RAW_NAV, ncx=RAW_NCX, extra=None, version='3.0',
              name='book.epub'):
    """A raw EPUB: chapters maps an item id to (href under OEBPS/Text, XHTML)."""
    if chapters is None:
        chapters = {'one': ('one.xhtml', RAW_CHAPTER_ONE),
                    'two': ('chapter%20two.xhtml', RAW_CHAPTER_TWO)}
    items, members, spine = [], {}, []
    if nav is not None:
        items.append(('nav', 'nav.xhtml', 'application/xhtml+xml', 'nav'))
        members['OEBPS/nav.xhtml'] = nav
        spine.append('nav')
    if ncx is not None:
        items.append(('ncx', 'toc.ncx', 'application/x-dtbncx+xml', None))
        members['OEBPS/toc.ncx'] = ncx
    items.append(('css', 'Styles/book.css', 'text/css', None))
    members['OEBPS/Styles/book.css'] = 'p { margin: 0; }'
    for cid, (href, content) in chapters.items():
        items.append((cid, f'Text/{href}', 'application/xhtml+xml', None))
        members['OEBPS/Text/' + href.replace('%20', ' ')] = content
        spine.append(cid)
    for member, (item, content) in (extra or {}).items():
        if item is not None:
            items.append(item)
        members[member] = content
    return write_raw_epub(tmp_path / name, items, spine + spine[-1:], members, version=version)


def _project(tmp_path, epub, translations, statuses=None, name='proj', rules=1):
    """A schema 2 project of `epub` with the given translations (status
    translated unless `statuses` says otherwise), segmented by `rules`
    (default 1: a project created before Phase 6)."""
    ex = EPUBExtractor(epub)
    ex.load()
    segmenter = Segmenter(rules=rules)
    segments = [s for ch in ex.extract_chapters()
                for s in segmenter.segment_chapter(ch.id, ch.body)]
    project_dir = str(tmp_path / name)
    pm = ProjectManager(project_dir)
    pm.create(epub, 'T', 'A', segments, source_sha256=sha256_file(epub),
              segmentation=None if rules == 1 else rules)  # 1: no marker, as before
    for seg in pm.data.segments:
        if seg.segment_id in translations:
            pm.mark_translated(seg.segment_id, translations[seg.segment_id])
            if statuses and seg.segment_id in statuses:
                seg.status = statuses[seg.segment_id]
    pm.save()
    return project_dir


def _export(tmp_path, project_dir, fmt, name=None):
    out = str(tmp_path / (name or f'{fmt}.epub'))
    return export_project(project_dir, out, fmt), zipfile.ZipFile(out)


def _root(z, member):
    return parse_xml(z.read(member))


def _body(z, member):
    return _root(z, member).find(f'{XHTML_NS}body')


def _inner(el):
    """Serialization of an element's content."""
    out = serialize(el)
    return out[out.index('>') + 1:out.rindex('<')]


@pytest.fixture
def raw_project(tmp_path):
    return _project(tmp_path, _raw_book(tmp_path), RAW_TRANSLATIONS)


class TestFixture:

    def test_segments_of_the_fixture(self, raw_project):
        segments = ProjectManager(raw_project).load().segments
        assert [(s.segment_id, s.block_start, s.block_end) for s in segments] == [
            ('one_seg0001', 0, 1), ('one_seg0002', 1, 6),
            ('two_seg0001', 0, 1), ('two_seg0002', 1, 2)]


class TestArchive:

    @pytest.mark.parametrize('fmt', FORMATS)
    def test_mimetype_first_and_stored_members_once(self, tmp_path, raw_project, fmt):
        _, z = _export(tmp_path, raw_project, fmt)
        infos = z.infolist()
        assert infos[0].filename == 'mimetype'
        assert infos[0].compress_type == zipfile.ZIP_STORED
        assert z.read('mimetype') == b'application/epub+zip'
        names = [i.filename for i in infos]
        assert len(names) == len(set(names))
        src = zipfile.ZipFile(ProjectManager(raw_project).load().epub_path)
        expected = src.namelist() + (['OEBPS/bilingual.css'] if fmt in BILINGUAL else [])
        assert names == expected

    @pytest.mark.parametrize('fmt', FORMATS)
    def test_members_outside_the_allowed_set_identical(self, tmp_path, fmt):
        extra = {'OEBPS/Images/pic.png': (('pic', 'Images/pic.png', 'image/png', None),
                                          b'\x89PNG invented bytes'),
                 'OEBPS/Text/three.xhtml': (('three', 'Text/three.xhtml',
                                             'application/xhtml+xml', None),
                                            xhtml('<p>Never translated.</p>'))}
        epub = _raw_book(tmp_path, extra=extra)
        project_dir = _project(tmp_path, epub, RAW_TRANSLATIONS)
        _, z = _export(tmp_path, project_dir, fmt)
        src = zipfile.ZipFile(epub)
        allowed = {'OEBPS/Text/one.xhtml', 'OEBPS/Text/chapter two.xhtml',
                   'OEBPS/content.opf', 'OEBPS/toc.ncx', 'OEBPS/nav.xhtml', 'mimetype'}
        for info in src.infolist():
            if info.filename not in allowed:
                assert z.read(info.filename) == src.read(info.filename), info.filename
                assert z.getinfo(info.filename).compress_type == info.compress_type
        assert z.read('OEBPS/Text/one.xhtml') != src.read('OEBPS/Text/one.xhtml')

    def test_stored_member_stays_stored(self, tmp_path):
        epub = _raw_book(tmp_path)
        path = str(tmp_path / 'stored.epub')
        with zipfile.ZipFile(epub) as src, zipfile.ZipFile(path, 'w') as dst:
            for info in src.infolist():
                dst.writestr(info.filename, src.read(info.filename),
                             compress_type=zipfile.ZIP_STORED)
        project_dir = _project(tmp_path, path, RAW_TRANSLATIONS)
        _, z = _export(tmp_path, project_dir, 'chinese-only')
        assert z.getinfo('OEBPS/Styles/book.css').compress_type == zipfile.ZIP_STORED
        assert z.getinfo('OEBPS/Text/one.xhtml').compress_type == zipfile.ZIP_DEFLATED

    def test_duplicate_member_written_once(self, tmp_path):
        epub = _raw_book(tmp_path)
        with zipfile.ZipFile(epub, 'a') as z:
            with pytest.warns(UserWarning):
                z.writestr('OEBPS/Styles/book.css', 'p { margin: 1em; }')
        project_dir = _project(tmp_path, epub, RAW_TRANSLATIONS)
        _, z = _export(tmp_path, project_dir, 'chinese-only')
        names = z.namelist()
        assert names.count('OEBPS/Styles/book.css') == 1
        assert z.read('OEBPS/Styles/book.css') == b'p { margin: 1em; }'

    def test_missing_mimetype_written(self, tmp_path):
        epub = _raw_book(tmp_path)
        path = str(tmp_path / 'nomime.epub')
        with zipfile.ZipFile(epub) as src, zipfile.ZipFile(path, 'w') as dst:
            for info in src.infolist():
                if info.filename != 'mimetype':
                    dst.writestr(info, src.read(info.filename))
        project_dir = _project(tmp_path, path, RAW_TRANSLATIONS)
        _, z = _export(tmp_path, project_dir, 'chinese-only')
        assert z.infolist()[0].filename == 'mimetype'
        assert z.read('mimetype') == b'application/epub+zip'

    def test_output_directory_created_and_no_temporary_file(self, tmp_path, raw_project):
        out = tmp_path / 'nested' / 'dir' / 'out.epub'
        export_project(raw_project, str(out), 'chinese-only')
        assert os.listdir(out.parent) == ['out.epub']

    def test_failed_write_leaves_nothing(self, tmp_path, raw_project, monkeypatch):
        out = tmp_path / 'out'
        out.mkdir()

        def boom(*a, **k):
            raise RuntimeError('disk full')
        monkeypatch.setattr(exporter.os, 'replace', boom)
        with pytest.raises(RuntimeError):
            export_project(raw_project, str(out / 'x.epub'), 'chinese-only')
        assert os.listdir(out) == []

    def test_project_files_untouched(self, tmp_path, raw_project):
        before = sorted(os.listdir(raw_project))
        data = open(os.path.join(raw_project, 'project.json'), 'rb').read()
        _export(tmp_path, raw_project, 'bilingual-horizontal')
        assert sorted(os.listdir(raw_project)) == before
        assert open(os.path.join(raw_project, 'project.json'), 'rb').read() == data


class TestChineseOnly:

    def test_chapter_filled_in_place(self, tmp_path, raw_project):
        _, z = _export(tmp_path, raw_project, 'chinese-only')
        body = _body(z, 'OEBPS/Text/one.xhtml')
        assert _inner(body) == (
            '<h1 id="c1">守燈人</h1><p class="first">米拉在黃昏爬上<em>螺旋</em>樓梯。</p>'
            '身體下的一行文字。<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10">'
            '<rect width="5" height="5"/></svg><div class="verse">歌的第一行<br/>歌的第二行<br/>'
            '歌的第三行</div>')

    def test_head_unchanged(self, tmp_path, raw_project):
        _, z = _export(tmp_path, raw_project, 'chinese-only')
        src = parse_xml(RAW_CHAPTER_ONE.encode())
        assert serialize(_root(z, 'OEBPS/Text/one.xhtml')[0]) == serialize(src[0])

    def test_language(self, tmp_path, raw_project):
        _, z = _export(tmp_path, raw_project, 'chinese-only')
        root = _root(z, 'OEBPS/Text/one.xhtml')
        assert root.get(XML_LANG) == 'zh-TW' and root.get('lang') == 'zh-TW'
        opf = z.read('OEBPS/content.opf').decode()
        assert '<dc:language>zh-TW</dc:language>' in opf and '>en<' not in opf

    def test_explicit_source_language_rewritten(self, tmp_path):
        chapter = xhtml('<p lang="en-GB">Plain <span xml:lang="EN">words</span> here.</p>'
                        '<p lang="fr">Bonjour le monde.</p>')
        epub = _raw_book(tmp_path, {'c': ('c.xhtml', chapter)}, nav=None, ncx=None)
        project_dir = _project(tmp_path, epub, {
            'c_seg0001': '<p lang="en-GB">普通<span xml:lang="EN">字</span>。</p>\n'
                         '<p lang="fr">你好。</p>'})
        _, z = _export(tmp_path, project_dir, 'chinese-only')
        assert _inner(_body(z, 'OEBPS/Text/c.xhtml')) == (
            '<p lang="zh-TW">普通<span xml:lang="zh-TW">字</span>。</p><p lang="fr">你好。</p>')

    def test_epub2_root_gets_only_xml_lang(self, tmp_path):
        epub = _raw_book(tmp_path, version='2.0')
        project_dir = _project(tmp_path, epub, RAW_TRANSLATIONS)
        _, z = _export(tmp_path, project_dir, 'chinese-only')
        root = _root(z, 'OEBPS/Text/one.xhtml')
        assert root.get(XML_LANG) == 'zh-TW' and root.get('lang') is None

    @pytest.mark.parametrize('lang', ['en', 'fr'])  # fr: not rewritten as a source language
    def test_existing_root_lang_set_in_epub2(self, tmp_path, lang):
        chapter = RAW_CHAPTER_TWO.replace('<html ', f'<html lang="{lang}" ')
        epub = _raw_book(tmp_path, {'two': ('two.xhtml', chapter)}, nav=None, ncx=None,
                         version='2.0')
        project_dir = _project(tmp_path, epub, {'two_seg0001': '<h2>晚</h2>'})
        _, z = _export(tmp_path, project_dir, 'chinese-only')
        assert _root(z, 'OEBPS/Text/two.xhtml').get('lang') == 'zh-TW'

    def test_untranslated_chapter_and_package_kept(self, tmp_path):
        epub = _raw_book(tmp_path)
        project_dir = _project(tmp_path, epub, {})
        report, z = _export(tmp_path, project_dir, 'chinese-only')
        src = zipfile.ZipFile(epub)
        assert [z.read(n) for n in src.namelist()] == [src.read(n) for n in src.namelist()]
        assert report.chapters == [] and report.untranslated == 4

    def test_attributes_from_the_source_element(self, tmp_path, raw_project):
        _, z = _export(tmp_path, raw_project, 'chinese-only')
        p = _body(z, 'OEBPS/Text/one.xhtml')[1]
        assert dict(p.attrib) == {'class': 'first'}

    def test_xhtml_10_doctype_gets_no_meta(self, tmp_path):
        doctype = ('<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.0 Strict//EN" '
                   '"http://www.w3.org/TR/xhtml1/DTD/xhtml1-strict.dtd">\n')
        chapter = RAW_CHAPTER_TWO.replace('\n<html', '\n' + doctype + '<!-- kept -->\n<html', 1)
        epub = _raw_book(tmp_path, {'two': ('two.xhtml', chapter)}, nav=None, ncx=None)
        project_dir = _project(tmp_path, epub, {'two_seg0001': '<h2>晚</h2>'})
        _, z = _export(tmp_path, project_dir, 'chinese-only')
        out = z.read('OEBPS/Text/two.xhtml').decode()
        assert '<meta' not in out
        assert out.startswith('<?xml version="1.0" encoding="utf-8"?>\n' + doctype
                              + '<!-- kept -->\n<html')


class TestBilingual:

    @pytest.mark.parametrize('fmt', BILINGUAL)
    def test_rows_per_block(self, tmp_path, raw_project, fmt):
        _, z = _export(tmp_path, raw_project, fmt)
        cls = {'bilingual-horizontal': 'bilingual-container',
               'bilingual-vertical': 'bilingual-vertical'}[fmt]
        body = _body(z, 'OEBPS/Text/one.xhtml')

        def row(original, translation, lang=' xml:lang="zh-TW" lang="zh-TW"'):
            return (f'<div class="{cls}"><div class="original">{original}</div>'
                    f'<div class="translation"{lang}>{translation}</div></div>')
        svg = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10">'
               '<rect width="5" height="5"/></svg>')
        assert _inner(body) == ''.join([
            row('<h1 id="c1">The Lantern Keeper</h1>',
                '<h1 xml:lang="zh-TW" lang="zh-TW">守燈人</h1>', ''),
            row('<p class="first">Mira climbed the <em>spiral</em> stairs at dusk.</p>',
                '<p class="first" xml:lang="zh-TW" lang="zh-TW">米拉在黃昏爬上<em>螺旋</em>'
                '樓梯。</p>', ''),
            row('<!-- editor note: check spelling -->A line of bare text under the body.' + svg,
                '身體下的一行文字。' + svg),
            '<div class="verse">',
            row('First line of the song', '歌的第一行'), '<br/>',
            row('Second line of the song', '歌的第二行'), '<br/>',
            row('Third line of the song', '歌的第三行'),
            '</div>'])

    @pytest.mark.parametrize('fmt', BILINGUAL)
    def test_identity_ids_only_on_the_original(self, tmp_path, fmt):
        chapter = xhtml('<p id="p1" class="x">See <a id="r1" href="#n1">note</a>.</p>'
                        '<p id="n1"><a name="anchor"/>The note text.</p>')
        epub = _raw_book(tmp_path, {'c': ('c.xhtml', chapter)}, nav=None, ncx=None)
        project_dir = _project(tmp_path, epub, {
            'c_seg0001': '<p id="p1" class="x">見<a id="r1" href="#n1">註</a>。</p>\n'
                         '<p id="n1"><a name="anchor"/>註文。</p>'})
        _, z = _export(tmp_path, project_dir, fmt)
        root = _root(z, 'OEBPS/Text/c.xhtml')
        ids = [e.get('id') for e in root.iter() if e.get('id')]
        assert ids == ['p1', 'r1', 'n1']
        names = [e.get('name') for e in root.iter() if e.get('name')]
        assert names == ['anchor']
        copies = root.findall(f'.//{XHTML_NS}div[@class="translation"]')
        assert [c[0].get(XML_LANG) for c in copies] == ['zh-TW', 'zh-TW']
        assert copies[0][0].get('class') == 'x'
        assert copies[0][0][0].get('href') == '#n1'

    @pytest.mark.parametrize('fmt', BILINGUAL)
    def test_stylesheet_added_registered_and_linked(self, tmp_path, raw_project, fmt):
        _, z = _export(tmp_path, raw_project, fmt)
        assert z.read('OEBPS/bilingual.css').decode() == BILINGUAL_CSS
        opf = z.read('OEBPS/content.opf').decode()
        assert ('<item id="bilingual-css" href="bilingual.css" media-type="text/css"/>'
                '</manifest>') in opf
        assert '<dc:language>en</dc:language>' in opf
        for member in ('OEBPS/Text/one.xhtml', 'OEBPS/Text/chapter two.xhtml'):
            head = _root(z, member)[0]
            assert serialize(head[-1]) == ('<link rel="stylesheet" type="text/css" '
                                           'href="../bilingual.css"/>')
        src = parse_xml(RAW_CHAPTER_ONE.encode())
        head = _root(z, 'OEBPS/Text/one.xhtml')[0]
        assert [serialize(e) for e in head[:-1]] == [serialize(e) for e in src[0]]
        assert _root(z, 'OEBPS/Text/one.xhtml').get(XML_LANG) is None

    def test_stylesheet_name_and_id_do_not_collide(self, tmp_path):
        extra = {'OEBPS/bilingual.css': (('bilingual-css', 'bilingual.css', 'text/css', None),
                                         'p {}'),
                 'OEBPS/Bilingual-2.css': (('x', 'Bilingual-2.css', 'text/css', None), 'p {}'),
                 'OEBPS/other.css': (('bilingual-css-2', 'other.css', 'text/css', None), 'p {}')}
        epub = _raw_book(tmp_path, extra=extra)
        project_dir = _project(tmp_path, epub, RAW_TRANSLATIONS)
        _, z = _export(tmp_path, project_dir, 'bilingual-vertical')
        assert z.read('OEBPS/bilingual.css') == b'p {}'
        assert z.read('OEBPS/bilingual-3.css').decode() == BILINGUAL_CSS
        assert ('<item id="bilingual-css-3" href="bilingual-3.css" media-type="text/css"/>'
                in z.read('OEBPS/content.opf').decode())

    def test_stylesheet_href_relative_and_encoded(self, tmp_path):
        epub = write_raw_epub(
            tmp_path / 'b.epub',
            [('c', '../My%20Text/c.xhtml', 'application/xhtml+xml', None)], ['c'],
            {'My Text/c.xhtml': xhtml('<p>Words here.</p>')}, opf_path='OPS/content.opf')
        project_dir = _project(tmp_path, epub, {'c_seg0001': '<p>字。</p>'})
        _, z = _export(tmp_path, project_dir, 'bilingual-horizontal')
        head = _root(z, 'My Text/c.xhtml')[0]
        assert head[-1].get('href') == '../OPS/bilingual.css'
        assert 'OPS/bilingual.css' in z.namelist()

    def test_head_created_when_missing(self, tmp_path):
        chapter = ('<?xml version="1.0" encoding="utf-8"?>\n<html xmlns="http://www.w3.org/1999/'
                   'xhtml"><body><p>Words here.</p></body></html>')
        epub = _raw_book(tmp_path, {'c': ('c.xhtml', chapter)}, nav=None, ncx=None)
        project_dir = _project(tmp_path, epub, {'c_seg0001': '<p>字。</p>'})
        _, z = _export(tmp_path, project_dir, 'bilingual-vertical')
        root = _root(z, 'OEBPS/Text/c.xhtml')
        assert serialize(root[0]) == ('<head><link rel="stylesheet" type="text/css" '
                                      'href="../bilingual.css"/></head>')

    def test_no_stylesheet_when_nothing_translated(self, tmp_path):
        epub = _raw_book(tmp_path)
        project_dir = _project(tmp_path, epub, {})
        _, z = _export(tmp_path, project_dir, 'bilingual-horizontal')
        assert 'OEBPS/bilingual.css' not in z.namelist()
        src = zipfile.ZipFile(epub)
        assert z.read('OEBPS/content.opf') == src.read('OEBPS/content.opf')

    def test_epub2_copy_gets_only_xml_lang(self, tmp_path):
        epub = _raw_book(tmp_path, version='2.0')
        project_dir = _project(tmp_path, epub, RAW_TRANSLATIONS)
        _, z = _export(tmp_path, project_dir, 'bilingual-horizontal')
        copies = _root(z, 'OEBPS/Text/chapter two.xhtml').findall(
            f'.//{XHTML_NS}div[@class="translation"]')
        assert [(c[0].get(XML_LANG), c[0].get('lang')) for c in copies] == [('zh-TW', None)] * 2

    def test_copy_source_language_rewritten(self, tmp_path):
        chapter = xhtml('<p lang="en" class="k">Plain words.</p>')
        epub = _raw_book(tmp_path, {'c': ('c.xhtml', chapter)}, nav=None, ncx=None)
        project_dir = _project(tmp_path, epub, {'c_seg0001': '<p lang="en" class="k">字。</p>'})
        _, z = _export(tmp_path, project_dir, 'bilingual-horizontal')
        copy = _root(z, 'OEBPS/Text/c.xhtml').find(f'.//{XHTML_NS}div[@class="translation"]')[0]
        assert dict(copy.attrib) == {'lang': 'zh-TW', 'class': 'k', XML_LANG: 'zh-TW'}


class TestSvg:

    @pytest.mark.parametrize('fmt', FORMATS)
    def test_viewbox_case_kept(self, tmp_path, fmt):
        chapter = xhtml('<div class="fig"><svg xmlns="http://www.w3.org/2000/svg" '
                        'xmlns:xlink="http://www.w3.org/1999/xlink" viewBox="0 0 4 4" '
                        'preserveAspectRatio="xMidYMid meet"><image xlink:href="a.png"/></svg></div>'
                        '<p>Caption words.</p>')
        epub = _raw_book(tmp_path, {'c': ('c.xhtml', chapter)}, nav=None, ncx=None)
        project_dir = _project(tmp_path, epub, {'c_seg0001': '<p>圖說。</p>'})
        _, z = _export(tmp_path, project_dir, fmt)
        out = z.read('OEBPS/Text/c.xhtml').decode()
        assert 'viewBox="0 0 4 4" preserveAspectRatio="xMidYMid meet"' in out
        assert 'viewbox' not in out and 'xlink:href="a.png"' in out


class TestReducedCheck:
    """Segments failing the reduced structural check stay in the original."""

    CHAPTER = xhtml('<p>Alpha words.</p><p>Beta words.</p>')

    def _kept(self, tmp_path, translation, chapter=None, fmt='chinese-only'):
        epub = _raw_book(tmp_path, {'c': ('c.xhtml', chapter or self.CHAPTER)},
                         nav=None, ncx=None)
        project_dir = _project(tmp_path, epub, {'c_seg0001': translation})
        report, z = _export(tmp_path, project_dir, fmt)
        return report, z, epub

    @pytest.mark.parametrize('translation, reason', [
        ('<p>甲。</p>\n<p>乙。', NOT_WELL_FORMED),
        ('<p>甲&nbsp;。</p>\n<p>乙。</p>', NOT_WELL_FORMED),
        ('<p>甲。</p>', STRUCTURE_MISMATCH),                       # one block fewer
        ('<p>甲。</p><p>乙。</p><p>丙。</p>', STRUCTURE_MISMATCH),  # one more
        ('<p>甲。</p>\n<div>乙。</div>', STRUCTURE_MISMATCH),       # other tag
        ('<p>甲。</p>\n乙。', STRUCTURE_MISMATCH),                  # run for an element
        ('<p>甲。</p>\n<p>乙。</p>\n多出的字', STRUCTURE_MISMATCH),  # text outside
        ('<p>甲。</p><br/><p>乙。</p>', STRUCTURE_MISMATCH),        # top-level <br>
        ('甲。乙。', STRUCTURE_MISMATCH),
    ])
    @pytest.mark.parametrize('fmt', FORMATS)
    def test_kept_original_and_reported(self, tmp_path, translation, reason, fmt):
        report, z, epub = self._kept(tmp_path, translation, fmt=fmt)
        assert [(c.chapter_id, c.translated, c.kept) for c in report.chapters] == [
            ('c', 0, [('c_seg0001', reason)])]
        src = zipfile.ZipFile(epub)
        assert z.read('OEBPS/Text/c.xhtml') == src.read('OEBPS/Text/c.xhtml')
        assert z.read('OEBPS/content.opf') == src.read('OEBPS/content.opf')

    def test_whitespace_and_comments_between_blocks_accepted(self, tmp_path):
        report, z, _ = self._kept(tmp_path, '\n <!-- x --> <p>甲。</p>\n\n<?pi x?><p>乙。</p>\n')
        assert report.translated == 1
        assert _inner(_body(z, 'OEBPS/Text/c.xhtml')) == '<p>甲。</p><p>乙。</p>'

    def test_run_wrapped_in_a_paragraph_kept(self, tmp_path):
        chapter = xhtml('<div class="v">Line one<br/>Line two</div>')
        report, _, _ = self._kept(tmp_path, '<p>一</p>\n<p>二</p>', chapter)
        assert report.reasons() == {STRUCTURE_MISMATCH: 1}

    @pytest.mark.parametrize('translation, expected', [
        ('第一行\n第二<em>行</em>', '第一行<br/>第二<em>行</em>'),
        ('  第一行 \n\n 第二<em>行</em>\n', ' 第一行 <br/> 第二<em>行</em>'),
    ])
    def test_br_runs_split_at_newlines(self, tmp_path, translation, expected):
        chapter = xhtml('<div class="v">Line one<br/>Line <em>two</em></div>')
        report, z, _ = self._kept(tmp_path, translation, chapter)
        assert report.translated == 1
        div = _body(z, 'OEBPS/Text/c.xhtml')[0]
        assert div.get('class') == 'v'
        assert ''.join(_inner(div).split('\n')).strip() == expected.strip()

    @pytest.mark.parametrize('translation', ['第一行第二行', '一\n二\n三', '一\n<em>二</em>\n三',
                                             '一\n\n   \n'])
    def test_br_runs_need_one_line_each(self, tmp_path, translation):
        chapter = xhtml('<div class="v">Line one<br/>Line <em>two</em></div>')
        report, _, _ = self._kept(tmp_path, translation, chapter)
        assert report.reasons() == {STRUCTURE_MISMATCH: 1}

    def test_newline_inside_an_inline_element_does_not_split(self, tmp_path):
        chapter = xhtml('<div class="v">Line <em>one</em><br/>Line two</div>')
        report, z, _ = self._kept(tmp_path, '第一<em>行\n還是</em>第一\n第二行', chapter)
        assert report.translated == 1
        assert _inner(_body(z, 'OEBPS/Text/c.xhtml')[0]) == '第一<em>行\n還是</em>第一<br/>第二行'

    def test_single_run_keeps_its_newlines(self, tmp_path):
        chapter = xhtml('<p>Lead.</p>Bare\ntext here.<p>End.</p>')
        report, z, _ = self._kept(tmp_path, '<p>引。</p>\n裸\n文。\n<p>完。</p>', chapter)
        assert report.translated == 1
        assert _inner(_body(z, 'OEBPS/Text/c.xhtml')) == '<p>引。</p>\n裸\n文。\n<p>完。</p>'

    def test_ambiguous_source_kept(self, tmp_path):
        # two runs, the first with a newline of its own: the stored HTML does
        # not split into its blocks, whatever the translation
        chapter = xhtml('<div class="v">Line\none<br/>Line two</div>')
        report, _, _ = self._kept(tmp_path, '第一行\n第二行', chapter)
        assert report.reasons() == {AMBIGUOUS_SOURCE: 1}

    def test_runs_and_elements_mixed(self, tmp_path):
        chapter = xhtml('<div><p>Head words.</p>First run<br/>Second run<p>Tail words.</p>'
                        'Last run</div>')
        report, z, _ = self._kept(tmp_path, '<p>首。</p>\n一\n二\n<p>尾。</p>\n末', chapter)
        assert report.translated == 1
        # the newlines that split the runs are not kept; a single run keeps its text
        assert _inner(_body(z, 'OEBPS/Text/c.xhtml')[0]) == (
            '<p>首。</p>一<br/>二<p>尾。</p>\n末')

    def test_inline_attributes_must_match_the_source(self, tmp_path):
        # Phase 4: every attribute-bearing element keeps its attributes
        chapter = xhtml('<p class="s">A <a href="x.xhtml" class="k">link</a> here.</p>')
        report, _, _ = self._kept(tmp_path, '<p class="s">一個<a href="x.xhtml">連結</a>。</p>',
                                  chapter)
        assert report.reasons() == {'key_mismatch': 1}
        report, z, _ = self._kept(
            tmp_path, '<p class="s">一個<a href="x.xhtml" class="k">連結</a>。</p>', chapter)
        assert _inner(_body(z, 'OEBPS/Text/c.xhtml')) == (
            '<p class="s">一個<a href="x.xhtml" class="k">連結</a>。</p>')

    def test_epub_prefix_in_translation_parses(self, tmp_path):
        chapter = xhtml('<p>See <span epub:type="noteref">1</span> here.</p>')
        report, z, _ = self._kept(
            tmp_path, '<p>見<span epub:type="noteref">1</span>。</p>', chapter)
        assert report.translated == 1
        assert 'epub:type="noteref"' in z.read('OEBPS/Text/c.xhtml').decode()

    def test_one_failing_segment_does_not_stop_the_chapter(self, tmp_path):
        chapter = xhtml('<h1>Title words</h1><p>Body words.</p>')
        epub = _raw_book(tmp_path, {'c': ('c.xhtml', chapter)}, nav=None, ncx=None)
        project_dir = _project(tmp_path, epub, {'c_seg0001': '<h1>標題',
                                                'c_seg0002': '<p>內文。</p>'})
        report, z = _export(tmp_path, project_dir, 'chinese-only')
        assert [(c.translated, c.kept) for c in report.chapters] == [
            (1, [('c_seg0001', NOT_WELL_FORMED)])]
        assert _inner(_body(z, 'OEBPS/Text/c.xhtml')) == '<h1>Title words</h1><p>內文。</p>'


class TestChapterVerification:

    def _project(self, tmp_path, change):
        epub = _raw_book(tmp_path)
        project_dir = _project(tmp_path, epub, RAW_TRANSLATIONS)
        path = os.path.join(project_dir, 'project.json')
        raw = json.load(open(path, encoding='utf-8'))
        change(raw['segments'])
        json.dump(raw, open(path, 'w', encoding='utf-8'))
        return project_dir, epub

    @pytest.mark.parametrize('change', [
        lambda s: s[1]['fingerprints'].__setitem__(0, '0' * 16),
        lambda s: s[1].__setitem__('block_end', 5),
        lambda s: s[1].__setitem__('block_end', 7),
        lambda s: s[0].__setitem__('block_start', None),
        lambda s: s[0].__setitem__('block_start', True),
        lambda s: s[1].__setitem__('block_start', 0),
        lambda s: s.pop(0),
    ])
    @pytest.mark.parametrize('fmt', FORMATS)
    def test_mismatched_chapter_kept_and_reported(self, tmp_path, change, fmt):
        project_dir, epub = self._project(tmp_path, change)
        report, z = _export(tmp_path, project_dir, fmt)
        one = next(c for c in report.chapters if c.chapter_id == 'one')
        assert one.translated == 0
        assert {r for _, r in one.kept} == {CHAPTER_MISMATCH}
        src = zipfile.ZipFile(epub)
        assert z.read('OEBPS/Text/one.xhtml') == src.read('OEBPS/Text/one.xhtml')
        two = next(c for c in report.chapters if c.chapter_id == 'two')
        assert (two.translated, two.kept) == (2, [])  # one bad chapter never fails the export

    def test_chapter_not_in_the_spine(self, tmp_path):
        def change(segments):
            for s in segments[:2]:
                s['chapter_id'] = 'gone'
        project_dir, _ = self._project(tmp_path, change)
        report, _ = _export(tmp_path, project_dir, 'chinese-only')
        assert [(c.chapter_id, c.translated, c.kept) for c in report.chapters] == [
            ('gone', 0, [('one_seg0001', CHAPTER_UNREADABLE), ('one_seg0002', CHAPTER_UNREADABLE)]),
            ('two', 2, [])]

    @pytest.mark.parametrize('content', [b'<html><body><p>broken', b'<html/>',
                                         b'<!DOCTYPE html [<!ENTITY e "x">]><html xmlns='
                                         b'"http://www.w3.org/1999/xhtml"><body><p>&e;</p>'
                                         b'</body></html>'])
    def test_unreadable_chapter_kept(self, tmp_path, content):
        epub = _raw_book(tmp_path)
        project_dir = _project(tmp_path, epub, RAW_TRANSLATIONS)
        damaged = str(tmp_path / 'damaged.epub')
        with zipfile.ZipFile(epub) as src, zipfile.ZipFile(damaged, 'w') as dst:
            for info in src.infolist():
                data = content if info.filename == 'OEBPS/Text/one.xhtml' else src.read(info)
                dst.writestr(info, data)
        os.replace(damaged, epub)
        pm = ProjectManager(project_dir)
        pm.load()
        pm.data.source_sha256 = sha256_file(epub)
        pm.save()
        report, z = _export(tmp_path, project_dir, 'chinese-only')
        assert report.chapters[0].kept == [('one_seg0001', CHAPTER_UNREADABLE),
                                           ('one_seg0002', CHAPTER_UNREADABLE)]
        assert z.read('OEBPS/Text/one.xhtml') == content
        assert report.chapters[1].translated == 2


class TestCode:

    def _code(self, tmp_path, chapter, translation, fmt='chinese-only'):
        epub = _raw_book(tmp_path, {'c': ('c.xhtml', xhtml(chapter))}, nav=None, ncx=None)
        project_dir = _project(tmp_path, epub, {'c_seg0001': translation})
        report, z = _export(tmp_path, project_dir, fmt)
        return report, _body(z, 'OEBPS/Text/c.xhtml'), z, epub

    @pytest.mark.parametrize('chapter, expected', [
        ('<pre class="c"><code># one\nx = 1\n</code></pre>',
         '<pre class="c"><code># 一 &lt;&amp;&gt;\nx = 1\n</code></pre>'),
        ('<pre># one\nx = 1\n</pre>', '<pre># 一 &lt;&amp;&gt;\nx = 1\n</pre>'),
        ('<code># one\nx = 1\n</code>', '<code># 一 &lt;&amp;&gt;\nx = 1\n</code>'),
        (' <code># one\nx = 1\n</code> ', '<code># 一 &lt;&amp;&gt;\nx = 1\n</code>'),
    ])
    def test_code_text_filled(self, tmp_path, chapter, expected):
        # Phase 4: comment lines translated, the code unchanged
        report, body, _, _ = self._code(tmp_path, chapter, '# 一 <&>\nx = 1\n')
        assert report.translated == 1
        assert _inner(body) == expected

    @pytest.mark.parametrize('fmt', BILINGUAL)
    def test_code_bilingual_copy(self, tmp_path, fmt):
        report, body, _, _ = self._code(tmp_path, '<pre id="k"><code># one\nx = 1</code></pre>',
                                        '# 一\nx = 1', fmt)
        copy = body.find(f'.//{XHTML_NS}div[@class="translation"]')[0]
        assert serialize(copy) == ('<pre xml:lang="zh-TW" lang="zh-TW"><code># 一\nx = 1'
                                   '</code></pre>')

    @pytest.mark.parametrize('fmt', FORMATS)
    def test_identical_code_left_alone_once(self, tmp_path, fmt):
        report, _, z, epub = self._code(tmp_path, '<pre><code>x = 1</code></pre>', 'x = 1', fmt)
        assert report.translated == 1 and report.reasons() == {}
        src = zipfile.ZipFile(epub)
        assert z.read('OEBPS/Text/c.xhtml') == src.read('OEBPS/Text/c.xhtml')

    @pytest.mark.parametrize('chapter', [
        '<pre><code><span class="k">def</span> f():  # one</code></pre>',
        '<pre>x = 1<code>y</code></pre>',
        '<pre><code>a</code><code>b</code></pre>',
        '<pre>lead <code>x = 1  # one</code></pre>',
        '<pre> <code>x = 1  # one</code> </pre>',   # stored text != the target's text
        '<pre><code>x = 1  # one</code> trail</pre>',
    ])
    def test_code_with_markup_kept(self, tmp_path, chapter):
        report, _, z, epub = self._code(tmp_path, chapter, 'def f():  # 一')
        assert report.reasons() == {CODE_MARKUP: 1}
        src = zipfile.ZipFile(epub)
        assert z.read('OEBPS/Text/c.xhtml') == src.read('OEBPS/Text/c.xhtml')

    def test_code_segment_on_a_text_block_kept(self, tmp_path):
        epub = _raw_book(tmp_path, {'c': ('c.xhtml', xhtml('<pre>x = 1</pre>'))},
                         nav=None, ncx=None)
        project_dir = _project(tmp_path, epub, {'c_seg0001': 'y = 2'})
        path = os.path.join(project_dir, 'project.json')
        raw = json.load(open(path, encoding='utf-8'))
        raw['segments'][0]['segment_type'] = 'text'
        json.dump(raw, open(path, 'w', encoding='utf-8'))
        report, _ = _export(tmp_path, project_dir, 'chinese-only')
        assert report.reasons() == {STRUCTURE_MISMATCH: 1}
        assert exporter._code_piece is not None

    def test_code_type_on_a_paragraph_kept(self, tmp_path):
        epub = _raw_book(tmp_path, {'c': ('c.xhtml', xhtml('<p>Words here.</p>'))},
                         nav=None, ncx=None)
        project_dir = _project(tmp_path, epub, {'c_seg0001': '<p>字。</p>'})
        path = os.path.join(project_dir, 'project.json')
        raw = json.load(open(path, encoding='utf-8'))
        raw['segments'][0]['segment_type'] = 'code'
        json.dump(raw, open(path, 'w', encoding='utf-8'))
        report, _ = _export(tmp_path, project_dir, 'chinese-only')
        assert report.reasons() == {STRUCTURE_MISMATCH: 1}


class TestToc:

    NAV = xhtml('<nav epub:type="toc"><ol>'
                '<li><a href="Text/one.xhtml">One</a></li>'
                '<li><a href="Text/one.xhtml#s2"><span>Two</span></a></li>'
                '<li><a href="Text/one.xhtml#plain">Three</a></li>'
                '<li><a href="Text/one.xhtml#nowhere">Four</a></li>'
                '<li><a href="Text/one.xhtml#box">Five</a></li>'
                '<li><a href="http://example.invalid/x#s2">Six</a></li>'
                '<li><a href="Text/two.xhtml">Seven</a></li>'
                '<li><a>Eight</a></li>'
                '</ol></nav><p><a href="Text/one.xhtml">Outside a nav</a></p>',
                head='<title>Contents</title>')
    NCX = ('<?xml version="1.0" encoding="utf-8"?>\n'
           '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1"><navMap>'
           '<navPoint id="a"><navLabel><text>One</text></navLabel>'
           '<content src="Text/one.xhtml"/>'
           '<navPoint id="b"><navLabel><text>Two</text></navLabel>'
           '<content src="Text/one.xhtml#s2"/></navPoint></navPoint>'
           '<navPoint id="c"><navLabel><text>Three</text></navLabel>'
           '<content src="Text/one.xhtml#plain"/></navPoint>'
           '<navPoint id="d"><navLabel><text>Seven</text></navLabel>'
           '<content src="Text/two.xhtml"/></navPoint>'
           '<navPoint id="e"><navLabel/><content src="Text/one.xhtml"/></navPoint>'
           '</navMap><pageList><pageTarget id="p1" type="normal" value="1">'
           '<navLabel><text>1</text></navLabel><content src="Text/one.xhtml#s2"/>'
           '</pageTarget></pageList></ncx>')
    ONE = xhtml('<h1>First Part</h1><p id="plain">Plain words.</p>'
                '<div class="h" id="box"><h2 id="s2"><a id="inner"/>Second <em>Part</em></h2></div>'
                '<p>More words.</p><header><h3>Third Part</h3></header>')
    TWO = xhtml('<h2>Other File</h2>')
    ONE_TRANSLATED = {'one_seg0001': '<h1>第一部</h1>',
                      'one_seg0002': '<p id="plain">普通的字。</p>',
                      'one_seg0003': '<h2 id="s2"><a id="inner"/>第二<em>部</em></h2>',
                      'one_seg0004': '<p>更多。</p>\n<header><h3>第三部</h3></header>'}

    def _toc(self, tmp_path, translations, fmt='chinese-only'):
        epub = _raw_book(tmp_path, {'one': ('one.xhtml', self.ONE),
                                    'two': ('two.xhtml', self.TWO)},
                         nav=self.NAV, ncx=self.NCX)
        project_dir = _project(tmp_path, epub, translations)
        _, z = _export(tmp_path, project_dir, fmt)
        nav = [_inner(a) for a in _root(z, 'OEBPS/nav.xhtml').iter(f'{XHTML_NS}a')]
        ncx = [''.join(t.itertext()) for t in _root(z, 'OEBPS/toc.ncx').iter(
            '{http://www.daisy.org/z3986/2005/ncx/}text')]
        return nav, ncx, z, epub

    @pytest.mark.parametrize('fmt', FORMATS)
    def test_labels_from_translated_headings(self, tmp_path, fmt):
        nav, ncx, _, _ = self._toc(tmp_path, self.ONE_TRANSLATED, fmt)
        # One: first heading; Two: target is the heading; Three: a <p> block
        # has no heading; Four: no such id; Five: the target contains blocks,
        # the first a filled heading; Six: external; Seven: chapter not
        # translated; Eight: no href
        assert nav == ['第一部', '第二部', 'Three', 'Four', '第二部', 'Six', 'Seven', 'Eight',
                       'Outside a nav']
        assert ncx == ['第一部', '第二部', 'Three', 'Seven', '1']  # the pageTarget keeps its label

    def test_target_inside_a_heading_and_header_block(self, tmp_path):
        # the entry after one whose <span> is replaced is still relabelled
        nav = self.NAV.replace('#s2', '#inner').replace(
            '<a href="Text/one.xhtml#nowhere">', '<a href="Text/one.xhtml#h3">')
        one = self.ONE.replace('<h3>', '<h3 id="h3">')
        epub = _raw_book(tmp_path, {'one': ('one.xhtml', one), 'two': ('two.xhtml', self.TWO)},
                         nav=nav, ncx=None)
        translations = dict(self.ONE_TRANSLATED,
                            one_seg0004='<p>更多。</p>\n<header><h3 id="h3">第三部</h3></header>')
        project_dir = _project(tmp_path, epub, translations)
        _, z = _export(tmp_path, project_dir, 'chinese-only')
        labels = [_inner(a) for a in _root(z, 'OEBPS/nav.xhtml').iter(f'{XHTML_NS}a')]
        assert labels[1] == '第二部' and labels[3] == '第三部'

    def test_label_unchanged_when_the_heading_segment_fails(self, tmp_path):
        translations = dict(self.ONE_TRANSLATED, one_seg0001='<h1>第一部', one_seg0003='第二部')
        nav, ncx, _, _ = self._toc(tmp_path, translations)
        assert nav[:2] == ['One', '<span>Two</span>'] and ncx[:2] == ['One', 'Two']

    def test_label_unchanged_for_an_empty_heading(self, tmp_path):
        translations = dict(self.ONE_TRANSLATED, one_seg0001='<h1> <em/> </h1>')
        nav, _, _, _ = self._toc(tmp_path, translations)
        assert nav[0] == 'One'

    def test_label_from_a_heading_whitespace_normalized(self, tmp_path):
        translations = dict(self.ONE_TRANSLATED, one_seg0001='<h1>\n 第一 \n 部 </h1>')
        nav, _, _, _ = self._toc(tmp_path, translations)
        assert nav[0] == '第一 部'

    def test_toc_files_kept_when_no_label_changes(self, tmp_path):
        nav, ncx, z, epub = self._toc(tmp_path, {'one_seg0002': '<p>普通的字。</p>'})
        src = zipfile.ZipFile(epub)
        assert z.read('OEBPS/nav.xhtml') == src.read('OEBPS/nav.xhtml')
        assert z.read('OEBPS/toc.ncx') == src.read('OEBPS/toc.ncx')

    def test_unreadable_toc_kept(self, tmp_path):
        epub = _raw_book(tmp_path, {'one': ('one.xhtml', self.ONE)},
                         nav='<html><body><nav>', ncx='<ncx>')
        project_dir = _project(tmp_path, epub, self.ONE_TRANSLATED)
        _, z = _export(tmp_path, project_dir, 'chinese-only')
        assert z.read('OEBPS/nav.xhtml') == b'<html><body><nav>'
        assert z.read('OEBPS/toc.ncx') == b'<ncx>'

    def test_raw_fixture_labels(self, tmp_path, raw_project):
        _, z = _export(tmp_path, raw_project, 'bilingual-vertical')
        assert b'<a href="Text/one.xhtml">\xe5\xae\x88\xe7\x87\x88\xe4\xba\xba</a>' in z.read(
            'OEBPS/nav.xhtml')
        assert '<text>守燈人</text>' in z.read('OEBPS/toc.ncx').decode()

    def test_relative_to_the_toc_file(self, tmp_path):
        nav = xhtml('<nav epub:type="toc"><ol><li><a href="../Text/c.xhtml">C</a></li></ol></nav>')
        epub = write_raw_epub(
            tmp_path / 'b.epub',
            [('nav', 'Nav/nav.xhtml', 'application/xhtml+xml', 'nav'),
             ('c', 'Text/c.xhtml', 'application/xhtml+xml', None)], ['c'],
            {'OEBPS/Nav/nav.xhtml': nav, 'OEBPS/Text/c.xhtml': xhtml('<h1>Cee</h1>')})
        project_dir = _project(tmp_path, epub, {'c_seg0001': '<h1>西</h1>'})
        _, z = _export(tmp_path, project_dir, 'chinese-only')
        assert '<a href="../Text/c.xhtml">西</a>' in z.read('OEBPS/Nav/nav.xhtml').decode()

    def test_label_for_helper(self):
        labels = {'O/T/a b.xhtml': {None: 'A', 'x y': 'X'}}
        assert exporter._label_for('O/nav.xhtml', 'T/a%20b.xhtml#x%20y', labels) == 'X'
        assert exporter._label_for('O/nav.xhtml', 'T/a%20b.xhtml', labels) == 'A'
        assert exporter._label_for('O/T/a b.xhtml', '#x%20y', labels) == 'X'
        assert exporter._label_for('O/nav.xhtml', '', labels) is None
        assert exporter._label_for('O/nav.xhtml', 'file:T/a%20b.xhtml', labels) is None
        assert exporter._label_for('O/nav.xhtml', '//h/T/a%20b.xhtml', labels) is None


class TestProjectLevel:

    def test_schema_1_message(self, tmp_path):
        from tests.test_migrate import _legacy_project
        project_dir = _legacy_project(tmp_path)
        with pytest.raises(ExportError) as e:
            export_project(project_dir, str(tmp_path / 'o.epub'), 'chinese-only')
        assert str(e.value) == SCHEMA_1_MESSAGE
        assert 'python3 translate.py migrate' in SCHEMA_1_MESSAGE
        assert not os.path.exists(tmp_path / 'o.epub')

    def test_migrated_legacy_project_exports(self, tmp_path):
        from tests.test_migrate import _legacy_project
        project_dir = _legacy_project(tmp_path)
        migrate_project(project_dir)
        report, z = _export(tmp_path, project_dir, 'chinese-only')
        assert report.summary() == {'translated': 3, 'kept': 0, 'untranslated': 0,
                                    'reasons': {}}
        assert '網晾乾了' in z.read('OEBPS/Text/c1.xhtml').decode()

    @pytest.mark.parametrize('change', ['modified', 'missing', 'no hash'])
    def test_source_hash_verified(self, tmp_path, raw_project, change):
        pm = ProjectManager(raw_project)
        pm.load()
        if change == 'modified':
            with open(pm.data.epub_path, 'ab') as f:
                f.write(b'\0')
        elif change == 'missing':
            os.remove(pm.data.epub_path)
        else:
            pm.data.source_sha256 = ''
            pm.save()
        with pytest.raises(ExportError) as e:
            export_project(raw_project, str(tmp_path / 'o.epub'), 'chinese-only')
        assert ('雜湊' in str(e.value)) if change != 'missing' else ('無法讀取' in str(e.value))
        assert not os.path.exists(tmp_path / 'o.epub')

    def test_unreadable_package_is_an_export_error(self, tmp_path, raw_project):
        pm = ProjectManager(raw_project)
        pm.load()
        with open(pm.data.epub_path, 'wb') as f:
            f.write(b'not a zip')
        pm.data.source_sha256 = sha256_file(pm.data.epub_path)
        pm.save()
        with pytest.raises(ExportError, match='無法讀取 EPUB'):
            export_project(raw_project, str(tmp_path / 'o.epub'), 'chinese-only')

    def test_invalid_format(self, tmp_path, raw_project):
        with pytest.raises(ValueError, match='Invalid format'):
            export_project(raw_project, str(tmp_path / 'o.epub'), 'invalid')

    @pytest.mark.parametrize('fmt', FORMATS)
    def test_failed_and_pending_segments_exported_in_the_original(self, tmp_path, fmt):
        epub = _raw_book(tmp_path)
        statuses = {'two_seg0001': SegmentStatus.FAILED, 'one_seg0001': SegmentStatus.REVIEWED}
        translations = dict(RAW_TRANSLATIONS, two_seg0002='   ')
        project_dir = _project(tmp_path, epub, translations, statuses)
        report, z = _export(tmp_path, project_dir, fmt)
        assert report.untranslated == 2
        assert [(c.chapter_id, c.translated, c.kept) for c in report.chapters] == [
            ('one', 2, [])]
        src = zipfile.ZipFile(epub)
        assert (z.read('OEBPS/Text/chapter two.xhtml')
                == src.read('OEBPS/Text/chapter two.xhtml'))
        assert '守燈人' in z.read('OEBPS/Text/one.xhtml').decode()

    def test_report_lines(self, tmp_path):
        epub = _raw_book(tmp_path)
        translations = dict(RAW_TRANSLATIONS, two_seg0001='<h2>晚', two_seg0002='字')
        project_dir = _project(tmp_path, epub, translations)
        report, _ = _export(tmp_path, project_dir, 'chinese-only')
        assert report.summary() == {
            'translated': 2, 'kept': 2, 'untranslated': 0,
            'reasons': {NOT_WELL_FORMED: 1, STRUCTURE_MISMATCH: 1}}
        assert report.lines() == [
            '以譯文匯出 2 段，保留原文 2 段（另有 0 段未翻譯或翻譯失敗，以原文匯出）',
            '  譯文不是格式正確的 XML（not_well_formed）：1',
            '  譯文的頂層結構與原文區塊不符（structure_mismatch）：1',
            '  章節 two：譯文 0，原文 2（not_well_formed, structure_mismatch）',
        ]

    def test_reason_texts_cover_every_reason(self):
        assert set(exporter.REASON_TEXT) == {
            CHAPTER_UNREADABLE, CHAPTER_MISMATCH, CODE_MARKUP, CHAPTER_DOCTYPE,
            *validation.STRUCTURAL_CODES}

    def test_no_duplicate_ids_in_raw_fixture(self, tmp_path, raw_project):
        for fmt in FORMATS:
            _, z = _export(tmp_path, raw_project, fmt)
            for member in ('OEBPS/Text/one.xhtml', 'OEBPS/Text/chapter two.xhtml'):
                ids = [e.get('id') for e in _root(z, member).iter() if e.get('id')]
                assert len(ids) == len(set(ids))

    def test_every_output_chapter_well_formed(self, tmp_path, raw_project):
        for fmt in FORMATS:
            _, z = _export(tmp_path, raw_project, fmt)
            for name in z.namelist():
                if name.endswith(('.xhtml', '.opf', '.ncx')):
                    etree.fromstring(z.read(name))


class TestCLIAndWeb:

    def test_cli_prints_the_summary(self, tmp_path, raw_project):
        from translate import cli
        result = CliRunner().invoke(cli, ['export', '-p', raw_project, '-f', 'chinese-only'])
        assert result.exit_code == 0, result.output
        out = os.path.join(raw_project, 'output', 'proj-chinese-only.epub')
        assert result.output.splitlines() == [
            '正在建構 chinese-only 格式的 EPUB...', f'已輸出：{out}',
            '以譯文匯出 4 段，保留原文 0 段（另有 0 段未翻譯或翻譯失敗，以原文匯出）']
        assert zipfile.ZipFile(out).namelist()[0] == 'mimetype'

    def test_cli_export_error(self, tmp_path, raw_project):
        from translate import cli
        os.remove(ProjectManager(raw_project).load().epub_path)
        result = CliRunner().invoke(cli, ['export', '-p', raw_project, '-f', 'chinese-only'])
        assert result.exit_code == 1
        assert result.output.splitlines()[-1].startswith('無法匯出：無法讀取來源 EPUB')

    def _web_export(self, project_dir, fmt='bilingual-horizontal'):
        import time
        from src.web.blueprints import export as export_bp
        from src.web.server import create_app
        client = create_app(projects_dir=os.path.dirname(project_dir)).test_client()
        name = os.path.basename(project_dir)
        export_bp._export_tasks.pop(name, None)
        assert client.post(f'/api/projects/{name}/export',
                           json={'format': fmt}).status_code == 200
        for _ in range(200):
            status = client.get(f'/api/projects/{name}/export/status').get_json()
            if status['state'] != 'running':
                return status
            time.sleep(0.05)
        raise AssertionError('export did not finish')

    def test_web_status_has_the_summary(self, tmp_path, raw_project):
        status = self._web_export(raw_project)
        assert status == {'state': 'completed', 'format': 'bilingual-horizontal',
                          'filename': 'proj_bilingual-horizontal.epub', 'error': None,
                          'summary': {'translated': 4, 'kept': 0, 'untranslated': 0,
                                      'reasons': {}, 'lines': [
                                          '以譯文匯出 4 段，保留原文 0 段'
                                          '（另有 0 段未翻譯或翻譯失敗，以原文匯出）']}}

    def test_web_schema_1_message(self, tmp_path):
        from tests.test_migrate import _legacy_project
        project_dir = _legacy_project(tmp_path)
        status = self._web_export(project_dir)
        assert status['state'] == 'failed' and status['error'] == SCHEMA_1_MESSAGE
        assert status['summary'] is None

    def test_web_rejects_unknown_format(self, tmp_path, raw_project):
        from src.web.server import create_app
        client = create_app(projects_dir=os.path.dirname(raw_project)).test_client()
        response = client.post('/api/projects/proj/export', json={'format': 'x'})
        assert response.status_code == 400
        assert response.get_json()['error'] == (
            '無效的格式。可選: chinese-only, bilingual-horizontal, bilingual-vertical')

    def test_export_page_shows_the_summary(self, tmp_path, raw_project):
        from src.web.server import create_app
        client = create_app(projects_dir=os.path.dirname(raw_project)).test_client()
        page = client.get('/project/proj/export').get_data(as_text=True)
        # review round 1: the report's lines (reason texts, chapters), also
        # for an export that finished before the tab was opened
        assert 'exportSummary.lines' in page and 'exportSummary.reasons' not in page
        assert 'this.showResult(data);\n                }' in page


class TestSurvivors:
    """Mutation testing, run 1: rules spelled out."""

    def test_report_codes_texts_and_messages(self, tmp_path, raw_project):
        assert (CHAPTER_UNREADABLE, CHAPTER_MISMATCH, NOT_WELL_FORMED, STRUCTURE_MISMATCH,
                AMBIGUOUS_SOURCE, CODE_MARKUP, CHAPTER_DOCTYPE) == (
            'chapter_unreadable', 'chapter_mismatch', 'not_well_formed', 'structure_mismatch',
            'ambiguous_source', 'code_markup', 'chapter_doctype')
        assert exporter.REASON_TEXT == {
            'chapter_unreadable': '章節無法讀取',
            'chapter_mismatch': '章節內容與分段紀錄不符',
            'code_markup': '程式碼區塊含標記',
            'chapter_doctype': '章節的 DOCTYPE 含內部子集，無法原樣寫回',
            'not_well_formed': '譯文不是格式正確的 XML',
            'structure_mismatch': '譯文的頂層結構與原文區塊不符',
            'ambiguous_source': '原文區塊無法明確對應',
            'empty_block': '原文有文字的區塊在譯文中沒有文字',
            'unknown_tag': '譯文有原文沒有的標籤',
            'key_mismatch': '帶屬性的標籤（id、連結等）在譯文中缺少或重複',
            'extra_attributes': '譯文的標籤帶有原文沒有的屬性',
            'tag_count': '譯文的標籤數量與原文不同',
            'code_changed': '程式碼在註解行以外與原文不同',
        }
        assert SCHEMA_1_MESSAGE == ('此專案是舊格式（schema 1），無法匯出。'
                                    '請先執行 python3 translate.py migrate <專案目錄> 再匯出。')
        with pytest.raises(ValueError) as e:
            export_project(raw_project, str(tmp_path / 'o.epub'), 'x')
        assert str(e.value) == ("Invalid format: x. Must be one of ('chinese-only', "
                                "'bilingual-horizontal', 'bilingual-vertical')")
        with open(ProjectManager(raw_project).load().epub_path, 'ab') as f:
            f.write(b'\0')
        with pytest.raises(ExportError) as e:
            export_project(raw_project, str(tmp_path / 'o.epub'), 'chinese-only')
        assert str(e.value) == '來源 EPUB 與專案記錄的雜湊值不符，無法匯出'

    @pytest.mark.parametrize('tag', ['h1', 'h2', 'h3', 'h4', 'h5', 'h6'])
    def test_every_heading_level_labels(self, tmp_path, tag):
        nav = xhtml('<nav epub:type="toc"><ol><li><a href="Text/c.xhtml">C</a></li></ol></nav>')
        chapter = xhtml(f'<p>Lead words.</p><{tag}>Heading words</{tag}>')
        epub = _raw_book(tmp_path, {'c': ('c.xhtml', chapter)}, nav=nav, ncx=None)
        project_dir = _project(tmp_path, epub, {'c_seg0001': '<p>引。</p>',
                                                'c_seg0002': f'<{tag}>標題</{tag}>'})
        _, z = _export(tmp_path, project_dir, 'chinese-only')
        assert '<a href="Text/c.xhtml">標題</a>' in z.read('OEBPS/nav.xhtml').decode()

    def test_source_language_with_region(self, tmp_path):
        chapter = xhtml('<p lang="en" class="k">Plain words.</p>')
        epub = _raw_book(tmp_path, {'c': ('c.xhtml', chapter)}, nav=None, ncx=None)
        with zipfile.ZipFile(epub) as src:
            members = [(i, src.read(i)) for i in src.infolist()]
        with zipfile.ZipFile(epub, 'w') as dst:
            for info, data in members:
                if info.filename == 'OEBPS/content.opf':
                    data = data.replace(b'<dc:language>en</dc:language>',
                                        b'<dc:language>en-US</dc:language>'
                                        b'<dc:language>fr</dc:language>')
                dst.writestr(info, data)
        project_dir = _project(tmp_path, epub, {'c_seg0001': '<p lang="en" class="k">字。</p>'})
        _, z = _export(tmp_path, project_dir, 'chinese-only')
        assert _body(z, 'OEBPS/Text/c.xhtml')[0].get('lang') == 'zh-TW'
        opf = z.read('OEBPS/content.opf').decode()
        assert '<dc:language>zh-TW</dc:language><dc:language>fr</dc:language>' in opf

    @pytest.mark.parametrize('fmt', FORMATS)
    @pytest.mark.parametrize('source, expected', [
        ('<dc:language/>', '<dc:language>{}</dc:language>'),
        ('<dc:language> </dc:language>', '<dc:language>{}</dc:language>'),
        ('', '<dc:language>{}</dc:language>'),
    ], ids=['empty', 'blank', 'missing'])
    def test_package_without_a_language(self, tmp_path, fmt, source, expected):
        chapter = xhtml('<p lang="en" class="k">Plain words.</p>')
        epub = _raw_book(tmp_path, {'c': ('c.xhtml', chapter)}, nav=None, ncx=None)
        _replace_language(epub, source)
        project_dir = _project(tmp_path, epub, {'c_seg0001': '<p lang="en" class="k">字。</p>'})
        _, z = _export(tmp_path, project_dir, fmt)
        opf = z.read('OEBPS/content.opf').decode()
        assert expected.format('zh-TW' if fmt == 'chinese-only' else 'en') in opf
        root = parse_xml(opf.encode())
        [language] = root.iter('{http://purl.org/dc/elements/1.1/}language')
        assert language.getparent().tag == '{http://www.idpf.org/2007/opf}metadata'
        # the translated paragraph's explicit source language is rewritten too
        paragraphs = [p for p in _root(z, 'OEBPS/Text/c.xhtml').iter(XHTML_NS + 'p')
                      if p.text == '字。']
        assert [p.get('lang') for p in paragraphs] == ['zh-TW']

    @pytest.mark.parametrize('fmt', BILINGUAL)
    def test_a_later_language_is_kept(self, tmp_path, fmt):
        epub = _raw_book(tmp_path)
        languages = '<dc:language/><dc:language>fr</dc:language>'
        _replace_language(epub, languages)
        _, z = _export(tmp_path, _project(tmp_path, epub, RAW_TRANSLATIONS), fmt)
        assert languages in z.read('OEBPS/content.opf').decode()

    @pytest.mark.parametrize('metadata, tag', [
        ('<metadata/>', 'metadata'),
        ('<metadata><dc-metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
         '<dc:title>T</dc:title></dc-metadata></metadata>', 'dc-metadata'),
        ('', None),
    ])
    def test_where_a_missing_language_is_added(self, metadata, tag):
        opf = parse_xml(f'<package xmlns="http://www.idpf.org/2007/opf">{metadata}'
                        '<manifest/></package>'.encode())
        exporter._set_language(opf, 'en')
        added = list(opf.iter('{http://purl.org/dc/elements/1.1/}language'))
        assert [(e.text, e.prefix, etree.QName(e.getparent()).localname) for e in added] == (
            [('en', 'dc', tag)] if tag else [])

    @pytest.mark.parametrize('chapter_id', ['nav', 'css'])
    def test_segments_of_a_navigation_or_non_xhtml_item(self, tmp_path, chapter_id):
        epub = _raw_book(tmp_path)
        project_dir = _project(tmp_path, epub, RAW_TRANSLATIONS)
        path = os.path.join(project_dir, 'project.json')
        raw = json.load(open(path, encoding='utf-8'))
        for s in raw['segments'][:2]:
            s['chapter_id'] = chapter_id
        json.dump(raw, open(path, 'w', encoding='utf-8'))
        report, _ = _export(tmp_path, project_dir, 'chinese-only')
        assert report.chapters[0].kept == [('one_seg0001', CHAPTER_UNREADABLE),
                                           ('one_seg0002', CHAPTER_UNREADABLE)]

    def test_chapter_without_translation_before_a_translated_one(self, tmp_path):
        epub = _raw_book(tmp_path)
        project_dir = _project(tmp_path, epub, {k: v for k, v in RAW_TRANSLATIONS.items()
                                                if k.startswith('two')})
        report, z = _export(tmp_path, project_dir, 'chinese-only')
        assert [(c.chapter_id, c.translated) for c in report.chapters] == [('two', 2)]
        assert '第二晚' in z.read('OEBPS/Text/chapter two.xhtml').decode()

    def test_package_and_chapter_at_the_archive_root(self, tmp_path):
        epub = write_raw_epub(tmp_path / 'b.epub',
                              [('c', 'c.xhtml', 'application/xhtml+xml', None)], ['c'],
                              {'c.xhtml': xhtml('<p>Words here.</p>')}, opf_path='content.opf')
        project_dir = _project(tmp_path, epub, {'c_seg0001': '<p>字。</p>'})
        _, z = _export(tmp_path, project_dir, 'bilingual-horizontal')
        assert _root(z, 'c.xhtml')[0][-1].get('href') == 'bilingual.css'
        assert 'href="bilingual.css" media-type="text/css"' in z.read('content.opf').decode()
        assert z.read('bilingual.css').decode() == BILINGUAL_CSS

    def test_first_free_names(self, tmp_path):
        extra = {'OEBPS/bilingual.css': (('bilingual-css', 'bilingual.css', 'text/css', None),
                                         'p {}')}
        epub = _raw_book(tmp_path, extra=extra)
        project_dir = _project(tmp_path, epub, RAW_TRANSLATIONS)
        _, z = _export(tmp_path, project_dir, 'bilingual-vertical')
        assert z.read('OEBPS/bilingual-2.css').decode() == BILINGUAL_CSS
        assert ('<item id="bilingual-css-2" href="bilingual-2.css" media-type="text/css"/>'
                in z.read('OEBPS/content.opf').decode())

    def test_mimetype_bytes_and_member_attributes_copied(self, tmp_path):
        epub = _raw_book(tmp_path)
        path = str(tmp_path / 'attrs.epub')
        with zipfile.ZipFile(epub) as src, zipfile.ZipFile(path, 'w') as dst:
            for info in src.infolist():
                info.external_attr = 0o100640 << 16
                data = b'application/epub+zip ' if info.filename == 'mimetype' \
                    else src.read(info.filename)
                dst.writestr(info, data)
        project_dir = _project(tmp_path, path, RAW_TRANSLATIONS)
        _, z = _export(tmp_path, project_dir, 'chinese-only')
        assert z.read('mimetype') == b'application/epub+zip '
        assert {i.external_attr for i in z.infolist() if i.filename != 'mimetype'} == {
            0o100640 << 16}

    def test_nav_list_targets_not_relabelled(self, tmp_path):
        # review round 1: only the navMap is the table of contents
        ncx = ('<?xml version="1.0"?><ncx xmlns="http://www.daisy.org/z3986/2005/ncx/"><navList>'
               '<navTarget id="t"><navLabel><text>X</text></navLabel>'
               '<content src="Text/c.xhtml"/></navTarget></navList></ncx>')
        epub = _raw_book(tmp_path, {'c': ('c.xhtml', xhtml('<h1>Cee</h1>'))}, nav=None, ncx=ncx)
        project_dir = _project(tmp_path, epub, {'c_seg0001': '<h1>西</h1>'})
        _, z = _export(tmp_path, project_dir, 'chinese-only')
        assert z.read('OEBPS/toc.ncx') == zipfile.ZipFile(epub).read('OEBPS/toc.ncx')

    def test_nav_labels_only_on_links(self, tmp_path):
        nav = xhtml('<nav epub:type="toc"><ol><li><span href="Text/c.xhtml">Keep</span>'
                    '<a href="Text/c.xhtml">C</a></li></ol></nav>')
        epub = _raw_book(tmp_path, {'c': ('c.xhtml', xhtml('<h1>Cee</h1>'))}, nav=nav, ncx=None)
        project_dir = _project(tmp_path, epub, {'c_seg0001': '<h1>西</h1>'})
        _, z = _export(tmp_path, project_dir, 'chinese-only')
        assert ('<span href="Text/c.xhtml">Keep</span><a href="Text/c.xhtml">西</a>'
                in z.read('OEBPS/nav.xhtml').decode())

    @pytest.mark.parametrize('fmt', BILINGUAL)
    def test_prefixed_xhtml_namespace(self, tmp_path, fmt):
        chapter = ('<?xml version="1.0" encoding="utf-8"?>\n<h:html xmlns:h="http://www.w3.org/'
                   '1999/xhtml"><h:head><h:title>T</h:title></h:head><h:body><h:p>Words here.'
                   '</h:p></h:body></h:html>')
        epub = _raw_book(tmp_path, {'c': ('c.xhtml', chapter)}, nav=None, ncx=None)
        project_dir = _project(tmp_path, epub, {'c_seg0001': '<h:p>字。</h:p>'})
        _, z = _export(tmp_path, project_dir, fmt)
        out = z.read('OEBPS/Text/c.xhtml').decode()
        assert '<h:div class="original"><h:p>Words here.</h:p></h:div>' in out
        assert '<h:link rel="stylesheet" type="text/css" href="../bilingual.css"/>' in out

    def test_empty_range_is_a_mismatch(self, tmp_path):
        epub = _raw_book(tmp_path)
        project_dir = _project(tmp_path, epub, RAW_TRANSLATIONS)
        path = os.path.join(project_dir, 'project.json')
        raw = json.load(open(path, encoding='utf-8'))
        empty = dict(raw['segments'][1], segment_id='one_seg0003', block_start=1, block_end=1,
                     fingerprints=[])
        raw['segments'].insert(2, empty)
        json.dump(raw, open(path, 'w', encoding='utf-8'))
        report, _ = _export(tmp_path, project_dir, 'chinese-only')
        assert {r for _, r in report.chapters[0].kept} == {CHAPTER_MISMATCH}

    def test_br_in_a_single_run_refused(self, tmp_path):
        chapter = xhtml('<p>Lead.</p>Bare text.')
        epub = _raw_book(tmp_path, {'c': ('c.xhtml', chapter)}, nav=None, ncx=None)
        project_dir = _project(tmp_path, epub, {'c_seg0001': '<p>引。</p>\n裸<br/>文。'})
        report, _ = _export(tmp_path, project_dir, 'chinese-only')
        assert report.reasons() == {STRUCTURE_MISMATCH: 1}

    def test_run_with_inline_script(self, tmp_path):
        chapter = xhtml('<div class="v">Line <script>var x;</script>one<br/>Line two</div>')
        epub = _raw_book(tmp_path, {'c': ('c.xhtml', chapter)}, nav=None, ncx=None)
        project_dir = _project(tmp_path, epub,
                               {'c_seg0001': '第一<script>var x;</script>行\n第二行'})
        report, _ = _export(tmp_path, project_dir, 'chinese-only')
        assert report.translated == 1

    def test_malformed_stored_html_cannot_be_mapped(self, tmp_path):
        epub = _raw_book(tmp_path)
        project_dir = _project(tmp_path, epub, RAW_TRANSLATIONS)
        path = os.path.join(project_dir, 'project.json')
        raw = json.load(open(path, encoding='utf-8'))
        raw['segments'][3]['html'] = '<p>The harbour bells rang twice.'
        json.dump(raw, open(path, 'w', encoding='utf-8'))
        report, _ = _export(tmp_path, project_dir, 'chinese-only')
        assert report.chapters[1].kept == [('two_seg0002', AMBIGUOUS_SOURCE)]

    @pytest.mark.parametrize('fmt', BILINGUAL)
    def test_text_after_a_bilingual_element_stays(self, tmp_path, fmt):
        chapter = xhtml('<h1>Title words</h1>Tail text after it.')
        epub = _raw_book(tmp_path, {'c': ('c.xhtml', chapter)}, nav=None, ncx=None)
        project_dir = _project(tmp_path, epub, {'c_seg0001': '<h1>標題</h1>'})
        _, z = _export(tmp_path, project_dir, fmt)
        body = _body(z, 'OEBPS/Text/c.xhtml')
        assert body[0].tail == 'Tail text after it.'

    @pytest.mark.parametrize('fmt', BILINGUAL)
    def test_run_starting_with_an_element(self, tmp_path, fmt):
        chapter = xhtml('<div class="v"><em>Line</em> one<br/>Line two</div>')
        epub = _raw_book(tmp_path, {'c': ('c.xhtml', chapter)}, nav=None, ncx=None)
        project_dir = _project(tmp_path, epub, {'c_seg0001': '<em>第一</em>行\n第二行'})
        _, z = _export(tmp_path, project_dir, fmt)
        original = _body(z, 'OEBPS/Text/c.xhtml')[0][0][0]
        assert _inner(original) == '<em>Line</em> one'


class TestAnchorsInTheGate:
    """Fix round: ids (and names of <a>) inside a block must survive.
    Phase 4: the full check covers them (an attribute-bearing element must
    appear once in its block with its attributes); the reason is the rule
    that breaks first."""

    def _report(self, tmp_path, chapter, translation, fmt='chinese-only'):
        epub = _raw_book(tmp_path, {'c': ('c.xhtml', xhtml(chapter))}, nav=None, ncx=None)
        project_dir = _project(tmp_path, epub, {'c_seg0001': translation})
        report, z = _export(tmp_path, project_dir, fmt)
        return report, z, epub

    @pytest.mark.parametrize('chapter, translation', [
        ('<p>See <a id="r1" href="#n1">note</a>.</p><p id="n1">Text.</p>',
         '<p>見<a href="#n1">註</a>。</p>\n<p>文。</p>'),                       # inner id lost
        ('<p><a name="fn"/>Note text.</p>', '<p>註文。</p>'),                     # a@name lost
        ('<p><a id="x" name="y"/>Words.</p>', '<p><b name="x"/><a id="y"/>字。</p>'),  # b@name no anchor
        ('<p>Words.</p>', '<p><a id="new"/>字。</p>'),                           # an extra id
        ('<p>A <a id="r"/>b.</p>', '<p>甲<a id="r"/>乙<a id="r"/>。</p>'),          # a repeated id
        ('<p id="own">Words.</p>', '<p><span id="own">字</span>。</p>'),          # the block's own id
        ('<p><a name="fn"/>Note text.</p>', '<p><a id="fn"/>註文。</p>'),         # name became id
        ('<p><a id="n" name="n"/>Words.</p>', '<p><a id="n"/><a id="n"/>字。</p>'),  # review round 3: duplicate id
        ('<p><a name="x"/>Words.</p>', '<p><a name="y"/>字。</p>'),               # another name value
        ('<p>Plain <span id="s">words</span>.</p>', '<p>普通<span id="t">字</span>。</p>'),
        ('<div class="v"><a id="l1"/>Line one<br/>Line two</div>', '第一行\n第二行'),  # in a run
        ('<div class="v">Line one<br/><a id="l2"/>Line two</div>',
         '<a id="l2"/>第一行\n第二行'),                                         # wrong line
        ('<p><span name="x"/>Words.</p>', '<p>字。</p>'),       # Phase 4: any attribute counts
    ])
    @pytest.mark.parametrize('fmt', FORMATS)
    def test_anchor_mismatch_kept_original(self, tmp_path, chapter, translation, fmt):
        report, z, epub = self._report(tmp_path, chapter, translation, fmt)
        [(segment, reason)] = report.chapters[0].kept
        assert segment == 'c_seg0001'
        assert reason in (validation.KEY_MISMATCH, validation.EXTRA_ATTRIBUTES,
                          validation.UNKNOWN_TAG)
        src = zipfile.ZipFile(epub)
        assert z.read('OEBPS/Text/c.xhtml') == src.read('OEBPS/Text/c.xhtml')

    @pytest.mark.parametrize('chapter, translation', [
        ('<p>See <a id="r1" href="#n1">note</a>.</p><p id="n1">Text.</p>',
         '<p>見<a id="r1" href="#n1">註</a>。</p>\n<p id="n1">文。</p>'),
        ('<p><a name="fn"/>Note text.</p>', '<p><a name="fn"/>註文。</p>'),
        ('<div class="v">Line one<br/><a id="l2"/>Line two</div>', '第一行\n<a id="l2"/>第二行'),
    ])
    def test_anchor_present_accepted(self, tmp_path, chapter, translation):
        report, _, _ = self._report(tmp_path, chapter, translation)
        assert report.translated == 1 and report.reasons() == {}

    def test_code_checked_outside_comment_lines(self, tmp_path):
        # Phase 4: code is accepted when it equals the source outside
        # comment lines; an end-of-line comment is part of its line
        chapter = '<pre id="k"><code># one\nx = 1  # two</code></pre>'
        report, _, _ = self._report(tmp_path, chapter, '# 一\nx = 1  # two')
        assert report.translated == 1
        report, _, _ = self._report(tmp_path, chapter, '# 一\nx = 1  # 二')
        assert report.chapters[0].kept == [('c_seg0001', validation.CODE_CHANGED)]


class TestTocContainerTarget:
    """Fix round: a target that contains blocks takes its first block's
    label when that block is a filled heading."""

    NAV = xhtml('<nav epub:type="toc"><ol>'
                '<li><a href="Text/c.xhtml#sec">A</a></li>'
                '<li><a href="Text/c.xhtml#body">B</a></li>'
                '<li><a href="Text/c.xhtml#lead">C</a></li>'
                '<li><a href="Text/c.xhtml#outer">D</a></li>'
                '<li><a href="Text/c.xhtml#runbox">E</a></li>'
                '</ol></nav>')
    CHAPTER = ('<?xml version="1.0" encoding="utf-8"?>\n<html xmlns="http://www.w3.org/1999/'
               'xhtml"><head><title>T</title></head><body id="body">'
               '<div id="outer"><div id="sec"><h2>Part words</h2><p>Body words.</p></div>'
               '<div id="lead"><p>Lead words.</p><h3>Late heading</h3></div></div>'
               '<div id="runbox">Bare text<br/>More text</div></body></html>')

    def _labels(self, tmp_path, translations, fmt='chinese-only'):
        epub = _raw_book(tmp_path, {'c': ('c.xhtml', self.CHAPTER)}, nav=self.NAV, ncx=None)
        project_dir = _project(tmp_path, epub, translations)
        _, z = _export(tmp_path, project_dir, fmt)
        return [_inner(a) for a in _root(z, 'OEBPS/nav.xhtml').iter(f'{XHTML_NS}a')]

    def test_segments(self, tmp_path):
        epub = _raw_book(tmp_path, {'c': ('c.xhtml', self.CHAPTER)}, nav=None, ncx=None)
        project_dir = _project(tmp_path, epub, {})
        assert [s.html for s in ProjectManager(project_dir).load().segments] == [
            '<h2>Part words</h2>', '<p>Body words.</p>\n<p>Lead words.</p>',
            '<h3>Late heading</h3>', 'Bare text\nMore text']

    @pytest.mark.parametrize('fmt', FORMATS)
    def test_first_block_heading(self, tmp_path, fmt):
        labels = self._labels(tmp_path, {'c_seg0001': '<h2>部分</h2>',
                                         'c_seg0002': '<p>內文。</p>\n<p>引言。</p>',
                                         'c_seg0003': '<h3>後標題</h3>',
                                         'c_seg0004': '裸文\n更多'}, fmt)
        # A: the innermost container of the filled h2; B (the body) and D
        # hold it only through another container (review round 1); C: first
        # block is a <p>; E: first block is a run
        assert labels == ['部分', 'B', 'C', 'D', 'E']

    def test_unfilled_heading_leaves_labels(self, tmp_path):
        labels = self._labels(tmp_path, {'c_seg0001': '<h2>部分',
                                         'c_seg0003': '<h3>後標題</h3>'})
        assert labels == ['A', 'B', 'C', 'D', 'E']

    def test_target_inside_a_block_wins(self, tmp_path):
        chapter = xhtml('<div id="d"><h2 id="h">Part words</h2></div>')
        nav = xhtml('<nav epub:type="toc"><ol><li><a href="Text/c.xhtml#d">D</a></li>'
                    '<li><a href="Text/c.xhtml#h">H</a></li></ol></nav>')
        epub = _raw_book(tmp_path, {'c': ('c.xhtml', chapter)}, nav=nav, ncx=None)
        project_dir = _project(tmp_path, epub, {'c_seg0001': '<h2 id="h">部分</h2>'})
        _, z = _export(tmp_path, project_dir, 'bilingual-vertical')
        assert [_inner(a) for a in _root(z, 'OEBPS/nav.xhtml').iter(f'{XHTML_NS}a')] == [
            '部分', '部分']


class TestReviewRound1Archive:
    """Review round 1: the output never replaces the source; members keep
    their stored form; write errors are ExportErrors."""

    def test_output_is_the_source(self, tmp_path, raw_project):
        source = ProjectManager(raw_project).load().epub_path
        before = open(source, 'rb').read()
        link = tmp_path / 'link.epub'
        os.symlink(source, link)
        for target in (source, str(link), os.path.join(os.path.dirname(source), '.', os.path.basename(source))):
            with pytest.raises(ExportError, match='來源 EPUB 本身'):
                export_project(raw_project, target, 'chinese-only')
        assert open(source, 'rb').read() == before

    def _book_with(self, tmp_path, entries):
        """The raw fixture plus members written with the given ZipInfos."""
        epub = _raw_book(tmp_path)
        with zipfile.ZipFile(epub, 'a') as z:
            for info, data in entries:
                z.writestr(info, data)
        return epub, _project(tmp_path, epub, RAW_TRANSLATIONS)

    @pytest.mark.parametrize('fmt', FORMATS)
    def test_untouched_member_metadata_copied(self, tmp_path, fmt):
        info = zipfile.ZipInfo('OEBPS/Images/pic.png', date_time=(2001, 2, 3, 4, 5, 6))
        info.external_attr = 0o100640 << 16
        info.internal_attr = 1
        info.create_system = 0
        info.extra = b'\xfe\xca\x02\x00xy'
        info.comment = b'invented'
        info.compress_type = zipfile.ZIP_STORED
        epub, project_dir = self._book_with(tmp_path, [(info, b'\x89PNG invented')])
        _, z = _export(tmp_path, project_dir, fmt)
        out = z.getinfo('OEBPS/Images/pic.png')
        assert (out.date_time, out.external_attr, out.internal_attr, out.create_system,
                out.extra, out.comment, out.compress_type, out.flag_bits & 0x800) == (
            (2001, 2, 3, 4, 5, 6), 0o100640 << 16, 1, 0, b'\xfe\xca\x02\x00xy', b'invented',
            zipfile.ZIP_STORED, 0)
        # a replaced chapter keeps its date and attributes too
        src = zipfile.ZipFile(epub).getinfo('OEBPS/Text/one.xhtml')
        out = z.getinfo('OEBPS/Text/one.xhtml')
        assert (out.date_time, out.external_attr, out.create_system) == (
            src.date_time, src.external_attr, src.create_system)

    def test_mimetype_metadata_copied(self, tmp_path):
        info = zipfile.ZipInfo('mimetype', date_time=(2002, 3, 4, 5, 6, 8))
        info.external_attr = 0o100444 << 16
        info.create_system = 0
        info.extra = b'\xfe\xca\x00\x00'
        items = [('css', 'Styles/book.css', 'text/css', None)]
        path = tmp_path / 'm.epub'
        write_raw_epub(path, items, [], {'OEBPS/Styles/book.css': 'p {}'})
        with zipfile.ZipFile(path) as z:
            rest = [(i, z.read(i)) for i in z.infolist() if i.filename != 'mimetype']
        with zipfile.ZipFile(path, 'w') as z:
            for i, d in rest:  # mimetype last and deflated
                z.writestr(i, d)
            z.writestr(info, 'application/epub+zip', compress_type=zipfile.ZIP_DEFLATED)
        project_dir = _project(tmp_path, str(path), {})
        _, z = _export(tmp_path, project_dir, 'chinese-only')
        out = z.infolist()[0]
        assert (out.filename, out.compress_type, out.date_time, out.external_attr,
                out.create_system, out.extra) == (
            'mimetype', zipfile.ZIP_STORED, (2002, 3, 4, 5, 6, 8), 0o100444 << 16, 0, b'')

    def test_non_utf8_name_bytes_kept(self, tmp_path):
        class Cp437(zipfile.ZipInfo):
            def _encodeFilenameFlags(self):  # without the UTF-8 flag (some releases preset it)
                return self.filename.encode('cp437'), self.flag_bits & ~0x800
        info = Cp437('OEBPS/Images/café.png')
        epub, project_dir = self._book_with(tmp_path, [(info, b'invented')])
        assert b'caf\x82.png' in open(epub, 'rb').read()   # Info-ZIP style source
        out = str(tmp_path / 'out.epub')
        export_project(project_dir, out, 'chinese-only')
        data = open(out, 'rb').read()
        assert b'caf\x82.png' in data and 'café'.encode('utf-8') not in data
        z = zipfile.ZipFile(out)
        assert z.getinfo('OEBPS/Images/café.png').flag_bits & 0x800 == 0
        assert z.read('OEBPS/Images/café.png') == b'invented'

    def test_utf8_flagged_name_kept(self, tmp_path):
        epub, project_dir = self._book_with(
            tmp_path, [(zipfile.ZipInfo('OEBPS/Images/圖.png'), b'invented')])
        out = str(tmp_path / 'out.epub')
        export_project(project_dir, out, 'chinese-only')
        info = zipfile.ZipFile(out).getinfo('OEBPS/Images/圖.png')
        assert info.flag_bits & 0x800

    def test_name_that_cannot_be_written_back(self):
        info = zipfile.ZipInfo('OEBPS/圖.png')
        info.flag_bits = 0   # decoded as code page 437, which has no such character
        with pytest.raises(ExportError, match='成員名稱'):
            exporter._member_info(info, zipfile.ZIP_STORED)

    @pytest.mark.parametrize('umask, mode', [(0o027, 0o640), (0, 0o666)])
    def test_output_file_mode_follows_the_umask(self, tmp_path, raw_project, umask, mode):
        old = os.umask(umask)
        try:
            out = str(tmp_path / 'out.epub')
            export_project(raw_project, out, 'chinese-only')
        finally:
            os.umask(old)
        assert os.stat(out).st_mode & 0o777 == mode
        assert os.umask(old) == old  # the process umask is restored

    def test_corrupt_member_is_an_export_error(self, tmp_path):
        info = zipfile.ZipInfo('OEBPS/Images/pic.png')
        epub, _ = self._book_with(tmp_path, [(info, b'INVENTED-IMAGE-BYTES')])
        data = open(epub, 'rb').read().replace(b'INVENTED-IMAGE-BYTES', b'INVENTED-IMAGE-BYTEZ')
        open(epub, 'wb').write(data)
        project_dir = _project(tmp_path, epub, RAW_TRANSLATIONS, name='p2')
        out = tmp_path / 'out.epub'
        with pytest.raises(ExportError, match='無法寫出 EPUB'):
            export_project(project_dir, str(out), 'chinese-only')
        assert not out.exists() and not [p for p in os.listdir(tmp_path) if p.startswith('.export-')]

    def test_write_error_is_an_export_error(self, tmp_path, raw_project):
        (tmp_path / 'file').write_text('x')
        with pytest.raises(ExportError, match='無法寫出 EPUB'):
            export_project(raw_project, str(tmp_path / 'file' / 'out.epub'), 'chinese-only')

    def test_cli_unexpected_error(self, tmp_path, raw_project, monkeypatch):
        import translate

        def boom(*args):
            raise RuntimeError('invented failure')
        monkeypatch.setattr(translate, 'export_project', boom)
        result = CliRunner().invoke(translate.cli, ['export', '-p', raw_project,
                                                    '-f', 'chinese-only'])
        assert result.exit_code == 1 and isinstance(result.exception, SystemExit)
        assert result.output.splitlines()[-1] == '匯出失敗（RuntimeError）：invented failure'
        assert 'Traceback' not in result.output


class TestReviewRound1Chapters:
    """Review round 1: DOCTYPE subsets, nodes after the root, code
    boundaries, language and notes."""

    def _export_chapter(self, tmp_path, chapter, translations, fmt='chinese-only', version='3.0'):
        epub = _raw_book(tmp_path, {'c': ('c.xhtml', chapter)}, nav=None, ncx=None,
                         version=version)
        project_dir = _project(tmp_path, epub, translations)
        report, z = _export(tmp_path, project_dir, fmt)
        return report, z, zipfile.ZipFile(epub)

    @pytest.mark.parametrize('fmt', FORMATS)
    def test_internal_subset_kept(self, tmp_path, fmt):
        chapter = ('<?xml version="1.0" encoding="utf-8"?>\n<!DOCTYPE html [\n'
                   '<!ATTLIST p class CDATA #IMPLIED>\n]>\n'
                   '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>T</title></head>'
                   '<body><p>Words.</p></body></html>')
        report, z, src = self._export_chapter(tmp_path, chapter, {'c_seg0001': '<p>字。</p>'}, fmt)
        assert report.chapters[0].kept == [('c_seg0001', CHAPTER_DOCTYPE)]
        assert report.chapters[0].translated == 0
        assert z.read('OEBPS/Text/c.xhtml') == src.read('OEBPS/Text/c.xhtml')
        assert any('章節 c' in line and 'chapter_doctype' in line for line in report.lines())

    @pytest.mark.parametrize('fmt', FORMATS)
    def test_nodes_after_the_root_kept(self, tmp_path, fmt):
        chapter = xhtml('<p>Words.</p>').rstrip('\n') + '\n<!--invented after-->\n<?pi data?>'
        report, z, _ = self._export_chapter(tmp_path, chapter, {'c_seg0001': '<p>字。</p>'}, fmt)
        assert report.translated == 1
        data = z.read('OEBPS/Text/c.xhtml').decode()
        assert data.endswith('</html>\n<!--invented after-->\n<?pi data?>')
        assert '字。' in data

    def test_code_text_outside_the_target_not_duplicated(self, tmp_path):
        chapter = xhtml('<pre>  <code>x = 1  # one</code></pre>')
        report, z, src = self._export_chapter(tmp_path, chapter, {'c_seg0001': '  x = 1  # 一'})
        assert report.chapters[0].kept == [('c_seg0001', CODE_MARKUP)]
        assert z.read('OEBPS/Text/c.xhtml') == src.read('OEBPS/Text/c.xhtml')

    def test_code_with_control_characters_kept(self, tmp_path):
        chapter = xhtml('<pre><code>x = 1  # one</code></pre>')
        report, _, _ = self._export_chapter(tmp_path, chapter, {'c_seg0001': 'x = 1  # \x01'})
        assert report.chapters[0].kept == [('c_seg0001', NOT_WELL_FORMED)]

    @pytest.mark.parametrize('version', ['3.0', '2.0'])
    def test_source_language_on_ancestors_rewritten(self, tmp_path, version):
        chapter = ('<?xml version="1.0" encoding="utf-8"?>\n<html xmlns="http://www.w3.org/1999/'
                   'xhtml"><head><title>T</title></head><body xml:lang="en">'
                   '<div lang="en-GB"><p>Words.</p></div><div lang="fr"><p>Mots.</p></div>'
                   '<section xml:lang="en"><h2>Other words</h2></section></body></html>')
        report, z, _ = self._export_chapter(
            tmp_path, chapter, {'c_seg0001': '<p>字。</p>\n<p>詞。</p>'}, version=version)
        assert report.translated == 1
        body = _body(z, 'OEBPS/Text/c.xhtml')
        divs = body.findall(f'{XHTML_NS}div')
        assert body.get(XML_LANG) == 'zh-TW' and divs[0].get('lang') == 'zh-TW'
        assert divs[1].get('lang') == 'fr'   # another language stays
        # an element around blocks that were not filled stays as it is
        assert body.find(f'{XHTML_NS}section').get(XML_LANG) == 'en'

    @pytest.mark.parametrize('fmt', BILINGUAL)
    def test_bilingual_ancestors_keep_their_language(self, tmp_path, fmt):
        chapter = ('<?xml version="1.0" encoding="utf-8"?>\n<html xmlns="http://www.w3.org/1999/'
                   'xhtml"><head><title>T</title></head><body xml:lang="en">'
                   '<p>Words.</p></body></html>')
        _, z, _ = self._export_chapter(tmp_path, chapter, {'c_seg0001': '<p>字。</p>'}, fmt)
        assert _body(z, 'OEBPS/Text/c.xhtml').get(XML_LANG) == 'en'

    @pytest.mark.parametrize('fmt', BILINGUAL)
    @pytest.mark.parametrize('types, expected', [
        ('footnote', None), ('endnote', None), ('rearnote', None), ('note', None),
        ('rearnote footnote invented', 'invented'), ('noteref', 'noteref'),
        ('footnote one two', 'one two'),
    ])
    def test_note_types_dropped_from_the_block_copy(self, tmp_path, fmt, types, expected):
        chapter = xhtml(f'<p epub:type="{types}" id="n">Note words.</p>')
        _, z, _ = self._export_chapter(
            tmp_path, chapter, {'c_seg0001': f'<p epub:type="{types}" id="n">註文。</p>'}, fmt)
        body = _body(z, 'OEBPS/Text/c.xhtml')
        epub_type = '{http://www.idpf.org/2007/ops}type'
        original = body.find(f'.//{XHTML_NS}div[@class="original"]')[0]
        translation = body.find(f'.//{XHTML_NS}div[@class="translation"]')[0]
        assert original.get(epub_type) == types
        assert translation.get(epub_type) == expected

    def test_chinese_only_keeps_note_types(self, tmp_path):
        chapter = xhtml('<p epub:type="footnote" id="n">Note words.</p>')
        _, z, _ = self._export_chapter(tmp_path, chapter, {'c_seg0001': '<p>註文。</p>'})
        p = _body(z, 'OEBPS/Text/c.xhtml')[0]
        assert p.get('{http://www.idpf.org/2007/ops}type') == 'footnote'


class TestReviewRound1Toc:
    """Review round 1: which lists are relabelled, which heading a target
    gets, and when an entry is left as it is."""

    CHAPTER = xhtml('<h1>Title words</h1><p>Body words.</p>')

    def _export(self, tmp_path, nav, ncx, chapter=None, translations=None, fmt='chinese-only'):
        epub = _raw_book(tmp_path, {'c': ('c.xhtml', chapter or self.CHAPTER)}, nav=nav, ncx=ncx)
        project_dir = _project(tmp_path, epub, translations or {'c_seg0001': '<h1>標題</h1>'})
        _, z = _export(tmp_path, project_dir, fmt)
        return z, zipfile.ZipFile(epub)

    def test_only_the_toc_nav(self, tmp_path):
        nav = xhtml('<nav epub:type="toc"><ol><li><a href="Text/c.xhtml">T</a></li></ol></nav>'
                    '<nav epub:type="page-list"><ol><li><a href="Text/c.xhtml">1</a></li></ol></nav>'
                    '<nav epub:type="landmarks"><ol><li><a href="Text/c.xhtml">L</a></li></ol></nav>'
                    '<nav><ol><li><a href="Text/c.xhtml">N</a></li></ol></nav>'
                    '<p><a href="Text/c.xhtml">P</a></p>')
        z, _ = self._export(tmp_path, nav, None)
        assert [_inner(a) for a in _root(z, 'OEBPS/nav.xhtml').iter(f'{XHTML_NS}a')] == [
            '標題', '1', 'L', 'N', 'P']

    def test_only_the_nav_map(self, tmp_path):
        ncx = ('<?xml version="1.0"?><ncx xmlns="http://www.daisy.org/z3986/2005/ncx/">'
               '<docTitle><text>D</text></docTitle><navMap><navPoint><navLabel><text>T</text>'
               '</navLabel><content src="Text/c.xhtml"/></navPoint></navMap>'
               '<pageList><pageTarget><navLabel><text>1</text></navLabel>'
               '<content src="Text/c.xhtml"/></pageTarget></pageList>'
               '<navList><navTarget><navLabel><text>X</text></navLabel>'
               '<content src="Text/c.xhtml"/></navTarget></navList></ncx>')
        z, _ = self._export(tmp_path, None, ncx)
        ncx_root = _root(z, 'OEBPS/toc.ncx')
        assert [e.text for e in ncx_root.iter('{http://www.daisy.org/z3986/2005/ncx/}text')] == [
            'D', '標題', '1', 'X']

    TWO = xhtml('<table><tr><td id="c"><h3 id="a">Alpha</h3><h3 id="b">Beta</h3></td>'
                '</tr></table><p id="p">Words.</p>')

    def test_each_id_its_own_heading(self, tmp_path):
        nav = xhtml('<nav epub:type="toc"><ol>' + ''.join(
            f'<li><a href="Text/c.xhtml#{k}">{k.upper()}</a></li>' for k in 'abcp')
            + '<li><a href="Text/c.xhtml">F</a></li></ol></nav>')
        z, _ = self._export(tmp_path, nav, None, self.TWO, {'c_seg0001': (
            '<table><tr><td id="c"><h3 id="a">甲</h3><h3 id="b">乙</h3></td></tr></table>'),
            'c_seg0002': '<p id="p">字。</p>'})
        # c holds both headings: unchanged; p holds none
        assert [_inner(a) for a in _root(z, 'OEBPS/nav.xhtml').iter(f'{XHTML_NS}a')] == [
            '甲', '乙', 'C', 'P', '甲']

    def test_heading_count_changed_leaves_labels(self, tmp_path):
        nav = xhtml('<nav epub:type="toc"><ol><li><a href="Text/c.xhtml#b">B</a></li></ol></nav>')
        z, src = self._export(tmp_path, nav, None, self.TWO, {'c_seg0001': (
            '<table><tr><td id="c"><h3 id="a">甲</h3><p>乙</p></td></tr></table>'),
            'c_seg0002': '<p id="p">字。</p>'})
        assert z.read('OEBPS/nav.xhtml') == src.read('OEBPS/nav.xhtml')

    def test_first_occurrence_of_a_duplicate_wins(self, tmp_path):
        chapter = xhtml('<h2 id="d">First words</h2><p>Body.</p><h2 id="d">Second words</h2>')
        nav = xhtml('<nav epub:type="toc"><ol><li><a href="Text/c.xhtml#d">D</a></li></ol></nav>')
        z, _ = self._export(tmp_path, nav, None, chapter, {
            'c_seg0001': '<h2 id="d">第一</h2>', 'c_seg0002': '<p>文。</p>',
            'c_seg0003': '<h2 id="d">第二</h2>'})
        assert [_inner(a) for a in _root(z, 'OEBPS/nav.xhtml').iter(f'{XHTML_NS}a')] == ['第一']

    def test_duplicate_whose_first_is_not_a_heading(self, tmp_path):
        chapter = xhtml('<p id="d">Body words.</p><h2 id="d">Heading words</h2>')
        nav = xhtml('<nav epub:type="toc"><ol><li><a href="Text/c.xhtml#d">D</a></li></ol></nav>')
        z, src = self._export(tmp_path, nav, None, chapter, {
            'c_seg0001': '<p>文。</p>', 'c_seg0002': '<h2 id="d">標題</h2>'})
        assert z.read('OEBPS/nav.xhtml') == src.read('OEBPS/nav.xhtml')

    def test_equal_label_left_as_it_is(self, tmp_path):
        nav = xhtml('<nav epub:type="toc"><ol><li><a href="Text/c.xhtml">'
                    '<span class="n">標題</span></a></li></ol></nav>')
        z, src = self._export(tmp_path, nav, None)
        assert z.read('OEBPS/nav.xhtml') == src.read('OEBPS/nav.xhtml')

    def test_label_with_an_id_left_as_it_is(self, tmp_path):
        nav = xhtml('<nav epub:type="toc"><ol><li><a href="Text/c.xhtml">'
                    '<span id="z">One</span></a></li></ol></nav>')
        z, src = self._export(tmp_path, nav, None)
        assert z.read('OEBPS/nav.xhtml') == src.read('OEBPS/nav.xhtml')


class TestReviewRound1Additions:
    """Review round 1, second list: the project lock, DOCTYPE subsets in
    the OPF and TOC files, text-less pieces, namespaces of nested blocks."""

    def test_cli_refused_while_another_process_holds_the_lock(self, tmp_path, raw_project):
        from tests.conftest import hold_lock_in_child, lock_free_for_other_process
        from translate import cli
        child = hold_lock_in_child(raw_project)
        try:
            result = CliRunner().invoke(cli, ['export', '-p', raw_project, '-f', 'chinese-only'])
        finally:
            child.stdin.close()
            child.wait()
        assert result.exit_code == 1 and isinstance(result.exception, SystemExit)
        last = result.output.splitlines()[-1]
        assert last.startswith('無法匯出：') and str(child.pid) in last
        assert not os.path.exists(os.path.join(raw_project, 'output', 'proj-chinese-only.epub'))
        assert lock_free_for_other_process(raw_project)

    def test_lock_released_after_export(self, tmp_path, raw_project):
        from tests.conftest import lock_free_for_other_process
        _export(tmp_path, raw_project, 'chinese-only')
        assert lock_free_for_other_process(raw_project)

    SUBSET = '<!DOCTYPE ncx [\n<!ATTLIST text class CDATA #IMPLIED>\n]>\n'

    def _subset_book(self, tmp_path, opf=False, toc=False):
        epub = _raw_book(tmp_path)
        with zipfile.ZipFile(epub) as z:
            members = [(i, z.read(i)) for i in z.infolist()]
        with zipfile.ZipFile(epub, 'w') as z:
            for info, data in members:
                if opf and info.filename == 'OEBPS/content.opf':
                    data = data.replace(b'?>\n', b'?>\n<!DOCTYPE package [\n'
                                        b'<!ATTLIST item class CDATA #IMPLIED>\n]>\n', 1)
                if toc and info.filename in ('OEBPS/toc.ncx', 'OEBPS/nav.xhtml'):
                    data = data.replace(b'?>\n', b'?>\n' + self.SUBSET.encode(), 1)
                z.writestr(info, data)
        return epub, _project(tmp_path, epub, RAW_TRANSLATIONS)

    @pytest.mark.parametrize('fmt', BILINGUAL)
    def test_opf_subset_refused_for_bilingual(self, tmp_path, fmt):
        _, project_dir = self._subset_book(tmp_path, opf=True)
        out = tmp_path / 'out.epub'
        with pytest.raises(ExportError, match='OPF'):
            export_project(project_dir, str(out), fmt)
        assert not out.exists()

    def test_opf_subset_left_for_chinese_only(self, tmp_path):
        epub, project_dir = self._subset_book(tmp_path, opf=True)
        report, z = _export(tmp_path, project_dir, 'chinese-only')
        assert report.translated == 4
        assert z.read('OEBPS/content.opf') == zipfile.ZipFile(epub).read('OEBPS/content.opf')

    @pytest.mark.parametrize('fmt', FORMATS)
    def test_toc_subset_left(self, tmp_path, fmt):
        epub, project_dir = self._subset_book(tmp_path, toc=True)
        report, z = _export(tmp_path, project_dir, fmt)
        src = zipfile.ZipFile(epub)
        assert report.translated == 4
        for name in ('OEBPS/toc.ncx', 'OEBPS/nav.xhtml'):
            assert z.read(name) == src.read(name)

    @pytest.mark.parametrize('translation', [
        '<a id="l1"/>\n第二行',       # the first line holds only a text-less anchor
        '第一行\n<b>  </b>',          # the second only an empty element
    ])
    def test_line_without_text_kept(self, tmp_path, translation):
        chapter = xhtml('<div class="v"><a id="l1"/>Line one<br/>Line two</div>')
        epub = _raw_book(tmp_path, {'c': ('c.xhtml', chapter)}, nav=None, ncx=None)
        project_dir = _project(tmp_path, epub, {'c_seg0001': translation})
        report, _ = _export(tmp_path, project_dir, 'chinese-only')
        assert report.chapters[0].kept == [('c_seg0001', validation.EMPTY_BLOCK)]

    def test_element_without_text_kept(self, tmp_path):
        epub = _raw_book(tmp_path, {'c': ('c.xhtml', xhtml('<p>Alpha.</p><p>Beta.</p>'))},
                         nav=None, ncx=None)
        project_dir = _project(tmp_path, epub, {'c_seg0001': '<p>甲。</p>\n<p> </p>'})
        report, _ = _export(tmp_path, project_dir, 'chinese-only')
        assert report.chapters[0].kept == [('c_seg0001', validation.EMPTY_BLOCK)]

    def test_textless_source_line_may_stay_textless(self, tmp_path):
        chapter = xhtml('<div class="v">Line one<br/><img src="x.png" alt=""/></div>')
        epub = _raw_book(tmp_path, {'c': ('c.xhtml', chapter)}, nav=None, ncx=None)
        # The text-less line is not a block, so not in the segment: Phase 4
        # refuses a translation that adds its <img>
        project_dir = _project(tmp_path, epub, {'c_seg0001': '第一行\n<img src="x.png" alt=""/>'})
        report, _ = _export(tmp_path, project_dir, 'chinese-only')
        assert report.chapters[0].kept == [('c_seg0001', validation.UNKNOWN_TAG)]
        project_dir = _project(tmp_path, epub, {'c_seg0001': '第一行'})
        report, _ = _export(tmp_path, project_dir, 'chinese-only')
        assert report.translated == 1

    @pytest.mark.parametrize('fmt', FORMATS)
    def test_namespace_declared_on_a_nested_container(self, tmp_path, fmt):
        chapter = ('<?xml version="1.0" encoding="utf-8"?>\n<html xmlns="http://www.w3.org/1999/'
                   'xhtml"><head><title>T</title></head><body><p>Alpha words.</p>'
                   '<div xmlns:epub="http://www.idpf.org/2007/ops"><p>See <a epub:type="noteref"'
                   ' href="#n">1</a>.</p></div></body></html>')
        epub = _raw_book(tmp_path, {'c': ('c.xhtml', chapter)}, nav=None, ncx=None)
        project_dir = _project(tmp_path, epub, {
            'c_seg0001': '<p>甲。</p>\n<p>見<a epub:type="noteref" href="#n">1</a>。</p>'})
        segments = ProjectManager(project_dir).load().segments
        assert len(segments) == 1
        report, z = _export(tmp_path, project_dir, fmt)
        assert report.translated == 1 and report.reasons() == {}
        a = next(_body(z, 'OEBPS/Text/c.xhtml').iter(f'{XHTML_NS}a'))
        assert a.get('{http://www.idpf.org/2007/ops}type') == 'noteref'


def test_zero_external_attributes_kept(tmp_path):
    # review round 1: zipfile writes 0 as 0o600 << 16 unless told otherwise
    epub = _raw_book(tmp_path)
    info = zipfile.ZipInfo('OEBPS/Images/pic.png')
    info.create_system = 0
    with zipfile.ZipFile(epub, 'a') as z:
        z.writestr(info, b'invented')
    with zipfile.ZipFile(epub) as z:
        assert z.getinfo('OEBPS/Images/pic.png').external_attr == 0o600 << 16
    # rewrite the source with external attributes 0 (as some EPUB tools write)
    data = bytearray(open(epub, 'rb').read())
    pos = 0
    while True:
        pos = data.find(b'PK\x01\x02', pos)
        if pos < 0:
            break
        name_len = int.from_bytes(data[pos + 28:pos + 30], 'little')
        if data[pos + 46:pos + 46 + name_len] == b'OEBPS/Images/pic.png':
            data[pos + 38:pos + 42] = b'\x00\x00\x00\x00'
        pos += 4
    open(epub, 'wb').write(bytes(data))
    with zipfile.ZipFile(epub) as z:
        assert z.getinfo('OEBPS/Images/pic.png').external_attr == 0
    project_dir = _project(tmp_path, epub, RAW_TRANSLATIONS)
    for fmt in FORMATS:
        _, z = _export(tmp_path, project_dir, fmt)
        assert z.getinfo('OEBPS/Images/pic.png').external_attr == 0
        assert z.getinfo('OEBPS/Text/one.xhtml').external_attr == 0o600 << 16


class TestRound1Survivors:
    """Mutation run 4: messages and rules spelled out."""

    def test_messages(self, tmp_path, raw_project):
        source = ProjectManager(raw_project).load().epub_path
        with pytest.raises(ExportError) as e:
            export_project(raw_project, source, 'chinese-only')
        assert str(e.value) == '輸出檔不能是來源 EPUB 本身'
        (tmp_path / 'file').write_text('x')
        with pytest.raises(ExportError) as e:
            export_project(raw_project, str(tmp_path / 'file' / 'o.epub'), 'chinese-only')
        assert str(e.value).startswith('無法寫出 EPUB：') and 'XX' not in str(e.value)
        info = zipfile.ZipInfo('OEBPS/圖.png')
        with pytest.raises(ExportError) as e:
            exporter._member_info(info, zipfile.ZIP_STORED)
        assert str(e.value) == "無法原樣寫回成員名稱：'OEBPS/圖.png'"

    def test_opf_subset_message(self, tmp_path):
        _, project_dir = TestReviewRound1Additions()._subset_book(tmp_path, opf=True)
        with pytest.raises(ExportError) as e:
            export_project(project_dir, str(tmp_path / 'o.epub'), 'bilingual-vertical')
        assert str(e.value) == 'OPF 的 DOCTYPE 含內部子集，無法登錄雙語樣式表'

    def test_two_toc_navs_both_relabelled(self, tmp_path):
        nav = xhtml('<nav epub:type="toc"><ol><li><a href="Text/c.xhtml">A</a></li></ol></nav>'
                    '<nav epub:type="toc"><ol><li><a href="Text/c.xhtml">B</a></li></ol></nav>')
        z, _ = TestReviewRound1Toc()._export(tmp_path, nav, None)
        assert [_inner(a) for a in _root(z, 'OEBPS/nav.xhtml').iter(f'{XHTML_NS}a')] == [
            '標題', '標題']

    def test_equal_label_compared_normalized(self, tmp_path):
        nav = xhtml('<nav epub:type="toc"><ol><li><a href="Text/c.xhtml"><span>標題</span>\n'
                    '  <span>詞</span></a></li></ol></nav>')
        z, src = TestReviewRound1Toc()._export(tmp_path, nav, None,
                                               translations={'c_seg0001': '<h1>標題 詞</h1>'})
        assert z.read('OEBPS/nav.xhtml') == src.read('OEBPS/nav.xhtml')

    def test_id_holding_one_heading_of_several(self, tmp_path):
        chapter = xhtml('<table><tr><td id="c"><h3>Alpha</h3></td><td id="d"><h3>Beta</h3></td>'
                        '</tr></table>')
        nav = xhtml('<nav epub:type="toc"><ol><li><a href="Text/c.xhtml#c">C</a></li>'
                    '<li><a href="Text/c.xhtml#d">D</a></li></ol></nav>')
        z, _ = TestReviewRound1Toc()._export(tmp_path, nav, None, chapter, {'c_seg0001': (
            '<table><tr><td id="c"><h3>甲</h3></td><td id="d"><h3>乙</h3></td></tr></table>')})
        assert [_inner(a) for a in _root(z, 'OEBPS/nav.xhtml').iter(f'{XHTML_NS}a')] == [
            '甲', '乙']


class TestReviewRound2:
    """Review round 2: note types in the whole copy, no umask call, DOCTYPE
    subsets read from the parsed prolog, ZIP64 records dropped."""

    @pytest.mark.parametrize('fmt', BILINGUAL)
    def test_note_types_dropped_throughout_the_copy(self, tmp_path, fmt):
        chapter = xhtml('<table><tr><td id="n1" epub:type="footnote invented">Note words.</td>'
                        '<td epub:type="endnote">More.</td></tr></table>')
        epub = _raw_book(tmp_path, {'c': ('c.xhtml', chapter)}, nav=None, ncx=None)
        project_dir = _project(tmp_path, epub, {'c_seg0001': (
            '<table><tr><td id="n1" epub:type="footnote invented">註。</td>'
            '<td epub:type="endnote">多。</td></tr></table>')})
        report, z = _export(tmp_path, project_dir, fmt)
        assert report.translated == 1
        body = _body(z, 'OEBPS/Text/c.xhtml')
        epub_type = '{http://www.idpf.org/2007/ops}type'
        original = body.find(f'.//{XHTML_NS}div[@class="original"]')
        translation = body.find(f'.//{XHTML_NS}div[@class="translation"]')
        assert [td.get(epub_type) for td in original.iter(f'{XHTML_NS}td')] == [
            'footnote invented', 'endnote']
        assert [td.get(epub_type) for td in translation.iter(f'{XHTML_NS}td')] == [
            'invented', None]

    def test_umask_not_called(self, tmp_path, raw_project, monkeypatch):
        def umask(mask):
            raise AssertionError('os.umask is process-wide')
        monkeypatch.setattr(exporter.os, 'umask', umask)
        report, z = _export(tmp_path, raw_project, 'chinese-only')
        assert report.translated == 4
        assert not [p for p in os.listdir(tmp_path) if p.startswith('.export-')]

    SUBSET = ('<!DOCTYPE html [\n<!ATTLIST p class CDATA #IMPLIED>\n]>\n'
              '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>T</title></head>'
              '<body><p>Words.</p></body></html>')

    def _one(self, tmp_path, chapter):
        epub = _raw_book(tmp_path, {'c': ('c.xhtml', chapter)}, nav=None, ncx=None)
        project_dir = _project(tmp_path, epub, {'c_seg0001': '<p>字。</p>'})
        return _export(tmp_path, project_dir, 'chinese-only')

    def test_utf16_internal_subset_kept(self, tmp_path):
        chapter = ('<?xml version="1.0" encoding="utf-16"?>\n' + self.SUBSET).encode('utf-16')
        report, _ = self._one(tmp_path, chapter)
        assert report.chapters[0].kept == [('c_seg0001', CHAPTER_DOCTYPE)]

    def test_doctype_text_in_comments_is_no_subset(self, tmp_path):
        chapter = ('<?xml version="1.0" encoding="utf-8"?>\n<!-- <!DOCTYPE x [ -->\n'
                   '<!DOCTYPE html>\n<html xmlns="http://www.w3.org/1999/xhtml"><head>'
                   '<title>T</title></head><body><!-- <!DOCTYPE y [ --><p>Words.</p>'
                   '</body></html>')
        report, z = self._one(tmp_path, chapter)
        assert report.translated == 1 and report.reasons() == {}
        assert '字。' in z.read('OEBPS/Text/c.xhtml').decode()

    def test_zip64_record_dropped_from_the_extra_field(self, tmp_path):
        epub = _raw_book(tmp_path)
        info = zipfile.ZipInfo('OEBPS/Images/pic.png')
        other = b'\xfe\xca\x02\x00xy'
        info.extra = b'\x01\x00\x08\x00' + (12).to_bytes(8, 'little') + other
        with zipfile.ZipFile(epub, 'a') as z:
            z.writestr(info, b'invented')
        project_dir = _project(tmp_path, epub, RAW_TRANSLATIONS)
        _, z = _export(tmp_path, project_dir, 'chinese-only')
        assert z.getinfo('OEBPS/Images/pic.png').extra == other
        assert z.read('OEBPS/Images/pic.png') == b'invented'


class TestRound2Survivors:
    """Mutation run 7 (mutmut 3): rules spelled out."""

    def _one(self, tmp_path, body, translation, fmt='chinese-only', nav=None, version='3.0'):
        chapter = body if isinstance(body, bytes) or body.startswith('<?xml') else xhtml(body)
        epub = _raw_book(tmp_path, {'c': ('c.xhtml', chapter)}, nav=nav, ncx=None, version=version)
        project_dir = _project(tmp_path, epub, {'c_seg0001': translation})
        report, z = _export(tmp_path, project_dir, fmt)
        return report, z

    # processing instructions have pseudo-attributes: never anchors, targets or languages
    def test_pi_in_a_block_is_no_anchor(self, tmp_path):
        report, _ = self._one(tmp_path, '<p>Words<?pi id="z"?>.</p>', '<p>字。</p>')
        assert report.translated == 1 and report.reasons() == {}

    def test_pi_in_a_run_is_no_anchor(self, tmp_path):
        report, _ = self._one(tmp_path, '<div class="v">Line one<?pi id="z"?><br/>Line two</div>',
                              '第一行<?pi id="z"?>\n第二行')
        assert report.translated == 1 and report.reasons() == {}

    def test_pi_with_a_lang_pseudo_attribute_kept(self, tmp_path):
        report, z = self._one(tmp_path, '<p>Words.</p>', '<p>字<?pi lang="en"?>。</p>')
        assert report.translated == 1
        assert '<?pi lang="en"?>' in z.read('OEBPS/Text/c.xhtml').decode()

    def test_pi_with_an_id_is_no_toc_target(self, tmp_path):
        nav = xhtml('<nav epub:type="toc"><ol><li><a href="Text/c.xhtml#h">H</a></li></ol></nav>')
        _, z = self._one(tmp_path, '<?pi id="h"?><h2 id="h">Part words</h2>', '<h2 id="h">部分</h2>',
                         nav=nav)
        assert [_inner(a) for a in _root(z, 'OEBPS/nav.xhtml').iter(f'{XHTML_NS}a')] == ['部分']

    def test_pi_with_an_id_in_a_label_does_not_block_it(self, tmp_path):
        nav = xhtml('<nav epub:type="toc"><ol><li><a href="Text/c.xhtml">One<?pi id="x"?></a>'
                    '</li></ol></nav>')
        _, z = self._one(tmp_path, '<h1>Title words</h1>', '<h1>標題</h1>', nav=nav)
        assert [_inner(a) for a in _root(z, 'OEBPS/nav.xhtml').iter(f'{XHTML_NS}a')] == ['標題']

    def test_code_target_with_one_non_code_child(self, tmp_path):
        report, _ = self._one(tmp_path, '<pre><b>x = 1</b></pre>', 'x = 2')
        assert report.chapters[0].kept == [('c_seg0001', CODE_MARKUP)]

    def test_package_without_language(self, tmp_path):
        epub = _raw_book(tmp_path)
        with zipfile.ZipFile(epub) as z:
            members = [(i, z.read(i)) for i in z.infolist()]
        with zipfile.ZipFile(epub, 'w') as z:
            for info, data in members:
                z.writestr(info, data.replace(b'<dc:language>en</dc:language>', b''))
        project_dir = _project(tmp_path, epub, RAW_TRANSLATIONS)
        for fmt in FORMATS:
            report, _ = _export(tmp_path, project_dir, fmt)
            assert report.translated == 4

    @pytest.mark.parametrize('fmt', BILINGUAL)
    def test_copy_inner_language_rewritten(self, tmp_path, fmt):
        _, z = self._one(tmp_path, '<p>Hi <span lang="en">there</span>.</p>',
                         '<p>你好<span lang="en">那</span>。</p>', fmt)
        translation = _body(z, 'OEBPS/Text/c.xhtml').find(f'.//{XHTML_NS}div[@class="translation"]')
        assert translation.find(f'.//{XHTML_NS}span').get('lang') == 'zh-TW'

    @pytest.mark.parametrize('fmt', FORMATS)
    def test_run_inner_language_rewritten(self, tmp_path, fmt):
        _, z = self._one(tmp_path, '<div class="v">Line <span lang="en">one</span><br/>Line two</div>',
                         '第<span lang="en">一</span>行\n第二行', fmt)
        spans = list(_body(z, 'OEBPS/Text/c.xhtml').iter(f'{XHTML_NS}span'))
        assert [s.get('lang') for s in spans] == (
            ['zh-TW'] if fmt == 'chinese-only' else ['en', 'zh-TW'])

    @pytest.mark.parametrize('fmt', BILINGUAL)
    def test_run_rows_in_the_body_namespace(self, tmp_path, fmt):
        _, z = self._one(tmp_path, 'Bare words.', '裸字。', fmt)
        body = _body(z, 'OEBPS/Text/c.xhtml')
        assert body.find(f'{XHTML_NS}div[@class="{exporter.WRAPPER_CLASS[fmt]}"]') is not None

    def test_head_created_in_the_xhtml_namespace(self, tmp_path):
        chapter = ('<?xml version="1.0" encoding="utf-8"?>\n<html xmlns="http://www.w3.org/1999/'
                   'xhtml"><body><p>Words.</p></body></html>')
        _, z = self._one(tmp_path, chapter, '<p>字。</p>', 'bilingual-vertical')
        root = _root(z, 'OEBPS/Text/c.xhtml')
        assert root[0].tag == f'{XHTML_NS}head' and root[0][0].tag == f'{XHTML_NS}link'

    def test_stylesheet_item_in_the_opf_namespace(self, tmp_path, raw_project):
        _, z = _export(tmp_path, raw_project, 'bilingual-vertical')
        opf = _root(z, 'OEBPS/content.opf')
        items = opf.findall('.//{http://www.idpf.org/2007/opf}item[@id="bilingual-css"]')
        assert len(items) == 1

    def test_stylesheet_deflated(self, tmp_path, raw_project):
        _, z = _export(tmp_path, raw_project, 'bilingual-horizontal')
        assert z.getinfo('OEBPS/bilingual.css').compress_type == zipfile.ZIP_DEFLATED

    def test_export_emits_no_warnings(self, tmp_path, raw_project):
        import warnings
        with warnings.catch_warnings():
            warnings.simplefilter('error')
            for fmt in FORMATS:
                _export(tmp_path, raw_project, fmt)

    def test_nav_points_without_content_or_label(self, tmp_path):
        ncx = ('<?xml version="1.0"?><ncx xmlns="http://www.daisy.org/z3986/2005/ncx/"><navMap>'
               '<navPoint><navLabel><text>No target</text></navLabel></navPoint>'
               '<navPoint><content src="Text/c.xhtml"/></navPoint>'
               '<navPoint><navLabel><text>T</text></navLabel><content src="Text/c.xhtml"/>'
               '</navPoint></navMap></ncx>')
        epub = _raw_book(tmp_path, {'c': ('c.xhtml', xhtml('<h1>Title words</h1>'))},
                         nav=None, ncx=ncx)
        project_dir = _project(tmp_path, epub, {'c_seg0001': '<h1>標題</h1>'})
        _, z = _export(tmp_path, project_dir, 'chinese-only')
        texts = [e.text for e in _root(z, 'OEBPS/toc.ncx').iter(
            '{http://www.daisy.org/z3986/2005/ncx/}text')]
        assert texts == ['No target', '標題']

    def test_temporary_file_next_to_the_output(self, tmp_path, raw_project, monkeypatch):
        moves = []
        real = exporter.os.replace

        def replace(src, dst):
            moves.append((src, dst))
            return real(src, dst)
        monkeypatch.setattr(exporter.os, 'replace', replace)
        monkeypatch.chdir(tmp_path)
        out_dir = tmp_path / 'out'
        out_dir.mkdir()
        export_project(raw_project, str(out_dir / 'x.epub'), 'chinese-only')
        (src, dst), = moves
        assert os.path.dirname(src) == str(out_dir) == os.path.dirname(dst)

    def test_other_compression_becomes_deflated(self, tmp_path):
        epub = _raw_book(tmp_path)
        with zipfile.ZipFile(epub, 'a') as z:
            z.writestr('OEBPS/Images/pic.png', b'invented bytes', compress_type=zipfile.ZIP_BZIP2)
        project_dir = _project(tmp_path, epub, RAW_TRANSLATIONS)
        _, z = _export(tmp_path, project_dir, 'chinese-only')
        info = z.getinfo('OEBPS/Images/pic.png')
        assert info.compress_type == zipfile.ZIP_DEFLATED and z.read(info) == b'invented bytes'

    @pytest.mark.parametrize('extra, expected', [
        (b'', b''),
        (b'\x01\x00\x08\x00' + bytes(8) + b'\xfe\xca\x02\x00xy', b'\xfe\xca\x02\x00xy'),
        (b'\xfe\xca\x02\x00xy\x01\x00\x08\x00' + bytes(8), b'\xfe\xca\x02\x00xy'),
        (b'\xfe\xca\x02\x00xy\x01\x00\x00\x00', b'\xfe\xca\x02\x00xy'),  # a last empty record
        (b'\xfe\xca\x02\x00xy\x0d\x00\x01\x00z', b'\xfe\xca\x02\x00xy\x0d\x00\x01\x00z'),
        (b'\xfe\xca\x02\x00xy\x01\x00', b'\xfe\xca\x02\x00xy\x01\x00'),  # a partial record stays
    ])
    def test_without_zip64(self, extra, expected):
        assert exporter._without_zip64(extra) == expected

    SUBSET = ('<!DOCTYPE html [\n<!ATTLIST p class CDATA #IMPLIED>\n]>\n'
              '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>T</title></head>'
              '<body><p>Words.</p></body></html>')

    @pytest.mark.parametrize('data', [
        b'\xef\xbb\xbf' + SUBSET.encode('utf-8'),
        SUBSET.encode('utf-16'),                                     # BOM, no declaration
        b'\xfe\xff' + SUBSET.encode('utf-16-be'),                       # big-endian BOM
        ('<?xml version="1.0" encoding="UTF-16"?>' + SUBSET).encode('utf-16-be'),  # no BOM
        ('<?xml version="1.0" encoding="UTF-16"?>' + SUBSET).encode('utf-16-le'),
    ], ids=['utf-8-bom', 'utf-16-bom', 'utf-16-be-bom', 'utf-16-be', 'utf-16-le'])
    def test_internal_subset_found_in_any_encoding(self, tmp_path, data):
        report, _ = self._one(tmp_path, data, '<p>字。</p>')
        assert report.chapters[0].kept == [('c_seg0001', CHAPTER_DOCTYPE)]


class TestReviewRound3:
    """Review round 3: unknown declared encodings, the stored member name,
    documents whose XHTML or OPF namespace has a prefix."""

    LATIN = ('<?xml version="1.0" encoding="ISO-Latin-1"?>\n{doctype}'
             '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>T</title></head>'
             '<body><p>Words \xe9.</p></body></html>')

    @pytest.mark.parametrize('doctype, kept', [
        ('<!DOCTYPE html>\n', []),
        ('<!DOCTYPE html [\n<!ATTLIST p class CDATA #IMPLIED>\n]>\n', [('c_seg0001', CHAPTER_DOCTYPE)]),
    ])
    def test_encoding_python_does_not_know(self, tmp_path, doctype, kept):
        chapter = self.LATIN.format(doctype=doctype).encode('latin-1')
        epub = _raw_book(tmp_path, {'c': ('c.xhtml', chapter)}, nav=None, ncx=None)
        project_dir = _project(tmp_path, epub, {'c_seg0001': '<p>字。</p>'})
        report, _ = _export(tmp_path, project_dir, 'chinese-only')
        assert report.chapters[0].kept == kept
        assert report.translated == (0 if kept else 1)

    def test_stored_name_bytes_kept_with_a_unicode_path_field(self, tmp_path):
        # The name bytes are UTF-8 without the UTF-8 flag, plus an Info-ZIP
        # Unicode Path field (0x7075), from which zipfile takes `filename`;
        # the stored bytes must be written, not `filename`.
        import struct
        import zlib
        raw = 'OEBPS/Images/café.png'.encode('utf-8')

        class Raw(zipfile.ZipInfo):
            def _encodeFilenameFlags(self):  # without the UTF-8 flag (some releases preset it)
                return raw, self.flag_bits & ~0x800
        info = Raw('placeholder')
        field = b'\x01' + struct.pack('<L', zlib.crc32(raw)) + raw
        info.extra = struct.pack('<HH', 0x7075, len(field)) + field
        epub = _raw_book(tmp_path)
        with zipfile.ZipFile(epub, 'a') as z:
            z.writestr(info, b'invented')
        project_dir = _project(tmp_path, epub, RAW_TRANSLATIONS)
        out = str(tmp_path / 'out.epub')
        export_project(project_dir, out, 'chinese-only')
        source, output = zipfile.ZipFile(epub), zipfile.ZipFile(out)
        assert [i.orig_filename for i in output.infolist()] == [
            i.orig_filename for i in source.infolist()]
        # headers and the field, as in the source
        assert open(out, 'rb').read().count(raw) == open(epub, 'rb').read().count(raw) == 4

    @pytest.mark.parametrize('name, flag', [('OEBPS/a.css', 0), ('OEBPS/圖.png', 0x800)])
    def test_name_flag_replaces_a_preset_utf8_flag(self, name, flag):
        # some zipfile releases preset or keep the UTF-8 bit before writing a member
        source = zipfile.ZipInfo(name)
        source.flag_bits = flag  # as read from the source archive
        out = exporter._member_info(source, zipfile.ZIP_DEFLATED)
        out.flag_bits = 0x800 | 0x8 | 0x1  # other bits are kept
        assert out._encodeFilenameFlags() == (name.encode('utf-8'), 0x8 | 0x1 | flag)

    @pytest.mark.parametrize('fmt', BILINGUAL)
    def test_prefixed_xhtml_without_head(self, tmp_path, fmt):
        h = 'http://www.w3.org/1999/xhtml'
        chapter = (f'<?xml version="1.0" encoding="utf-8"?>\n<h:html xmlns:h="{h}">'
                   '<h:body>Bare words.<h:p>Para words.</h:p></h:body></h:html>')
        epub = _raw_book(tmp_path, {'c': ('c.xhtml', chapter)}, nav=None, ncx=None)
        project_dir = _project(tmp_path, epub, {'c_seg0001': '裸字。\n<h:p>段。</h:p>'})
        segments = ProjectManager(project_dir).load().segments
        report, z = _export(tmp_path, project_dir, fmt)
        assert report.translated == len(segments) == 1
        root = _root(z, 'OEBPS/Text/c.xhtml')
        assert root[0].tag == f'{{{h}}}head' and root[0][0].tag == f'{{{h}}}link'
        rows = root.find(f'{{{h}}}body').findall(f'{{{h}}}div')
        assert [r.get('class') for r in rows] == [exporter.WRAPPER_CLASS[fmt]] * 2
        assert all(c.tag == f'{{{h}}}div' for r in rows for c in r)

    @pytest.mark.parametrize('fmt', BILINGUAL)
    def test_prefixed_opf(self, tmp_path, fmt):
        epub = _raw_book(tmp_path)
        with zipfile.ZipFile(epub) as z:
            members = [(i, z.read(i)) for i in z.infolist()]
        o = b'http://www.idpf.org/2007/opf'
        with zipfile.ZipFile(epub, 'w') as z:
            for info, data in members:
                if info.filename == 'OEBPS/content.opf':
                    data = data.replace(b'xmlns="' + o + b'"', b'xmlns:opf="' + o + b'"')
                    for tag in (b'package', b'metadata', b'manifest', b'item', b'spine', b'itemref'):
                        data = data.replace(b'<' + tag + b' ', b'<opf:' + tag + b' ')
                        data = data.replace(b'<' + tag + b'>', b'<opf:' + tag + b'>')
                        data = data.replace(b'</' + tag + b'>', b'</opf:' + tag + b'>')
                z.writestr(info, data)
        project_dir = _project(tmp_path, epub, RAW_TRANSLATIONS)
        report, z = _export(tmp_path, project_dir, fmt)
        assert report.translated == 4
        opf = _root(z, 'OEBPS/content.opf')
        assert opf.tag == '{http://www.idpf.org/2007/opf}package'
        items = opf.findall('.//{http://www.idpf.org/2007/opf}item[@id="bilingual-css"]')
        assert len(items) == 1 and items[0].get('href') == 'bilingual.css'


class TestPhase4FullCheck:
    """Phase 4: the export runs the full check and does not trust stored issues."""

    def _report(self, tmp_path, chapter, translation, issues=None):
        epub = _raw_book(tmp_path, {'c': ('c.xhtml', xhtml(chapter))}, nav=None, ncx=None)
        project_dir = _project(tmp_path, epub, {'c_seg0001': translation})
        if issues is not None:
            pm = ProjectManager(project_dir)
            pm.load()
            pm.data.segments[0].issues = issues
            pm.save()
        report, z = _export(tmp_path, project_dir, 'chinese-only')
        return report, z

    @pytest.mark.parametrize('translation, reason', [
        ('<p>甲乙丙</p>', 'tag_count'),                         # <em> dropped
        ('<p>甲<em>乙</em><em>丙</em></p>', 'tag_count'),       # <em> added
        ('<p>甲<span>乙</span></p>', 'unknown_tag'),
        ('<p class="x">甲<em>乙</em></p>', 'extra_attributes'),
    ])
    def test_inline_tag_counts_block(self, tmp_path, translation, reason):
        report, _ = self._report(tmp_path, '<p>A <em>b</em> c.</p>', translation)
        assert report.chapters[0].kept == [('c_seg0001', reason)]

    def test_inline_order_free(self, tmp_path):
        report, z = self._report(tmp_path, '<p>A <em>b</em> <b>c</b>.</p>',
                                 '<p><b>丙</b>甲<em>乙</em>。</p>')
        assert report.translated == 1
        assert _inner(_body(z, 'OEBPS/Text/c.xhtml')) == '<p><b>丙</b>甲<em>乙</em>。</p>'

    def test_stored_issues_not_trusted(self, tmp_path):
        stale = [Issue('structure', 'tag_count', 'old', True)]
        report, _ = self._report(tmp_path, '<p>A <em>b</em>.</p>', '<p>甲<em>乙</em>。</p>', stale)
        assert report.translated == 1
        report, _ = self._report(tmp_path, '<p>A <em>b</em>.</p>', '<p>甲乙。</p>', [])
        assert report.reasons() == {'tag_count': 1}

    def test_reason_lines(self, tmp_path):
        report, _ = self._report(tmp_path, '<p>A <em>b</em>.</p>', '<p>甲乙。</p>')
        assert report.lines()[1] == '  譯文的標籤數量與原文不同（tag_count）：1'


class TestRound1Export:
    """Phase 4 review round 1: translated alt/title in every format; a block
    root's attributes compared on their own."""

    CHAPTER = ('<p>See <img src="i.png" alt="A map &amp; key"/> '
               '<a href="#x" title="Go">here</a>.</p>')
    TRANSLATION = ('<p>見<img src="i.png" alt="地圖 &amp; &quot;圖例&quot;"/>'
                   '<a href="#x" title="前往">此處</a>。</p>')

    @pytest.mark.parametrize('fmt', ['chinese-only', *BILINGUAL])
    def test_translated_alt_in_every_format(self, tmp_path, fmt):
        epub = _raw_book(tmp_path, {'c': ('c.xhtml', xhtml(self.CHAPTER))}, nav=None, ncx=None)
        project_dir = _project(tmp_path, epub, {'c_seg0001': self.TRANSLATION})
        report, z = _export(tmp_path, project_dir, fmt)
        assert report.translated == 1
        body = _body(z, 'OEBPS/Text/c.xhtml')
        alts = [img.get('alt') for img in body.iter(f'{XHTML_NS}img')]
        titles = [a.get('title') for a in body.iter(f'{XHTML_NS}a')]
        if fmt == 'chinese-only':
            assert (alts, titles) == (['地圖 & "圖例"'], ['前往'])
        else:  # the original keeps the source values
            assert sorted(alts) == sorted(['A map & key', '地圖 & "圖例"'])
            assert sorted(titles) == sorted(['Go', '前往'])

    @pytest.mark.parametrize('source, translation', [
        ('<blockquote id="q"><blockquote>A b.</blockquote></blockquote>',
         '<blockquote><blockquote id="q">甲乙。</blockquote></blockquote>'),
        ('<blockquote><blockquote id="q">A b.</blockquote></blockquote>',
         '<blockquote id="q"><blockquote>甲乙。</blockquote></blockquote>'),
    ])
    def test_block_root_attributes_cannot_move(self, tmp_path, source, translation):
        epub = _raw_book(tmp_path, {'c': ('c.xhtml', xhtml(source))}, nav=None, ncx=None)
        project_dir = _project(tmp_path, epub, {'c_seg0001': translation})
        report, z = _export(tmp_path, project_dir, 'chinese-only')
        assert report.translated == 0 and len(report.chapters[0].kept) == 1
        assert report.chapters[0].kept[0][1] in ('key_mismatch', 'extra_attributes')
        assert _inner(_body(z, 'OEBPS/Text/c.xhtml')) == source

    def test_lone_surrogate_kept_as_not_well_formed(self, tmp_path):
        epub = _raw_book(tmp_path, {'c': ('c.xhtml', xhtml('<p>A b.</p>'))}, nav=None, ncx=None)
        project_dir = _project(tmp_path, epub, {'c_seg0001': 'SURROGATE'})
        path = os.path.join(project_dir, 'project.json')
        with open(path, encoding='utf-8') as f:
            text = f.read()
        with open(path, 'w', encoding='utf-8') as f:
            f.write(text.replace('SURROGATE', '<p>\\ud800</p>'))
        report, _ = _export(tmp_path, project_dir, 'chinese-only')
        assert report.chapters[0].kept == [('c_seg0001', 'not_well_formed')]


class TestRound2Export:
    """Phase 4 review round 2: a translated alt/title/aria-label on the
    block element itself reaches every format."""

    @pytest.mark.parametrize('fmt', ['chinese-only', *BILINGUAL])
    @pytest.mark.parametrize('chapter, translation, tag, source_value, value', [
        ('<p title="Note" class="c">Hi.</p>', '<p title="註" class="c">嗨。</p>',
         'p', 'Note', '註'),
        ('<table title="Totals" id="t"><tr><td>One</td></tr></table>',
         '<table title="合計" id="t"><tr><td>一</td></tr></table>', 'table', 'Totals', '合計'),
        ('<figure aria-label="Map" id="f"><img src="m.png" alt="A map"/>Map one.</figure>',
         '<figure aria-label="地圖" id="f"><img src="m.png" alt="一張地圖"/>地圖一。</figure>',
         'figure', 'Map', '地圖'),
    ])
    def test_block_root_value(self, tmp_path, fmt, chapter, translation, tag, source_value,
                              value):
        epub = _raw_book(tmp_path, {'c': ('c.xhtml', xhtml(chapter))}, nav=None, ncx=None)
        project_dir = _project(tmp_path, epub, {'c_seg0001': translation})
        report, z = _export(tmp_path, project_dir, fmt)
        assert report.translated == 1, report.lines()
        body = _body(z, 'OEBPS/Text/c.xhtml')
        name = 'aria-label' if tag == 'figure' else 'title'
        els = list(body.iter(f'{XHTML_NS}{tag}'))
        if fmt == 'chinese-only':
            assert [e.get(name) for e in els] == [value]
            machine = {'p': ('class', 'c'), 'table': ('id', 't'), 'figure': ('id', 'f')}[tag]
            assert els[0].get(machine[0]) == machine[1]  # untouched
        else:  # the original keeps the source's value, the copy gets the translation's
            assert [e.get(name) for e in els] == [source_value, value]


class TestSourceOfAMovedProject:
    """Export reads the project's own source.epub (src.core.project.
    source_epub_path), so a moved or renamed project directory still
    exports; a project without a copy reads the stored epub_path."""

    @staticmethod
    def _init_and_translate(tmp_path, monkeypatch):
        """A project created by `translate.py init` (it copies the book in
        as source.epub), every segment translated (its text nodes replaced)."""
        import re
        from translate import cli
        epub = _raw_book(tmp_path)
        monkeypatch.chdir(tmp_path)
        result = CliRunner().invoke(cli, ['init', epub])
        assert result.exit_code == 0, result.output
        project_dir = str(tmp_path / 'projects' / 'book')
        pm = ProjectManager(project_dir)
        pm.load()
        for seg in pm.data.segments:
            pm.mark_translated(seg.segment_id, re.sub(r'>[^<\s][^<]*<', '>譯<', seg.html))
        pm.save()
        os.remove(epub)  # only the project's copy is left
        return project_dir

    @staticmethod
    def _members(path):
        z = zipfile.ZipFile(path)
        return [(n, z.read(n)) for n in z.namelist()]

    def test_renamed_and_moved_project_exports_the_same(self, tmp_path, monkeypatch):
        project_dir = self._init_and_translate(tmp_path, monkeypatch)
        before = {}
        for fmt in FORMATS:
            out = str(tmp_path / 'before' / f'{fmt}.epub')
            report = export_project(project_dir, out, fmt)
            assert report.summary()['translated'] > 0 and report.summary()['kept'] == 0
            before[fmt] = self._members(out)
        stored = ProjectManager(project_dir).load().epub_path
        renamed = str(tmp_path / 'elsewhere' / 'renamed')
        os.makedirs(os.path.dirname(renamed))
        os.rename(project_dir, renamed)
        assert not os.path.exists(stored)
        for fmt in FORMATS:
            out = str(tmp_path / 'after' / f'{fmt}.epub')
            report = export_project(renamed, out, fmt)
            assert self._members(out) == before[fmt]
            assert report.summary()['kept'] == 0
        # the stored path is not rewritten by an export
        assert ProjectManager(renamed).load().epub_path == stored

    def test_moved_project_cli_export(self, tmp_path, monkeypatch):
        from translate import cli
        project_dir = self._init_and_translate(tmp_path, monkeypatch)
        moved = str(tmp_path / 'moved')
        os.rename(project_dir, moved)
        result = CliRunner().invoke(cli, ['export', '-p', moved, '-f', 'chinese-only'])
        assert result.exit_code == 0, result.output
        assert os.path.isfile(os.path.join(moved, 'output', 'moved-chinese-only.epub'))

    def test_replaced_source_copy_is_refused(self, tmp_path, monkeypatch):
        project_dir = self._init_and_translate(tmp_path, monkeypatch)
        moved = str(tmp_path / 'moved')
        os.rename(project_dir, moved)
        other = _raw_book(tmp_path, version='2.0', name='other.epub')
        os.replace(other, os.path.join(moved, 'source.epub'))
        out = str(tmp_path / 'o.epub')
        with pytest.raises(ExportError, match='雜湊值不符'):
            export_project(moved, out, 'chinese-only')
        assert not os.path.exists(out)

    def test_own_copy_preferred_over_the_stored_path(self, tmp_path, monkeypatch):
        """The stored path names a different, existing file: the project's
        copy (whose hash is the recorded one) is the one read."""
        project_dir = self._init_and_translate(tmp_path, monkeypatch)
        pm = ProjectManager(project_dir)
        pm.load()
        decoy = _raw_book(tmp_path, version='2.0', name='decoy.epub')
        pm.data.epub_path = decoy
        pm.save()
        report = export_project(project_dir, str(tmp_path / 'o.epub'), 'chinese-only')
        assert report.summary()['kept'] == 0
        assert b'version="3.0"' in zipfile.ZipFile(str(tmp_path / 'o.epub')).read(
            'OEBPS/content.opf')

    def test_output_onto_the_copy_read_is_refused(self, tmp_path, monkeypatch):
        """The guard compares with the file actually opened: the copy in a
        moved project, whose stored path no longer exists."""
        project_dir = self._init_and_translate(tmp_path, monkeypatch)
        moved = str(tmp_path / 'moved')
        os.rename(project_dir, moved)
        own = os.path.join(moved, 'source.epub')
        data = open(own, 'rb').read()
        with pytest.raises(ExportError) as e:
            export_project(moved, own, 'chinese-only')
        assert str(e.value) == '輸出檔不能是來源 EPUB 本身'
        assert open(own, 'rb').read() == data

    def test_project_without_a_copy_reads_the_stored_path(self, tmp_path, raw_project):
        assert not os.path.exists(os.path.join(raw_project, 'source.epub'))
        stored = ProjectManager(raw_project).load().epub_path
        assert os.path.dirname(stored) != raw_project
        report, z = _export(tmp_path, raw_project, 'chinese-only')
        assert report.summary()['translated'] == 4
        assert '守燈人' in z.read('OEBPS/Text/one.xhtml').decode()
        with pytest.raises(ExportError) as e:
            export_project(raw_project, stored, 'chinese-only')
        assert str(e.value) == '輸出檔不能是來源 EPUB 本身'

    def test_source_epub_path(self, tmp_path):
        from src.core.project import source_epub_path
        project_dir = str(tmp_path / 'p')
        os.makedirs(os.path.join(project_dir, 'source.epub', 'dir'))  # not a file
        assert source_epub_path(project_dir, '/stored.epub') == '/stored.epub'
        os.rmdir(os.path.join(project_dir, 'source.epub', 'dir'))
        os.rmdir(os.path.join(project_dir, 'source.epub'))
        assert source_epub_path(project_dir, '/stored.epub') == '/stored.epub'
        open(os.path.join(project_dir, 'source.epub'), 'wb').close()
        assert source_epub_path(project_dir, '/stored.epub') == os.path.join(
            project_dir, 'source.epub')
