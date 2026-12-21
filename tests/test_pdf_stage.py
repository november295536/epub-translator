"""PDF → EPUB stage, step by step (plan/05-pdf2epub.md sections 3–5):
the shape gate, probe, figures, structure, one page's calls, assembly,
settings. The whole run: test_pdf_pipeline.py."""

import json
import threading

import pytest

from src.llm import AuthError, LLMResponse, RateLimitError, TransientError, Usage
from src.llm.fake import FakeBackend
from src.pdf import calls as calls_mod
from src.pdf.assemble import assemble, serialize
from src.pdf.calls import Caller, PdfEvents, RunStopped
from src.pdf.extract import figures_from_docling, save_figure
from src.pdf.pages import PageInput, convert_page, image_blank, needs_work, run_pages
from src.pdf.probe import probe
from src.pdf.settings import SettingError, merge, parse_pages, parse_range
from src.pdf.readings import word_diff
from src.pdf.structure import StructureError, build, find_offset, find_toc_pages, outline_entries, parse_issues
from src.pdf.workdir import WorkDir
from src.pdf.xhtml import shape_problems, text_of

from tests import pdf_fixtures as pf

pymupdf = pf.pymupdf


@pytest.fixture(autouse=True)
def no_backoff(monkeypatch):
    monkeypatch.setattr(calls_mod, 'BACKOFF_SECONDS', (0, 0, 0))


SETTINGS = merge(None, {'workers': 2})


def caller(backend, tmp_path=None, cancel=None):
    events = PdfEvents(str(tmp_path / 'events.jsonl')) if tmp_path else None
    return Caller(backend, events, 900, cancel or threading.Event())


# ---------------------------------------------------------------- gate

@pytest.mark.parametrize('xhtml', [
    '',
    '<h2 class="smallcaps">Title</h2><p class="cont open">a <em>b</em><sup>1</sup></p>',
    '<table><tr><th colspan="2">h</th></tr><tr><td rowspan="2">x</td><td>y</td></tr></table>',
    '<figure><img src="fig-0012-1" alt="x"/><figcaption>c</figcaption></figure><aside class="footnote">n</aside>',
    '<p>Caf&eacute; &amp; more</p>' .replace('&eacute;', 'é'),
    '<ol start="4" type="a"><li>continued from the previous page</li></ol>',
])
def test_gate_accepts_the_allowed_shape(xhtml):
    assert shape_problems(xhtml) == []


@pytest.mark.parametrize('xhtml, part', [
    ('<p>unclosed', 'not well-formed'),
    ('<div>x</div>', 'tags not allowed: div'),
    ('<p style="x">a</p>', 'attributes not allowed: p@style'),
    ('<p class="smallcaps">a</p>', 'class values not allowed'),
    ('<h2 class="cont">a</h2>', 'class values not allowed'),
    ('<figure><img src="images/a.png" alt=""/></figure>', 'figure id'),
    ('loose text<p>a</p>', 'inside a block'),
    ('<em>a</em>', 'inside a block'),
    ('<ol start="0"><li>a</li></ol>', 'ol@start'),
    ('<ol type="x"><li>a</li></ol>', 'ol@type'),
    ('<ul start="3"><li>a</li></ul>', 'ul@start'),
])
def test_gate_refuses_anything_else(xhtml, part):
    assert any(part in p for p in shape_problems(xhtml))


# ---------------------------------------------------------------- probe, figures

def test_probe_page_types_outline_and_metadata(tmp_path):
    pdf = pf.make_book(str(tmp_path / 'b.pdf'))
    info = probe(pdf)
    assert info['pages'] == 5 and info['outline'] is True
    assert info['page_types'] == ['text', 'text', 'text', 'image', 'text']
    assert info['metadata'] == {'title': 'A Sample Book', 'author': 'A. Writer'}
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 72), 'invisible scanner text', render_mode=3)
    doc.save(str(tmp_path / 'ocr.pdf'))
    assert probe(str(tmp_path / 'ocr.pdf'))['page_types'] == ['ocr_layer']


def test_figures_are_numbered_per_page_and_taken_as_raster_or_rendered(tmp_path):
    pdf = pf.make_book(str(tmp_path / 'b.pdf'))
    docling = pf.stub_docling()
    extra = json.loads(json.dumps(docling['pictures'][0]))
    extra['prov'][0]['bbox'] = {'l': 72, 't': pf.H - 400, 'r': 300, 'b': pf.H - 500, 'coord_origin': 'BOTTOMLEFT'}
    docling['pictures'].append(extra)
    figures = figures_from_docling(docling)
    assert [(f['id'], f['bbox']) for f in figures] == [('fig-0005-1', [72, 200, 272, 320]),
                                                      ('fig-0005-2', [72, 400, 300, 500])]
    work = WorkDir(str(tmp_path / 'w'))
    work.ensure()
    doc = pymupdf.open(pdf)
    for f in figures:
        save_figure(doc, f, work, 100)
    # The embedded image is taken as is; the box with no image is rendered
    assert [f['source'] for f in figures] == ['raster', 'render']
    with open(work.file(figures[0]['file']), 'rb') as fh:
        assert pymupdf.Pixmap(fh.read()).width == 100


def test_figure_raster_only_when_it_is_the_whole_figure_in_plain_colours(tmp_path):
    doc = pymupdf.open()
    page = doc.new_page(width=pf.W, height=pf.H)
    cmyk = pymupdf.Pixmap(pymupdf.csCMYK, pymupdf.IRect(0, 0, 50, 30), False)
    cmyk.set_rect(cmyk.irect, (0, 200, 200, 0))
    page.insert_image(pymupdf.Rect(72, 40, 172, 100), pixmap=cmyk)
    rgba = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 50, 30), True)
    rgba.set_rect(rgba.irect, (200, 0, 0, 128))
    page.insert_image(pymupdf.Rect(72, 120, 172, 180), pixmap=rgba)
    # A bitmap plot with vector axes around it: the bitmap is 85% of the box
    page.insert_image(pymupdf.Rect(72, 200, 172, 260), stream=pf._png())
    page.draw_line((72, 260), (72 + 100 / 0.85, 260))
    page.insert_image(pymupdf.Rect(72, 300, 172, 360), stream=pf._png())   # the whole figure
    figures = [{'id': f'fig-0001-{n}', 'page': 1, 'bbox': box} for n, box in enumerate(
        ([72, 40, 172, 100], [72, 120, 172, 180], [72, 200, 72 + 100 / 0.85, 260], [72, 300, 172, 360],
         [400, 500, 600, 700], [500, 10, 600, 20]), start=1)]
    work = WorkDir(str(tmp_path / 'w'))
    work.ensure()
    for f in figures:
        save_figure(doc, f, work, 72)
    assert [f['source'] for f in figures] == ['render', 'render', 'render', 'raster', 'render', None]
    # Clipped to the page; a box off the page is skipped with a warning
    with open(work.file(figures[4]['file']), 'rb') as fh:
        assert pymupdf.Pixmap(fh.read()).width == 32
    assert figures[5]['file'] is None and 'not on the page' in figures[5]['warning']


def test_figure_raster_not_taken_when_painted_over_rotated_or_on_a_rotated_page(tmp_path):
    doc = pymupdf.open()
    page = doc.new_page(width=pf.W, height=pf.H)
    page.insert_image(pymupdf.Rect(72, 40, 172, 100), stream=pf._png())       # a label on it
    page.insert_text((80, 70), 'label', fontsize=9)
    page.insert_image(pymupdf.Rect(72, 120, 172, 180), stream=pf._png())      # an arrow on it
    page.draw_line((80, 130), (150, 170))
    page.insert_image(pymupdf.Rect(72, 200, 132, 300), stream=pf._png(), rotate=90)   # placed sideways
    page.insert_image(pymupdf.Rect(72, 320, 172, 380), stream=pf._png())      # plain: taken as is
    boxes = ([72, 40, 172, 100], [72, 120, 172, 180], [72, 200, 132, 300], [72, 320, 172, 380])
    figures = [{'id': f'fig-0001-{n}', 'page': 1, 'bbox': b} for n, b in enumerate(boxes, start=1)]
    work = WorkDir(str(tmp_path / 'w'))
    work.ensure()
    for f in figures:
        save_figure(doc, f, work, 72)
    assert [f['source'] for f in figures] == ['render', 'render', 'render', 'raster']
    # The same plain image on a rotated page is rendered
    page.set_rotation(90)
    f = {'id': 'fig-0001-9', 'page': 1, 'bbox': boxes[3]}
    save_figure(doc, f, work, 72)
    assert f['source'] == 'render'


# ---------------------------------------------------------------- structure

def test_outline_top_level_is_chapters_unless_parts(tmp_path):
    doc = pymupdf.open(pf.make_book(str(tmp_path / 'b.pdf')))
    assert [(e['level'], e['title'], e['pdf_page']) for e in outline_entries(doc)] == [
        (2, 'Chapter One', 2), (2, 'Chapter Two', 5)]
    doc.set_toc([[1, 'Part I', 1], [2, 'Chapter One', 2]])
    assert [e['level'] for e in outline_entries(doc)] == [1, 2]


def test_contents_pages_found_in_text_and_offset_from_titles():
    toc = 'Contents\nPreface ix\nMarket Timing Basics 1\nThe Trend Is Your Friend 15\n'
    texts = ['Title page', toc, 'Risk and Reward Tables 30\nMore Lines 31\nEven More 40\nAnd Again 41\nLast 50',
             'Preface text'] + ['x'] * 20
    texts[4 + 3] = 'Market Timing Basics\nbody'
    texts[18 + 3] = 'The Trend Is Your Friend\nbody'
    assert find_toc_pages(texts) == [2, 3]
    entries = [{'title': 'Market Timing Basics', 'printed_page': '1'},
               {'title': 'The Trend Is Your Friend', 'printed_page': '15'}]
    assert find_offset(entries, texts)[0] == 7
    assert find_toc_pages(['no contents here'] * 5) is None
    gap = ['x', toc, 'titles without numbers', 'A 1\nB 2\nC 3\nD 4\nE 5', 'Chapter 1 text', 'x']
    assert find_toc_pages(gap) == [2, 4]


def test_structure_from_contents_pages_is_checked_and_fixed(tmp_path):
    pdf = pf.make_book(str(tmp_path / 'b.pdf'), outline=False)
    doc = pymupdf.open(pdf)
    built = {'entries': [{'level': 2, 'label': '1', 'title': 'Chapter One', 'page': '1'}]}
    fixed = {'entries': [{'level': 2, 'label': '1', 'title': 'Chapter One', 'page': '1'},
                         {'level': 2, 'label': '2', 'title': 'Chapter Two', 'page': '4'}]}
    issue = {'kind': 'missing', 'found': '', 'expected': 'Chapter Two', 'where': 'end'}
    fake = FakeBackend([json.dumps(built), json.dumps({'issues': [issue]}), json.dumps(fixed)])
    texts = [doc[i].get_text() for i in range(doc.page_count)]
    work = WorkDir(str(tmp_path / 'w'))
    settings = dict(SETTINGS, toc_pages=[1, 1])
    s = build(doc, texts, work, settings, caller(fake, tmp_path))
    assert s['source'] == 'contents' and s['check'] == {'issues': 1, 'fixed': True, 'issue_list': [issue]}
    assert [e['title'] for e in s['entries']] == ['Chapter One', 'Chapter Two']
    # Printed page 1 is PDF page 2 ("Chapter One" starts it): offset 1
    assert s['offset'] == 1 and [e['pdf_page'] for e in s['entries']] == [2, 5]
    assert [r.model for r in fake.requests] == ['claude-opus-5.5', 'gpt-6.2-sol', 'claude-opus-5.5']
    assert all(len(r.images) == 1 for r in fake.requests)
    kinds = [json.loads(line)['kind'] for line in open(tmp_path / 'events.jsonl')]
    assert kinds == ['structure', 'structure_check', 'structure_fix']


def test_no_outline_and_no_contents_is_inferred(tmp_path):
    pdf = pf.make_book(str(tmp_path / 'b.pdf'), outline=False)
    doc = pymupdf.open(pdf)
    fake = FakeBackend([json.dumps({'pages': []})])
    s = build(doc, ['text'] * doc.page_count, WorkDir(str(tmp_path / 'w')), SETTINGS, caller(fake))
    assert s['source'] == 'inferred' and s['entries'] == []
    assert len(fake.requests[0].images) == doc.page_count   # the first pages, asked which are contents


def test_contents_pages_given_win_over_the_outline(tmp_path):
    doc = pymupdf.open(pf.make_book(str(tmp_path / 'b.pdf')))   # with an outline
    built = {'entries': [{'level': 2, 'label': '1', 'title': 'Chapter One', 'page': '1'}]}
    fake = FakeBackend([json.dumps(built), json.dumps({'issues': []})])
    texts = [doc[i].get_text() for i in range(doc.page_count)]
    s = build(doc, texts, WorkDir(str(tmp_path / 'w')), dict(SETTINGS, toc_pages=[1, 1]), caller(fake))
    assert s['source'] == 'contents' and s['toc_pages'] == [1, 1]
    assert build(doc, texts, WorkDir(str(tmp_path / 'w')), SETTINGS, caller(FakeBackend([])))['source'] == 'outline'


def test_finding_contents_without_a_usable_reply_is_an_error_not_inferred(tmp_path):
    doc = pymupdf.open(pf.make_book(str(tmp_path / 'b.pdf'), outline=False))
    fake = FakeBackend([TransientError('t'), TransientError('t')])
    with pytest.raises(StructureError, match='no usable reply'):
        build(doc, ['text'] * doc.page_count, WorkDir(str(tmp_path / 'w')), SETTINGS, caller(fake))


# ---------------------------------------------------------------- one page

def _page_input(tmp_path, page=2, layer='10 10 11.0 | Times: The first paragraph has a note1 here.'):
    for n in (1, 2, 3):
        (tmp_path / f'{n}.png').write_bytes(pf._png(color=(n, n, n)))
    return PageInput(page=page, page_type='text', layer=layer, docling='<p>The first paragraph</p>',
                     readings=['The first paragraph has a not note1 here.'], label=f'PDF page {page}',
                     entries=[{'level': 2, 'title': 'Chapter One', 'pdf_page': 2}],
                     expected=[{'level': 2, 'title': 'Chapter One', 'pdf_page': 2}],
                     png=str(tmp_path / '2.png'), prev_png=str(tmp_path / '1.png'),
                     next_png=str(tmp_path / '3.png'))


def test_page_rebuild_check_fix(tmp_path):
    fake = FakeBackend(responder=pf.responder())
    record = convert_page(_page_input(tmp_path), SETTINGS, caller(fake, tmp_path), 'digest')
    assert record['status'] == 'ok' and record['fixed'] is True
    assert record['xhtml'] == pf.FIXED_2 and record['rebuilt'] == pf.REBUILT[2]
    assert record['issues'] == [pf.ISSUE_2] and record['inputs'] == 'digest'
    assert [c['kind'] for c in record['calls']] == ['rebuild', 'check', 'fix']
    rebuild, check, fix = fake.requests
    # The page and its neighbours to the rebuild (page first), the page alone to the check
    assert [i.data for i in rebuild.images] == [pf._png(color=(n, n, n)) for n in (2, 1, 3)]
    assert len(check.images) == 1 and len(fix.images) == 3
    assert (rebuild.model, check.model) == ('claude-opus-5.5', 'gpt-6.2-sol')
    assert 'BOOK STRUCTURE' in rebuild.messages[0].content
    assert 'EXPECTED ON THIS PAGE: [{"level": 2, "title": "Chapter One"' in rebuild.messages[0].content
    # The word-difference list: a reading has "not", the rebuild lacks it
    assert 'lacks: not' in check.messages[0].content
    assert record['diff']['missing'] == 1
    events = [json.loads(line) for line in open(tmp_path / 'events.jsonl')]
    assert [(e['kind'], e['segment'], e['attempt'], e['outcome']) for e in events] == [
        ('rebuild', 'p0002', 1, 'accepted'), ('check', 'p0002', 2, 'accepted'), ('fix', 'p0002', 3, 'accepted')]
    assert events[0]['images'] == 3 and events[0]['source'] == 'pdf'


def test_page_gate_retry_then_disputed_when_the_fix_fails_the_gate(tmp_path):
    replies = iter(['<div>bad</div>', pf.REBUILT[2]])
    answer = pf.responder(fixed={2: '<p>unclosed'})

    def responder(request):
        if pf.kind_of(request) in ('rebuild', 'gate_retry'):
            return next(replies)
        return answer(request)
    fake = FakeBackend(responder=responder)
    record = convert_page(_page_input(tmp_path), SETTINGS, caller(fake), 'd')
    assert record['status'] == 'disputed' and record['fixed'] is False
    assert record['xhtml'] == pf.REBUILT[2]       # the rebuild is kept
    assert 'tags not allowed: div' in fake.requests[1].messages[-1].content
    assert [c['outcome'] for c in record['calls']] == ['rejected', 'accepted', 'accepted', 'rejected']


def test_page_empty_fix_keeps_the_rebuild_as_disputed(tmp_path):
    fake = FakeBackend(responder=pf.responder(fixed={2: ''}))
    record = convert_page(_page_input(tmp_path), SETTINGS, caller(fake), 'd')
    assert record['status'] == 'disputed' and record['fixed'] is False
    assert record['xhtml'] == pf.REBUILT[2]
    assert [c['outcome'] for c in record['calls']] == ['accepted', 'accepted', 'rejected']


def test_check_issue_that_is_not_an_object_is_an_unusable_reply(tmp_path):
    assert parse_issues('{"issues": ["The final paragraph is missing"]}') == (None, 'unusable_reply')
    assert parse_issues('{"issues": [{"kind": "text"}]}') == ([{'kind': 'text'}], None)
    fake = FakeBackend([pf.REBUILT[3], '{"issues": ["The final paragraph is missing"]}',
                        '{"issues": ["still a sentence"]}'])
    record = convert_page(_page_input(tmp_path, page=3), SETTINGS, caller(fake), 'd')
    # asked again, then disputed: the page does not pass as having no issues
    assert [c['kind'] for c in record['calls']] == ['rebuild', 'check', 'check']
    assert record['status'] == 'disputed' and record['issues'][0]['kind'] == 'check_failed'


def test_text_of_separates_cells_items_and_blocks_not_inline():
    xhtml = ('<table><tr><th>Name</th><th>Value</th></tr><tr><td>alpha</td><td>1</td></tr></table>'
             '<ul><li>one</li><li>t<em>w</em>o</li></ul><p>x<sup>2</sup> y</p>')
    assert text_of(xhtml).split() == ['Name', 'Value', 'alpha', '1', 'one', 'two', 'x2', 'y']
    assert word_diff(['Name Value alpha 1 one two x2 y'], xhtml) == ([], [])


def test_page_failed_after_its_budget_and_transient_errors_retried(tmp_path):
    fake = FakeBackend([TransientError('t'), TransientError('t')])
    record = convert_page(_page_input(tmp_path), SETTINGS, caller(fake), 'd')
    assert record['status'] == 'failed' and len(fake.requests) == 2
    fake = FakeBackend([TransientError('t'), pf.REBUILT[3], json.dumps({'issues': []})])
    record = convert_page(_page_input(tmp_path, page=3), SETTINGS, caller(fake), 'd')
    assert record['status'] == 'ok' and record['fixed'] is False and record['xhtml'] == pf.REBUILT[3]


def test_blank_page_makes_no_call(tmp_path):
    fake = FakeBackend([])
    pi = _page_input(tmp_path, layer='')
    pi.docling = ''
    pi.image_blank = True
    record = convert_page(pi, SETTINGS, caller(fake), 'd')
    assert record['status'] == 'ok' and record['xhtml'] == '' and record['blank'] and not fake.requests


def test_page_nothing_read_but_something_printed_is_rebuilt(tmp_path):
    # A stylised title or a scan Docling could not read: no text, no
    # figure, but ink on the page image
    doc = pymupdf.open()
    page = doc.new_page(width=pf.W, height=pf.H)
    (tmp_path / 'blank.png').write_bytes(page.get_pixmap(dpi=100).tobytes('png'))
    page.insert_text((72, 300), 'PART ONE', fontsize=30)
    (tmp_path / 'ink.png').write_bytes(page.get_pixmap(dpi=100).tobytes('png'))
    assert image_blank(str(tmp_path / 'blank.png')) and not image_blank(str(tmp_path / 'ink.png'))
    pi = _page_input(tmp_path, layer='')
    pi.docling, pi.image_blank = '', False
    fake = FakeBackend(['<h1>Part One</h1>', json.dumps({'issues': []})])
    record = convert_page(pi, SETTINGS, caller(fake), 'd')
    assert record['xhtml'] == '<h1>Part One</h1>' and 'blank' not in record


def test_failed_redo_keeps_the_previous_xhtml(tmp_path):
    work = WorkDir(str(tmp_path / 'w'))
    work.ensure()
    pi = _page_input(tmp_path)
    for status, kept in (('edited', 'edited'), ('ok', 'disputed')):
        work.write_page(2, {'page': 2, 'status': status, 'xhtml': '<p>by hand</p>', 'rebuilt': '<p>r</p>',
                            'issues': [], 'inputs': 'old', 'calls': [{'kind': 'rebuild'}]})
        run_pages(work, [(pi, 'new')], SETTINGS, caller(FakeBackend([TransientError('t')] * 2)))
        rec = work.read_page(2)
        assert (rec['status'], rec['xhtml'], rec['inputs']) == (kept, '<p>by hand</p>', 'old')
        assert [i['kind'] for i in rec['issues']] == ['redo_failed'] and len(rec['calls']) == 3
    # No XHTML before: the page is failed
    work.write_page(2, {'page': 2, 'status': 'failed', 'xhtml': '', 'inputs': 'old', 'calls': []})
    run_pages(work, [(pi, 'new')], SETTINGS, caller(FakeBackend([TransientError('t')] * 2)))
    assert work.read_page(2)['status'] == 'failed' and work.read_page(2)['inputs'] == 'new'


def test_auth_error_stops_and_rate_limit_waits(tmp_path, monkeypatch):
    fake = FakeBackend([AuthError('login')])
    c = caller(fake)
    with pytest.raises(RunStopped):
        convert_page(_page_input(tmp_path), SETTINGS, c, 'd')
    assert isinstance(c.stop_error, AuthError)
    assert c.cancel.is_set()   # the other workers' calls and waits end too
    monkeypatch.setattr(calls_mod, 'resume_delay', lambda e: 0.01)
    fake = FakeBackend([RateLimitError('limit'), pf.REBUILT[3], json.dumps({'issues': []})])
    record = convert_page(_page_input(tmp_path, page=3), SETTINGS, caller(fake), 'd')
    assert record['status'] == 'ok' and len(fake.requests) == 3   # the rate limit used no try


def test_truncated_reply_is_a_try():
    fake = FakeBackend([LLMResponse('<p>cut', 'truncated', Usage(1, 1), 'm'), '<p>a</p>'])
    log = []
    reply = caller(fake).call(kind='rebuild', segment='p0001', model='m', effort=None, messages=[], images=[],
                              log=log, parse=lambda t: (t, None))
    assert reply.text == '<p>a</p>' and [e['outcome'] for e in log] == ['truncated', 'accepted']


def test_which_pages_are_redone():
    assert needs_work(None, 'd', False)
    assert not needs_work({'status': 'ok', 'inputs': 'd'}, 'd', False)
    assert needs_work({'status': 'ok', 'inputs': 'old'}, 'd', False)
    assert needs_work({'status': 'failed', 'inputs': 'd'}, 'd', False)
    assert not needs_work({'status': 'edited', 'inputs': 'old'}, 'd', False)
    assert needs_work({'status': 'approved', 'inputs': 'd'}, 'd', True)


# ---------------------------------------------------------------- assembly

def _records(pages: dict) -> dict:
    return {p: {'status': 'ok', 'xhtml': x} for p, x in pages.items()}


def _html(chapter) -> str:
    return '\n'.join(serialize(el) for el in chapter.elements)


def test_assembly_joins_pages_splits_chapters_moves_footnotes():
    a = assemble(_records({p: pf.REBUILT[p] for p in range(1, 6)}), True, {'fig-0005-1': 'images/fig-0005-1.png'})
    assert [c.title for c in a.chapters] == ['Front matter', 'Chapter One', 'Chapter Two']
    one = _html(a.chapters[1])
    assert 'ends with hyphenated words across the break.</p>' in one       # joined, hyphen dropped
    assert 'cont' not in one and 'open' not in one
    assert '<sup><a epub:type="noteref" href="#fn-1" id="fnref-1">1</a></sup>' in one
    assert one.endswith('<aside class="footnote" id="fn-1" epub:type="footnote"><sup>1</sup> A note at the foot.</aside>')
    assert '<img src="images/fig-0005-1.png" alt="a red box"/>' in _html(a.chapters[2])
    assert a.images == {'images/fig-0005-1.png': 'images/fig-0005-1.png'} and a.problems == []


def test_assembly_join_keeps_hyphen_before_capital_and_not_across_a_failed_page():
    a = assemble(_records({1: '<h2>C</h2><p class="open">well-</p>', 2: '<p class="cont">Known</p>'}), True, {})
    assert '<p>well- Known</p>' in _html(a.chapters[0])
    recs = _records({1: '<h2>C</h2><p class="open">one</p>', 3: '<p class="cont">two</p>'})
    recs[2] = {'status': 'failed', 'xhtml': ''}
    a = assemble(recs, True, {})
    assert '<p>one</p>\n<p>two</p>' in _html(a.chapters[0]) and a.problems[0][0] == 2


def test_assembly_footnotes_numbered_per_chapter_unknown_figure_reported():
    pages = {1: '<h1>A</h1><p>x<sup class="noteref">1</sup></p><aside class="footnote"><sup>1</sup> n1</aside>',
             2: '<p>y<sup class="noteref">1</sup></p><aside class="footnote"><sup>1</sup> n2</aside>',
             3: '<h1>B</h1><p>z<sup class="noteref">4</sup></p><aside class="footnote"><sup>4</sup> n3</aside>'
                '<figure><img src="fig-0003-9" alt=""/><figcaption>cap</figcaption></figure>'}
    a = assemble(_records(pages), False, {})
    first, second = _html(a.chapters[0]), _html(a.chapters[1])
    assert 'href="#fn-1"' in first and 'href="#fn-2"' in first and 'id="fn-2"' in first
    assert 'href="#fn-1"' in second and '<sup>1</sup> n3' in second
    assert '<figure><figcaption>cap</figcaption></figure>' in second
    assert a.problems == [(3, 'figure without an image (fig-0003-9): kept without it')]


def test_assembly_join_runs_across_pages_that_only_continue_or_hold_no_paragraph():
    a = assemble(_records({1: '<h2>C</h2><p class="open">one</p>', 2: '<p class="cont open">two</p>',
                           3: '<figure><figcaption>cap</figcaption></figure>', 4: '<p class="cont">three</p>',
                           5: '<p>four</p>'}), True, {})
    assert _html(a.chapters[0]) == ('<h2 id="sec-1">C</h2>\n<p>one two three</p>\n'
                                    '<figure><figcaption>cap</figcaption></figure>\n<p>four</p>')
    # A heading on a page without a paragraph ends the open one
    a = assemble(_records({1: '<h2>C</h2><p class="open">one</p>', 2: '<h3>D</h3>',
                           3: '<p class="cont">two</p>'}), True, {})
    assert '<p>one</p>' in _html(a.chapters[0]) and '<p>two</p>' in _html(a.chapters[0])


def test_assembly_keeps_only_web_and_mail_links_and_plain_code():
    a = assemble(_records({1: '<h1>A</h1><p>See <a href="https://example.com/x">site</a>, '
                              '<a href="www.example.com">www.example.com</a>, <a href="#ch2">chapter <em>2</em></a>, '
                              '<a href="mailto:a@example.com">mail</a>.</p>'
                              '<pre><code>x = <strong>1</strong>\n    <em>y</em>()</code></pre>'}), False, {})
    html = _html(a.chapters[0])
    assert ('<p>See <a href="https://example.com/x">site</a>, www.example.com, chapter <em>2</em>, '
            '<a href="mailto:a@example.com">mail</a>.</p>') in html
    assert '<pre><code>x = 1\n    y()</code></pre>' in html


def test_assembly_footnotes_nested_label_continued_and_unlinked():
    pages = {1: '<h1>A</h1><p>x<sup class="noteref">1</sup></p><aside class="footnote"><p><sup>1</sup> first part</p></aside>',
             2: '<p>y</p><aside class="footnote"><p>second part.</p></aside>'
                '<aside class="footnote"><sup>7</sup> no marker here</aside>'}
    html = _html(assemble(_records(pages), False, {}).chapters[0])
    # The nested label is linked and renumbered; the label-less note continues it
    assert '<sup><a epub:type="noteref" href="#fn-1" id="fnref-1">1</a></sup>' in html
    assert html.endswith('<aside class="footnote" id="fn-1" epub:type="footnote"><p><sup>1</sup> first part</p> '
                         '<p>second part.</p></aside>')
    # A note no marker links to stays visible where it is, not a footnote
    assert '<p>y</p>\n<aside class="footnote"><sup>7</sup> no marker here</aside>' in html
    assert html.count('epub:type="footnote"') == 1


def test_assembly_label_less_note_joins_only_from_the_page_before():
    pages = {1: '<h1>A</h1><p>x<sup class="noteref">1</sup></p><aside class="footnote"><sup>1</sup> one</aside>',
             2: '<p>y</p><aside class="footnote">two</aside>',
             3: '<p>z</p><aside class="footnote">three.</aside>',
             4: '<p>w</p>',
             5: '<p>v</p><aside class="footnote">* Values in dollars.</aside>'}
    html = _html(assemble(_records(pages), False, {}).chapters[0])
    # a note over three pages is one footnote
    assert html.endswith('<aside class="footnote" id="fn-1" epub:type="footnote"><sup>1</sup> one two three.</aside>')
    # an unnumbered note pages later stays on its page
    assert '<p>v</p>\n<aside class="footnote">* Values in dollars.</aside>' in html
    # not the first note of its page: stays too
    pages = {1: '<h1>A</h1><p>x<sup class="noteref">1</sup></p><aside class="footnote"><sup>1</sup> one</aside>',
             2: '<p>y<sup class="noteref">2</sup></p><aside class="footnote"><sup>2</sup> two</aside>'
                '<aside class="footnote">* other</aside>'}
    html = _html(assemble(_records(pages), False, {}).chapters[0])
    assert '<aside class="footnote">* other</aside>' in html and '<sup>2</sup> two</aside>' in html


def test_assembly_links_only_explicit_markers_not_exponents():
    pages = {1: '<h1>A</h1><p>x<sup>2</sup> grows<sup class="noteref">2</sup></p>'
                '<aside class="footnote"><sup>2</sup> a note</aside>'}
    html = _html(assemble(_records(pages), False, {}).chapters[0])
    assert ('<p>x<sup>2</sup> grows<sup><a epub:type="noteref" href="#fn-1" id="fnref-1">1</a></sup></p>'
            in html)
    assert 'class="noteref"' not in html
    # a page with only an exponent: nothing linked, the note stays visible
    pages = {1: '<h1>A</h1><p>x<sup>2</sup></p><aside class="footnote"><sup>2</sup> a note</aside>'}
    html = _html(assemble(_records(pages), False, {}).chapters[0])
    assert '<p>x<sup>2</sup></p>\n<aside class="footnote"><sup>2</sup> a note</aside>' == html.split('\n', 1)[1]


# ---------------------------------------------------------------- settings

def test_settings_validated_against_copilot_sdk_models():
    s = merge(None, {})
    assert (s['rebuild_model'], s['rebuild_effort'], s['check_model'], s['workers']) == (
        'claude-opus-5.5', 'high', 'gpt-6.2-sol', 6)
    assert merge(s, {'pages': 'clear', 'workers': 3})['pages'] is None
    with pytest.raises(SettingError, match='not a copilot-sdk model'):
        merge(None, {'rebuild_model': 'opus'})
    with pytest.raises(SettingError, match='check effort'):
        merge(None, {'check_model': 'gemini-4-carbon', 'check_effort': 'xhigh'})
    with pytest.raises(SettingError, match='image input'):
        merge(None, {'check_model': 'gemini-4-argon', 'check_effort': 'low'})
    assert parse_range('7-10') == [7, 10] and parse_range('all') == 'clear'
    assert parse_pages('12,45-47') == {12, 45, 46, 47}
    with pytest.raises(SettingError):
        parse_range('10-7')
