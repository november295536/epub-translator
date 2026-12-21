"""Step 5a, assemble (no model call): the pages' XHTML as chapters
(plan/05-pdf2epub.md section 3.5).

- pages in order; a `p.open` and the next page's `p.cont` become one
  paragraph (a hyphen at the join is dropped when the next word starts lower
  case); no join across a page that is missing or failed;
- a new chapter at each h1/h2 (a structure from the outline or the contents:
  part and chapter headings), or at each h1 (`inferred`); what comes before
  the first is a front-matter chapter;
- footnotes: matched to their markers on the same page, moved to the end of
  their chapter as `<aside epub:type="footnote" id="fn-N">`, markers become
  `<a epub:type="noteref" href="#fn-N">`, numbered per chapter;
- figures: `src="fig-…"` → the image file; an unknown id: the figure keeps
  its caption without the image and the page is reported;
- `cont`/`open` classes removed; `smallcaps` and `footnote` stay."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from lxml import etree

from src.pdf.xhtml import PARSER

EPUB_NS = 'http://www.idpf.org/2007/ops'
EPUB_TYPE = f'{{{EPUB_NS}}}type'
_NOTE = 'data-note'
_PAGE = 'data-page'


@dataclass
class Chapter:
    file: str
    title: str
    elements: list                      # lxml elements of the body, in order
    headings: list = field(default_factory=list)   # (level, text, id)


@dataclass
class Assembly:
    chapters: list
    problems: list                      # (page, message)
    images: dict                        # file name in the EPUB -> path in the work directory


def _classes(el) -> set:
    return set((el.get('class') or '').split())


def _set_classes(el, classes: set) -> None:
    if classes:
        el.set('class', ' '.join(sorted(classes)))
    elif 'class' in el.attrib:
        del el.attrib['class']


def _text(el) -> str:
    return ' '.join(''.join(el.itertext()).split())


def _join(open_p, cont_p) -> None:
    """Append `cont_p`'s content to `open_p`."""
    last = open_p[-1] if len(open_p) else None
    tail = (last.tail if last is not None else open_p.text) or ''
    head = cont_p.text or ''
    tail = tail.rstrip()
    lead = head.lstrip()
    if re.search(r'[A-Za-z]-$', tail) and lead[:1].islower():
        joined = tail[:-1] + lead
    elif lead or len(cont_p):
        joined = tail + ' ' + lead
    else:
        joined = tail
    if last is not None:
        last.tail = joined
    else:
        open_p.text = joined
    for child in list(cont_p):
        open_p.append(child)


def _page_elements(page: int, xhtml: str, problems: list, next_note: list) -> list:
    try:
        # The epub prefix declared on the root, so epub:type serializes with it
        root = etree.fromstring(f'<body xmlns:epub="{EPUB_NS}">{xhtml}</body>'.encode('utf-8'), PARSER)
    except etree.XMLSyntaxError as e:
        problems.append((page, f'XHTML does not parse: {e}'))
        return []
    for node in list(root.iter()):
        if not isinstance(node.tag, str):   # comments, processing instructions
            parent = node.getparent()
            if parent is not None:
                if node.tail:
                    prev = node.getprevious()
                    if prev is not None:
                        prev.tail = (prev.tail or '') + node.tail
                    else:
                        parent.text = (parent.text or '') + node.tail
                parent.remove(node)
    elements = [el for el in root]
    # Footnotes of this page: notes by their label, then markers outside notes
    notes = {}
    for el in elements:
        if el.tag == 'aside' and 'footnote' in _classes(el):
            next_note[0] += 1
            el.set(_NOTE, str(next_note[0]))
            sup = el.find('sup')
            label = sup.text.strip() if sup is not None and sup.text else None
            if label and label not in notes:
                notes[label] = str(next_note[0])
    for el in elements:
        if el.tag == 'aside' and 'footnote' in _classes(el):
            continue
        for sup in el.iter('sup'):
            label = (sup.text or '').strip()
            if label in notes and len(sup) == 0:
                sup.set(_NOTE, notes.pop(label))
    for el in elements:
        el.set(_PAGE, str(page))
    return elements


def assemble(records: dict[int, dict], structured: bool, figure_files: dict[str, str]) -> Assembly:
    """Chapters from the page records (by page; None: a page without a
    file, which like a failed one is left out and breaks a paragraph join); `structured`: the structure
    came from the outline or the contents; `figure_files`: figure id → its
    file in the work directory (e.g. images/fig-0045-1.png)."""
    problems: list = []
    stream: list = []
    next_note = [0]
    open_p = None
    for page in sorted(records):
        record = records[page]
        if record is None or record.get('status') == 'failed':
            problems.append((page, 'page not converted (failed or missing): left out'))
            open_p = None
            continue
        if not (record.get('xhtml') or '').strip():
            continue  # blank or nothing to keep: does not break a paragraph
        elements = _page_elements(page, record['xhtml'], problems, next_note)
        if open_p is not None:
            for el in elements:
                if el.tag in ('h1', 'h2', 'h3', 'h4'):
                    break
                if el.tag == 'p':
                    if 'cont' in _classes(el):
                        _join(open_p, el)
                        elements.remove(el)
                    break
        stream.extend(elements)
        last_p = next((el for el in reversed(elements) if el.tag == 'p'), None)
        open_p = last_p if last_p is not None and 'open' in _classes(last_p) else None

    split = ('h1', 'h2') if structured else ('h1',)
    groups: list[list] = [[]]
    for el in stream:
        if el.tag in split and groups[-1]:
            groups.append([])
        groups[-1].append(el)
    groups = [g for g in groups if g]

    images: dict = {}
    chapters = []
    for n, group in enumerate(groups, start=1):
        chapters.append(_chapter(n, group, figure_files, images, problems))
    return Assembly(chapters=chapters, problems=problems, images=images)


def _chapter(n: int, elements: list, figure_files: dict, images: dict, problems: list) -> Chapter:
    file = f'chapter-{n:03d}.xhtml'
    body = [el for el in elements if not (el.tag == 'aside' and el.get(_NOTE))]
    notes = [el for el in elements if el.tag == 'aside' and el.get(_NOTE)]
    # Footnotes: numbered per chapter in the order of their notes
    numbers = {}
    for i, note in enumerate(notes, start=1):
        numbers[note.get(_NOTE)] = i
        note.set('id', f'fn-{i}')
        note.set(EPUB_TYPE, 'footnote')
        sup = note.find('sup')
        if sup is not None:
            sup.text = str(i)
    for el in body:
        for sup in list(el.iter('sup')):
            key = sup.get(_NOTE)
            if key is None:
                continue
            del sup.attrib[_NOTE]
            if key in numbers:
                i = numbers[key]
                sup.text = None
                a = etree.SubElement(sup, 'a')
                a.set(EPUB_TYPE, 'noteref')
                a.set('href', f'#fn-{i}')
                a.set('id', f'fnref-{i}')
                a.text = str(i)
    elements = body + notes
    for el in elements:
        page = el.get(_PAGE)
        for img in list(el.iter('img')):
            src = img.get('src')
            if src in figure_files:
                name = 'images/' + figure_files[src].rsplit('/', 1)[-1]
                images[name] = figure_files[src]
                img.set('src', name)
                if img.get('alt') is None:
                    img.set('alt', '')
            else:
                problems.append((int(page), f'figure without an image ({src or "no id"}): kept without it'))
                parent = img.getparent()
                if img.tail:
                    prev = img.getprevious()
                    if prev is not None:
                        prev.tail = (prev.tail or '') + img.tail
                    else:
                        parent.text = (parent.text or '') + img.tail
                parent.remove(img)
        for fig in list(el.iter('figure')):
            if len(fig) == 0 and not (fig.text or '').strip():
                parent = fig.getparent()
                if parent is not None:
                    parent.remove(fig)
        for node in el.iter():
            classes = _classes(node) - {'cont', 'open'}
            _set_classes(node, classes)
            for key in (_NOTE, _PAGE):
                if key in node.attrib:
                    del node.attrib[key]
    elements = [el for el in elements if not (el.tag == 'figure' and len(el) == 0 and not (el.text or '').strip())]
    headings = []
    for el in elements:
        for h in el.iter('h1', 'h2', 'h3'):
            hid = f'sec-{len(headings) + 1}'
            h.set('id', hid)
            headings.append((int(h.tag[1]), _text(h), hid))
    title = headings[0][1] if headings else ('Front matter' if n == 1 else f'Part {n}')
    return Chapter(file=file, title=title, elements=elements, headings=headings)


def serialize(el) -> str:
    """One body element as XHTML (the epub namespace is declared on the
    document's root)."""
    text = etree.tostring(el, encoding='unicode', with_tail=False)
    return text.replace(f' xmlns:epub="{EPUB_NS}"', '')
