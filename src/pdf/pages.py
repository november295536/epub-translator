"""Step 4, pages → pages/NNNN.json (plan/05-pdf2epub.md section 3.4;
prototype: scripts/verify/pdf_rebuild_verify.py).

Per page, independent: rebuild (the page image as the authority, the
neighbour pages as context, the readings as labelled hints, the book
structure) → shape gate (one retry with the problems) → check by the other
model with the word-difference list → one fix when it reports issues (the
fix must pass the gate, else the rebuild is kept and the page is
`disputed`). Each page file is written atomically when the page is done;
its `inputs` digest tells whether it is current."""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import logging
import os
import threading
from dataclasses import dataclass, field

from src.llm import CancelledError, Image, Message
from src.pdf.calls import Caller, RunStopped
from src.pdf.probe import serialized
from src.pdf.readings import DIFF_LIST_MAX, docling_page_html, docling_page_text, text_layer, word_diff
from src.pdf.settings import PAGE_KEYS
from src.pdf.structure import page_label, parse_issues, prompt_entries
from src.pdf.workdir import WorkDir
from src.pdf.xhtml import TAG_LIST, clean_reply, shape_problems

logger = logging.getLogger(__name__)

PAGE_VERSION = 1
# Raised when a prompt changes, so pages made with the old one are redone
PROMPT_VERSION = 1

# Set by a person (PR 2/3): never overwritten unless --redo names the page
KEPT_STATUSES = ('edited', 'approved')


def page_status(record: dict | None) -> str:
    """A page's status as the web shows it: `pending` without a page file,
    `blank` for a page skipped as blank, else the record's."""
    if record is None:
        return 'pending'
    return 'blank' if record.get('blank') and record['status'] == 'ok' else record['status']

REBUILD = """You rebuild one printed book page as XHTML body content.
{images}
Hints (use them, but the image decides):
{hints}
Reply with the XHTML fragment only: no code fences, no comments, no <html>/<body>.
Tags allowed: """ + TAG_LIST + """.
Attributes allowed: alt and src on img (src: a figure id of the FIGURES list), href on a, start and type on ol, colspan and rowspan on th/td, and class only as follows: class="smallcaps" on h1-h4, class="footnote" on aside, class="noteref" on sup, class="cont" or class="open" (or class="cont open") on p. Nothing else.
Rules:
- Leave out the running header, the page number and any page footer.
- Keep the printed words exactly: do not add, drop, reword, translate, correct or complete text (keep the author's misspellings). A paragraph cut off at the page end stays cut off.
- Join a word hyphenated at a line end in prose.
- Italic and bold as printed: <em>, <strong>.
- Headings: level and text from the BOOK STRUCTURE when given, else h1 chapter title, h2 section, h3 subsection. A heading printed in capitals or small capitals takes the capitalisation of the structure and class="smallcaps".
- A first paragraph that continues a paragraph of the previous page (judge with the previous page's image: its last line does not end the paragraph) gets class="cont"; a last paragraph that continues on the next page gets class="open".
- Footnotes: the marker in the text as <sup class="noteref">N</sup> (any other superscript, e.g. an exponent, as plain <sup>); the note itself as <aside class="footnote"><sup>N</sup> text of the note</aside> where it is printed.
- A chart, photo or drawing: <figure><img src="FIGURE ID" alt="short description"/><figcaption>its caption</figcaption></figure> with the id from the FIGURES list (no src when none fits); do not write out the text inside a chart or drawing. A decorative ornament may be left out.
- Code: one <pre><code> per code block, plain text only (no tags inside it), one printed line per line, characters and indentation exactly as printed. The print layout wrapped long lines: a continuation (indented under the line it continues) is joined back onto that line (no hyphen added at the break; a hyphen the layout inserted is dropped). Program output printed in the code stays on its own lines.
- A numbered list that continues the numbering of the previous page keeps it: <ol start="N"> (type="a", "A", "i" or "I" for letters or roman numerals).
- A table: one <tr> per printed row, one cell per column, header cells as <th>; colspan/rowspan for cells that span.
- Nothing to keep on the page (blank, or only a header and page number): reply with nothing.
"""
IMAGES_ONE = 'The image is THIS PAGE, the authority: your output must say exactly what is printed on it.'
IMAGES_MORE = ('Image 1 is THIS PAGE, the authority: your output must say exactly what is printed on it. {others}: '
               'context only, to judge whether a paragraph continues across the page break; do not transcribe them.')

HINT_LAYER = ('- TEXT LAYER: the characters the publisher typeset, one printed line per line: `x y size | font: text` '
              '(points from the top left; Courier/Mono fonts are code). Its characters are exact; its line order may '
              'not be the reading order.')
HINT_SCAN_LAYER = ('- SCANNER OCR LAYER: the invisible text the scanner added, one line per line: `x y size | font: '
                   'text`. A machine reading, so it may be wrong anywhere; it is a second reading next to the one '
                   'below.')
HINT_OCR = ('- OCR: a machine reading of the image (the extractor below). It may be wrong anywhere: misread letters, '
            'dropped letters, words run together, wrong digits.')
HINT_DOCLING = ('- DOCLING: the blocks an extractor found on the page, as HTML. Block types are usually right; code '
                'blocks lost their line breaks; headings are all h2.')
HINT_STRUCTURE = ('- BOOK STRUCTURE: the headings of the book, decided once for the whole book: title, level (1 part, '
                  '2 chapter, 3 section, 4 subsection), printed page and PDF page. THIS PAGE gives the PDF page and '
                  'its printed page number; EXPECTED ON THIS PAGE lists the entries placed on it. A heading on this '
                  'page that is in the structure takes exactly that level (h1 for level 1 ... h4 for level 4); the '
                  'chapter number or label printed with a chapter title is part of the same heading. A heading not in '
                  'the structure (a level below the contents) is one level below the nearest heading above it.')
HINT_FIGURES = '- FIGURES: the pictures an extractor found on the page, with their ids and positions.'

CHECK = """You check a rebuilt book page against the PAGE IMAGE.
Below: the hints the rebuild had, then the REBUILT XHTML. The rebuild was asked to: leave out running headers, page numbers and footers; keep every printed word exactly (no corrections); join prose words hyphenated at line ends; join print-wrapped code lines back; put charts and pictures in <figure> without their inner text; write a heading printed in capitals with the capitalisation of the BOOK STRUCTURE plus class="smallcaps" (not an issue); use the heading levels of the BOOK STRUCTURE when given (else h1/h2/h3 for chapter/section/subsection); write footnote markers as <sup class="noteref">N</sup> and notes as <aside class="footnote">; mark paragraphs continuing from or to the neighbour pages with class="cont" / class="open" (judged from images you do not have: not an issue).
{hints}
Read the image line by line and list EVERY place where the XHTML differs from what is printed, judged by those rules: a wrong, missing or extra character, word, digit or symbol (code above all), a missing or extra line, sentence or block, wrong reading order, wrong structure (table cells, list, heading level, code block, figure), italic/bold lost or added.
Do not report differences the rules ask for. Report only what you can see in the image.
Reply with JSON only: {{"issues": [{{"kind": "text|code|missing|extra|structure|format", "found": "the XHTML's text (short, exact)", "expected": "what the image shows (short, exact)", "where": "a few words of context"}}]}}. No issues: {{"issues": []}}.
"""
DIFF_NOTE = """
WORD DIFFERENCES (computed by a program, case and punctuation ignored): words a machine reading of this page has but the rebuilt XHTML lacks: {missing}
Words in the rebuilt XHTML that no machine reading has: {extra}
The readings can be wrong too. Look up EACH of these words on the page image and report every one where the XHTML is wrong (a word dropped or added, a misreading kept or introduced). Words the rules leave out (running header, page number, text inside a chart) are not issues.
"""
FIX = ('A check of your XHTML against the page image reported these issues:\n{issues}\n'
       'Look at the image again. Fix each issue the image confirms; keep your text where the image shows the report '
       'is wrong. Reply again with the complete corrected XHTML fragment only.')
GATE_RETRY = 'Your reply has these problems:\n- {problems}\nReply again with the XHTML fragment only.'
NOTE = ('\nA PERSON WHO REVIEWED AN EARLIER REBUILD OF THIS PAGE ASKS (follow it where the page image confirms '
        'it; the image still decides):\n{note}\n')


@dataclass
class PageInput:
    page: int
    page_type: str                 # text | ocr_layer | image
    layer: str                     # text layer listing ('' when none)
    docling: str                   # Docling's blocks of the page as HTML
    readings: list[str]            # plain-text machine readings, for the word differences
    label: str                     # THIS PAGE: PDF page N, printed page P
    entries: list[dict]            # the book structure for the prompt ([]: none)
    expected: list[dict]           # entries placed on this page
    figures: list[dict] = field(default_factory=list)   # {'id', 'where'}
    png: str = ''                  # paths of the page images
    prev_png: str | None = None
    next_png: str | None = None
    png_sha256: str = ''
    image_blank: bool = False      # the page image shows (next to) nothing
    note: str | None = None        # a person's note for this rebuild (redo); not in the digest

    @property
    def blank(self) -> bool:
        """Skipped without a call: nothing read and nothing visible. A page
        the readings missed (a stylised title, a scan Docling could not read,
        a vector drawing) still goes to the rebuild."""
        return self.image_blank and not self.layer.strip() and not self.docling.strip() and not self.figures


# A page image is blank when fewer than this share of its pixels differ from
# its most common gray by more than INK_DELTA (a page number alone at 200 dpi
# is a few hundred pixels: about 1e-4 of the page)
BLANK_INK_SHARE = 1e-4
INK_DELTA = 48


def image_blank(png_path: str) -> bool:
    """Whether the page image is near-uniform (no ink to speak of)."""
    import pymupdf
    pix = pymupdf.Pixmap(png_path)
    if pix.alpha:
        pix = pymupdf.Pixmap(pix, 0)
    if pix.n != 1:
        pix = pymupdf.Pixmap(pymupdf.csGRAY, pix)
    _share, top = pix.color_topusage()
    background = top[0]
    ink = bytes(1 if abs(v - background) > INK_DELTA else 0 for v in range(256))
    return pix.samples.translate(ink).count(1) <= BLANK_INK_SHARE * pix.width * pix.height


def _position(bbox, width: float, height: float) -> str:
    x0, y0, x1, y1 = bbox
    middle = (y0 + y1) / 2 / height if height else 0.5
    where = 'top' if middle < 1 / 3 else ('middle' if middle < 2 / 3 else 'bottom')
    return f'{where} of the page, {round(100 * (x1 - x0) / width) if width else 0}% of its width'


@serialized
def page_input(work: WorkDir, doc, docling: dict | None, probe: dict, structure: dict | None,
               figures: list[dict], page: int) -> PageInput:
    """Everything a page's calls need (read here, in one thread: PyMuPDF
    is not thread-safe)."""
    pdf_page = doc[page - 1]
    kind = probe['page_types'][page - 1]
    layer = text_layer(pdf_page) if kind in ('text', 'ocr_layer') else ''
    dl_html = docling_page_html(docling, page)
    readings = ([pdf_page.get_text()] if layer else []) + [docling_page_text(docling, page)]
    entries = prompt_entries(structure)
    width, height = pdf_page.rect.width, pdf_page.rect.height
    with open(work.page_png(page), 'rb') as f:
        png_sha = hashlib.sha256(f.read()).hexdigest()
    return PageInput(
        page=page, page_type=kind, layer=layer, docling=dl_html, readings=readings,
        label=page_label(structure, page), entries=entries,
        expected=[e for e in entries if e['pdf_page'] == page],
        figures=[{'id': f['id'], 'where': _position(f['bbox'], width, height)}
                 for f in figures if f['page'] == page and f.get('file')],
        png=work.page_png(page),
        prev_png=work.page_png(page - 1) if page > 1 else None,
        next_png=work.page_png(page + 1) if page < doc.page_count else None,
        png_sha256=png_sha, image_blank=image_blank(work.page_png(page)))


def inputs_digest(pi: PageInput, settings: dict) -> str:
    data = {'prompt': PROMPT_VERSION, 'settings': {k: settings[k] for k in PAGE_KEYS},
            'png': pi.png_sha256, 'layer': pi.layer, 'docling': pi.docling, 'label': pi.label,
            'entries': pi.entries, 'figures': pi.figures}
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode('utf-8')).hexdigest()


def needs_work(record: dict | None, digest: str, redo: bool) -> bool:
    """Whether a page is (re)done: no file, failed, named in --redo, or
    stale; a page a person edited or approved only when named in --redo."""
    if redo or record is None:
        return True
    if record.get('status') in KEPT_STATUSES:
        return False
    return record.get('status') == 'failed' or record.get('inputs') != digest


def hints(pi: PageInput) -> tuple[str, str]:
    """(legend, body) of the hints."""
    if pi.page_type == 'text':
        legend = [HINT_LAYER, HINT_DOCLING]
        body = f'TEXT LAYER:\n{pi.layer}\n\nDOCLING:\n{pi.docling}'
    elif pi.page_type == 'ocr_layer':
        legend = [HINT_SCAN_LAYER, HINT_OCR, HINT_DOCLING.replace('an extractor', 'the OCR extractor')]
        body = f'SCANNER OCR LAYER:\n{pi.layer}\n\nOCR / DOCLING:\n{pi.docling}'
    else:
        legend = [HINT_OCR, HINT_DOCLING.replace('an extractor', 'the OCR extractor')]
        body = f'OCR / DOCLING:\n{pi.docling}'
    head = f'THIS PAGE: {pi.label}\n'
    if pi.entries:
        legend.append(HINT_STRUCTURE)
        expected = json.dumps(pi.expected, ensure_ascii=False) if pi.expected else '(none)'
        head = (f'BOOK STRUCTURE:\n{json.dumps(pi.entries, ensure_ascii=False)}\n'
                f'{head}EXPECTED ON THIS PAGE: {expected}\n')
    legend.append(HINT_FIGURES)
    figs = '\n'.join(f'{f["id"]}: {f["where"]}' for f in pi.figures) or '(none found)'
    return '\n'.join(legend), f'{head}FIGURES:\n{figs}\n\n{body}'


def _read(path: str) -> bytes:
    with open(path, 'rb') as f:
        return f.read()


def _gate(text: str):
    xhtml = clean_reply(text)
    problems = shape_problems(xhtml)
    return (xhtml, problems), ('shape' if problems else None)


def _fix_gate(text: str):
    """The gate for a fix: also refuses an empty fix (the rebuild it would
    replace has content, so the page would be lost)."""
    value, problem = _gate(text)
    if problem is None and not value[0].strip():
        return (value[0], ['the fix is empty while the rebuild was not']), 'empty'
    return value, problem


def _note_problems(log: list, reply) -> None:
    """A reply the gate refused: its problems go into its call entry (the
    page record may hold detail; the event record has the code only)."""
    if reply is not None and reply.problem and log:
        log[-1]['problems'] = list(reply.value[1])


def _diff_note(pi: PageInput, xhtml: str) -> tuple[str, dict]:
    missing, extra = word_diff(pi.readings, xhtml)
    note = DIFF_NOTE.format(missing=' '.join(missing[:DIFF_LIST_MAX]) or '(none)',
                            extra=' '.join(extra[:DIFF_LIST_MAX]) or '(none)')
    return note, {'missing': len(missing), 'extra': len(extra)}


def convert_page(pi: PageInput, settings: dict, caller: Caller, digest: str) -> dict:
    """The page record: rebuild → gate → check → fix. Raises RunStopped,
    CancelledError."""
    record = {'version': PAGE_VERSION, 'page': pi.page, 'status': 'ok', 'xhtml': '', 'rebuilt': '',
              'issues': [], 'fixed': False, 'diff': None, 'inputs': digest, 'calls': []}
    if pi.blank:
        record['blank'] = True
        return record
    log = record['calls']
    segment = f'p{pi.page:04d}'
    others = []
    images = [Image(_read(pi.png), 'image/png')]
    if pi.prev_png:
        others.append(f'Image {len(images) + 1} is the previous page')
        images.append(Image(_read(pi.prev_png), 'image/png'))
    if pi.next_png:
        others.append(f'image {len(images) + 1} the next page' if others else f'Image {len(images) + 1} is the next page')
        images.append(Image(_read(pi.next_png), 'image/png'))
    image_line = IMAGES_MORE.format(others=', '.join(others)) if others else IMAGES_ONE
    legend, body = hints(pi)
    note = NOTE.format(note=pi.note) if pi.note else ''
    if pi.note:
        record['note'] = pi.note
    messages = [Message('user', REBUILD.format(images=image_line, hints=legend) + f'\n{body}\n{note}')]
    rebuild = dict(model=settings['rebuild_model'], effort=settings['rebuild_effort'])

    reply = caller.call(kind='rebuild', segment=segment, messages=messages, images=images, log=log,
                        parse=_gate, retry_unusable=False, **rebuild)
    _note_problems(log, reply)
    if reply is not None and reply.problem:
        problems = reply.value[1]
        messages += [Message('assistant', reply.text),
                     Message('user', GATE_RETRY.format(problems='\n- '.join(problems)))]
        reply = caller.call(kind='rebuild', segment=segment, messages=messages, images=images, log=log,
                            parse=_gate, retry_unusable=False, **rebuild)
        _note_problems(log, reply)
    if reply is None or reply.problem:
        record['status'] = 'failed'
        record['error'] = 'no rebuild passed the shape gate' if reply is not None else 'rebuild calls failed'
        if reply is not None:
            record['gate_problems'] = list(reply.value[1])
        return record
    rebuilt = reply.value[0]
    record['rebuilt'] = record['xhtml'] = rebuilt

    check_prompt = CHECK.format(hints=legend) + f'\n{body}\n\nREBUILT XHTML:\n{rebuilt}\n'
    if settings['diff_list']:
        note, record['diff'] = _diff_note(pi, rebuilt)
        check_prompt += note
    checked = caller.call(kind='check', segment=segment, model=settings['check_model'],
                          effort=settings['check_effort'], messages=[Message('user', check_prompt)],
                          images=images[:1], log=log, parse=parse_issues)
    if checked is None:
        record['status'] = 'disputed'
        record['issues'] = [{'kind': 'check_failed', 'found': '', 'expected': '', 'where': 'no usable check reply'}]
        return record
    issues = checked.value
    record['issues'] = issues
    if not issues:
        return record
    messages += [Message('assistant', reply.text),
                 Message('user', FIX.format(issues=json.dumps(issues, ensure_ascii=False, indent=0)))]
    fixed = caller.call(kind='fix', segment=segment, messages=messages, images=images, log=log,
                        parse=_fix_gate if rebuilt.strip() else _gate, retry_unusable=False, **rebuild)
    _note_problems(log, fixed)
    if fixed is None or fixed.problem:
        # why the page is disputed: the check's issues are kept, the fix's fate added
        record['status'] = 'disputed'
        record['issues'] = issues + [
            {'kind': 'fix_rejected', 'found': '', 'expected': '', 'where': '; '.join(fixed.value[1])}
            if fixed is not None else
            {'kind': 'fix_failed', 'found': '', 'expected': '', 'where': 'no usable fix reply: rebuild kept'}]
        return record
    record['xhtml'] = fixed.value[0]
    record['fixed'] = True
    return record


def keep_previous(previous: dict | None, failed: dict) -> dict:
    """A redo that failed does not throw away a page's XHTML: when the
    previous file had some, it is kept (with its `rebuilt` and `inputs`, so
    a stale page is tried again by the next run), an `edited`/`approved`
    page keeps its status and any other becomes `disputed`; the failure is
    added to its issues and the failed calls to its calls."""
    if not previous or not (previous.get('xhtml') or '').strip():
        return failed
    kept = dict(previous)
    if kept.get('status') not in KEPT_STATUSES:
        kept['status'] = 'disputed'
    kept['issues'] = list(previous.get('issues') or []) + [
        {'kind': 'redo_failed', 'found': '', 'expected': '',
         'where': failed.get('error') or 'redo failed: previous XHTML kept'}]
    kept['calls'] = list(previous.get('calls') or []) + list(failed.get('calls') or [])
    return kept


@dataclass
class PagesResult:
    done: int = 0
    counts: dict = field(default_factory=dict)   # status -> pages done in this run
    tokens_in: int = 0
    tokens_out: int = 0


def run_pages(work: WorkDir, todo: list[tuple[PageInput, str]], settings: dict, caller: Caller,
              progress=None, observe=lambda _event, _data: None) -> PagesResult:
    """Convert the pages (PageInput, digest) with `settings['workers']`
    threads, writing each page file when done (then `observe('page', {n,
    status})`). Raises RunStopped (after the pages in flight ended),
    CancelledError (cancelled with pages left) and KeyboardInterrupt (calls
    cancelled)."""
    result = PagesResult()
    lock = threading.Lock()
    total = len(todo)

    def task(pi: PageInput, digest: str):
        if caller.stop_error is not None or caller.cancel.is_set():
            return None
        try:
            record = convert_page(pi, settings, caller, digest)
        except (RunStopped, CancelledError):
            return None
        except Exception as e:  # noqa: BLE001 - one page's bug does not stop the book
            logger.exception('page %d', pi.page)
            record = {'version': PAGE_VERSION, 'page': pi.page, 'status': 'failed', 'xhtml': '', 'rebuilt': '',
                      'issues': [], 'fixed': False, 'diff': None, 'inputs': digest, 'calls': [],
                      'error': f'{type(e).__name__}'}
        if record['status'] == 'failed':
            record = keep_previous(work.read_page(pi.page), record)
        work.write_page(pi.page, record)
        with lock:
            result.done += 1
            result.counts[record['status']] = result.counts.get(record['status'], 0) + 1
            for c in record['calls']:
                result.tokens_in += c.get('tokens_in') or 0
                result.tokens_out += c.get('tokens_out') or 0
            if progress:
                counts = ' '.join(f'{k} {v}' for k, v in sorted(result.counts.items()))
                progress(f'[{result.done}/{total}] p{pi.page:04d} {record["status"]} | {counts} | '
                         f'tokens {result.tokens_in // 1000}k in / {result.tokens_out // 1000}k out')
            observe('page', {'n': pi.page, 'status': page_status(record)})
        return record

    pool = concurrent.futures.ThreadPoolExecutor(max_workers=settings['workers'])
    try:
        futures = [pool.submit(task, pi, digest) for pi, digest in todo]
        for future in concurrent.futures.as_completed(futures):
            future.result()
    except BaseException:
        caller.cancel.set()
        pool.shutdown(wait=True, cancel_futures=True)
        raise
    pool.shutdown(wait=True)
    if caller.stop_error is not None:
        raise RunStopped(caller.stop_error)
    if result.done < total:   # cancelled, or the backend shuts down with the process
        raise CancelledError('cancelled')
    return result


def page_records(work: WorkDir, pages: range) -> dict[int, dict]:
    """The page files that exist, by page."""
    out = {}
    for p in pages:
        if os.path.exists(work.page_json(p)):
            out[p] = work.read_page(p)
    return out
