"""The shape gate: the only deterministic check of a rebuilt page
(plan/05-pdf2epub.md section 3.4). Well-formed XML, the allowed tags, the
allowed attributes and class values, no text outside a block."""

from __future__ import annotations

import html.entities
import re
from collections.abc import Callable

from lxml import etree

BLOCK_TAGS = ('p', 'h1', 'h2', 'h3', 'h4', 'pre', 'blockquote', 'ul', 'ol', 'table', 'figure', 'aside')
TAGS = BLOCK_TAGS + ('code', 'li', 'tr', 'th', 'td', 'img', 'figcaption', 'em', 'strong', 'sup', 'sub', 'a')
TAG_LIST = ' '.join(['p', 'h1', 'h2', 'h3', 'h4', 'pre', 'code', 'blockquote', 'ul', 'ol', 'li', 'table', 'tr',
                     'th', 'td', 'figure', 'img', 'figcaption', 'em', 'strong', 'sup', 'sub', 'a', 'aside'])

# Attributes allowed per tag (class is handled by CLASSES)
ATTRIBUTES = {'img': {'alt', 'src'}, 'a': {'href'}, 'th': {'colspan', 'rowspan'}, 'td': {'colspan', 'rowspan'},
              'ol': {'start', 'type'}}
# Values of the ol attributes (a list continuing from the previous page)
OL_VALUES = {'start': re.compile(r'[1-9]\d{0,5}'), 'type': re.compile(r'[1aAiI]')}
# The class values allowed per tag
CLASSES = {'h1': {'smallcaps'}, 'h2': {'smallcaps'}, 'h3': {'smallcaps'}, 'h4': {'smallcaps'},
           'aside': {'footnote'}, 'p': {'cont', 'open'}, 'sup': {'noteref'}}
# The links kept: http(s) and mailto only
LINK = re.compile(r'(https?://[^\s/?#]+[^\s]*|mailto:[^\s@]+@[^\s@]+)', re.I)
FIGURE_ID = re.compile(r'fig-\d{4}-\d+')

PARSER = etree.XMLParser(resolve_entities=False, no_network=True, recover=False)

_XML_ENTITIES = {'amp', 'lt', 'gt', 'quot', 'apos'}
_ENTITY = re.compile(r'&([A-Za-z][A-Za-z0-9]*);')


def clean_reply(text: str) -> str:
    """A model reply as a fragment: code fences removed, HTML named entities
    (not defined in XML) turned into their characters."""
    text = (text or '').strip()
    m = re.fullmatch(r'```[a-zA-Z]*\n(.*?)\n?```', text, re.S)
    if m:
        text = m.group(1).strip()

    def entity(m):
        name = m.group(1)
        if name in _XML_ENTITIES or name not in html.entities.name2codepoint:
            return m.group(0)
        return chr(html.entities.name2codepoint[name])

    return _ENTITY.sub(entity, text)


def parse_fragment(xhtml: str):
    """The fragment inside a <body> element (raises etree.XMLSyntaxError)."""
    return etree.fromstring(f'<body>{xhtml}</body>'.encode('utf-8'), PARSER)


def shape_problems(xhtml: str) -> list[str]:
    """What is wrong with the shape of `xhtml`, as short sentences for the
    model; empty when it passes."""
    try:
        root = parse_fragment(xhtml)
    except etree.XMLSyntaxError as e:
        return [f'not well-formed XML ({e})']
    problems = []
    bad_tags, bad_attrs, bad_classes, bad_src = set(), set(), set(), set()
    for el in root.iter():
        if el is root:
            continue
        if not isinstance(el.tag, str):
            continue  # a comment or processing instruction: dropped at assembly
        tag = el.tag
        if tag not in TAGS:
            bad_tags.add(tag)
            continue
        for name, value in el.attrib.items():
            if name == 'class':
                if not set(value.split()) or not set(value.split()) <= CLASSES.get(tag, set()):
                    bad_classes.add(f'{tag} class="{value}"')
            elif name not in ATTRIBUTES.get(tag, set()):
                bad_attrs.add(f'{tag}@{name}')
            elif tag == 'img' and name == 'src' and not FIGURE_ID.fullmatch(value):
                bad_src.add(value)
            elif tag == 'ol' and not OL_VALUES[name].fullmatch(value):
                bad_attrs.add(f'ol@{name}="{value}"')
    if bad_tags:
        problems.append('tags not allowed: ' + ', '.join(sorted(bad_tags)))
    if bad_attrs:
        problems.append('attributes not allowed: ' + ', '.join(sorted(bad_attrs)))
    if bad_classes:
        problems.append('class values not allowed: ' + ', '.join(sorted(bad_classes)))
    if bad_src:
        problems.append('img src must be a figure id (fig-NNNN-N) from the FIGURES list: '
                        + ', '.join(sorted(bad_src)))
    loose = (root.text or '').strip() or any((c.tail or '').strip() for c in root)
    inline = sorted({c.tag for c in root if isinstance(c.tag, str) and c.tag not in BLOCK_TAGS and c.tag in TAGS})
    if loose or inline:
        problems.append('text and inline elements must be inside a block element (p, h1-h4, li, ...)'
                        + (f': {", ".join(inline)} at the top level' if inline else ''))
    return problems


# Elements whose text is a separate run of words (cells, items, captions)
_SEPARATED = BLOCK_TAGS + ('li', 'tr', 'th', 'td', 'figcaption')


def text_of(xhtml: str) -> str:
    """The text of a fragment: blocks, list items, table cells and captions
    separated by newlines, inline elements not; '' when it does not parse."""
    try:
        root = parse_fragment(xhtml)
    except etree.XMLSyntaxError:
        return ''
    out: list[str] = []

    def walk(el):
        separated = el.tag in _SEPARATED
        if separated:
            out.append('\n')
        out.append(el.text or '')
        for child in el:
            if isinstance(child.tag, str):
                walk(child)
            out.append(child.tail or '')
        if separated:
            out.append('\n')

    for el in root:
        if isinstance(el.tag, str):
            walk(el)
    return re.sub(r'\n+', '\n', ''.join(out)).strip('\n')


def preview_html(xhtml: str, figure_url: Callable[[str], str | None]) -> str:
    """A page's XHTML as HTML to show inside a web page. It is model output,
    so it is built anew from the allowed tags, attributes and class values:
    any other element is replaced by its content as text, a link keeps only
    an http(s)/mailto address, an image only a figure `figure_url` knows.
    What does not parse is shown as text."""
    out = etree.Element('div')
    try:
        root = parse_fragment(xhtml)
    except etree.XMLSyntaxError:
        etree.SubElement(out, 'pre').text = xhtml
        return _inner_html(out)

    def add_text(parent, text):
        if not text:
            return
        if len(parent):
            parent[-1].tail = (parent[-1].tail or '') + text
        else:
            parent.text = (parent.text or '') + text

    def copy(source, target):
        add_text(target, source.text)
        for el in source:
            if el.tag in TAGS:   # not a comment, an instruction or a foreign element
                child = etree.SubElement(target, el.tag)
                for name, value in el.attrib.items():
                    value = _preview_attribute(el.tag, name, value, figure_url)
                    if value is not None:
                        child.set(name, value)
                if child.get('href'):
                    child.set('target', '_blank')
                    child.set('rel', 'noopener noreferrer')
                copy(el, child)
            elif isinstance(el.tag, str):
                copy(el, target)
            add_text(target, el.tail)

    copy(root, out)
    return _inner_html(out)


def _preview_attribute(tag: str, name: str, value: str, figure_url) -> str | None:
    """The value of an attribute in the preview; None: left out."""
    if name == 'class':
        return ' '.join(c for c in value.split() if c in CLASSES.get(tag, ())) or None
    if name not in ATTRIBUTES.get(tag, ()):
        return None
    if name == 'src':
        return figure_url(value)
    if name == 'href':
        return value if LINK.fullmatch(value) else None
    return value


def _inner_html(div) -> str:
    return etree.tostring(div, encoding='unicode', method='html')[len('<div>'):-len('</div>')]
