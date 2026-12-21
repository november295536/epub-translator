"""Step 5b, write the EPUB 3 (plan/05-pdf2epub.md section 3.5): mimetype,
container, OPF, nav.xhtml and toc.ncx (both: the exporter updates both),
chapters, images and one stylesheet. Chapters suit src/epub/extractor.py
and walk_blocks (code in <pre><code>)."""

from __future__ import annotations

import datetime
import html
import os
import uuid
import zipfile

from src.pdf.assemble import EPUB_NS, Assembly, serialize

CSS = """body { font-family: Georgia, "Times New Roman", serif; line-height: 1.5; margin: 0 5%; }
h1, h2, h3, h4 { font-family: Georgia, serif; line-height: 1.25; }
.smallcaps { font-variant: small-caps; }
pre, code { font-family: Menlo, Consolas, "Courier New", monospace; font-size: 0.9em; }
pre { white-space: pre-wrap; background: #f6f6f6; padding: 0.5em; }
figure { margin: 1em 0; text-align: center; }
figure img { max-width: 100%; height: auto; }
figcaption { font-size: 0.9em; font-style: italic; }
table { border-collapse: collapse; margin: 1em 0; }
th, td { border: 1px solid #999; padding: 0.2em 0.5em; vertical-align: top; }
blockquote { margin: 1em 2em; }
aside.footnote { font-size: 0.85em; margin-top: 1em; }
"""

MEDIA_TYPES = {'.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg'}


def _esc(text: str) -> str:
    return html.escape(text or '', quote=True)


def _chapter_xhtml(title: str, elements: list) -> str:
    body = '\n'.join(serialize(el) for el in elements)
    return ('<?xml version="1.0" encoding="utf-8"?>\n<!DOCTYPE html>\n'
            f'<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="{EPUB_NS}" xml:lang="en" lang="en">\n'
            f'<head>\n<meta charset="utf-8"/>\n<title>{_esc(title)}</title>\n'
            '<link rel="stylesheet" type="text/css" href="style.css"/>\n</head>\n'
            f'<body>\n{body}\n</body>\n</html>\n')


def _toc_items(assembly: Assembly) -> list:
    """(level, text, href) for the table of contents: every h1–h3, or one
    item per chapter that has none."""
    items = []
    for ch in assembly.chapters:
        if ch.headings:
            items += [(lvl, text or ch.title, f'{ch.file}#{hid}') for lvl, text, hid in ch.headings]
        else:
            items.append((None, ch.title, ch.file))
    top = min((lvl for lvl, _t, _h in items if lvl is not None), default=1)
    return [(top if lvl is None else lvl, text, href) for lvl, text, href in items]


def _tree(items: list) -> list:
    root: list = []
    stack = [(0, root)]
    for level, text, href in items:
        while stack[-1][0] >= level:
            stack.pop()
        node = {'text': text, 'href': href, 'children': []}
        stack[-1][1].append(node)
        stack.append((level, node['children']))
    return root


def _nav(tree: list, title: str) -> str:
    def ol(nodes):
        out = ['<ol>']
        for n in nodes:
            out.append(f'<li><a href="{_esc(n["href"])}">{_esc(n["text"])}</a>')
            if n['children']:
                out.append(ol(n['children']))
            out.append('</li>')
        out.append('</ol>')
        return '\n'.join(out)

    return ('<?xml version="1.0" encoding="utf-8"?>\n<!DOCTYPE html>\n'
            f'<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="{EPUB_NS}" xml:lang="en" lang="en">\n'
            f'<head>\n<meta charset="utf-8"/>\n<title>{_esc(title)}</title>\n</head>\n<body>\n'
            f'<nav epub:type="toc" id="toc">\n<h1>Contents</h1>\n{ol(tree)}\n</nav>\n</body>\n</html>\n')


def _ncx(tree: list, title: str, identifier: str) -> str:
    order = [0]

    def points(nodes, depth):
        out = []
        for n in nodes:
            order[0] += 1
            out.append(f'<navPoint id="np-{order[0]}" playOrder="{order[0]}">'
                       f'<navLabel><text>{_esc(n["text"])}</text></navLabel>'
                       f'<content src="{_esc(n["href"])}"/>')
            out += points(n['children'], depth + 1)
            out.append('</navPoint>')
        return out

    def depth(nodes):
        return 1 + max((depth(n['children']) for n in nodes), default=0) if nodes else 0

    body = '\n'.join(points(tree, 1))
    return ('<?xml version="1.0" encoding="utf-8"?>\n'
            '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">\n'
            f'<head><meta name="dtb:uid" content="{_esc(identifier)}"/>'
            f'<meta name="dtb:depth" content="{max(1, depth(tree))}"/>'
            '<meta name="dtb:totalPageCount" content="0"/><meta name="dtb:maxPageNumber" content="0"/></head>\n'
            f'<docTitle><text>{_esc(title)}</text></docTitle>\n<navMap>\n{body}\n</navMap>\n</ncx>\n')


def _opf(title: str, author: str | None, identifier: str, chapters: list, images: list) -> str:
    modified = datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    manifest = ['<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>',
                '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>',
                '<item id="css" href="style.css" media-type="text/css"/>']
    for ch in chapters:
        manifest.append(f'<item id="{ch.file.rsplit(".", 1)[0]}" href="{ch.file}" '
                        'media-type="application/xhtml+xml"/>')
    for n, name in enumerate(images, start=1):
        ext = os.path.splitext(name)[1].lower()
        manifest.append(f'<item id="img-{n}" href="{_esc(name)}" media-type="{MEDIA_TYPES.get(ext, "image/png")}"/>')
    spine = '\n'.join(f'<itemref idref="{ch.file.rsplit(".", 1)[0]}"/>' for ch in chapters)
    creator = f'<dc:creator>{_esc(author)}</dc:creator>\n' if author else ''
    return ('<?xml version="1.0" encoding="utf-8"?>\n'
            '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="bookid" xml:lang="en">\n'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">\n'
            f'<dc:identifier id="bookid">{_esc(identifier)}</dc:identifier>\n'
            f'<dc:title>{_esc(title)}</dc:title>\n{creator}'
            '<dc:language>en</dc:language>\n'
            f'<meta property="dcterms:modified">{modified}</meta>\n</metadata>\n'
            '<manifest>\n' + '\n'.join(manifest) + '\n</manifest>\n'
            f'<spine toc="ncx">\n{spine}\n</spine>\n</package>\n')


def write_epub(path: str, assembly: Assembly, *, title: str, author: str | None, pdf_sha256: str,
               work_dir: str) -> None:
    """Write the EPUB to `path` (atomically). Image files are read from
    `work_dir` (assembly.images: EPUB name -> work directory path)."""
    identifier = f'urn:uuid:{uuid.uuid5(uuid.NAMESPACE_URL, "pdf2epub:" + pdf_sha256)}'
    tree = _tree(_toc_items(assembly))
    images = sorted(assembly.images)
    path = os.path.abspath(path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + '.tmp'
    with zipfile.ZipFile(tmp, 'w') as zf:
        zf.writestr(zipfile.ZipInfo('mimetype'), 'application/epub+zip', compress_type=zipfile.ZIP_STORED)

        def put(name, data):
            zf.writestr(name, data, compress_type=zipfile.ZIP_DEFLATED)

        put('META-INF/container.xml',
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">\n'
            '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>'
            '</rootfiles>\n</container>\n')
        put('OEBPS/content.opf', _opf(title, author, identifier, assembly.chapters, images))
        put('OEBPS/nav.xhtml', _nav(tree, title))
        put('OEBPS/toc.ncx', _ncx(tree, title, identifier))
        put('OEBPS/style.css', CSS)
        for ch in assembly.chapters:
            put(f'OEBPS/{ch.file}', _chapter_xhtml(ch.title, ch.elements))
        for name in images:
            with open(os.path.join(work_dir, assembly.images[name]), 'rb') as f:
                zf.writestr(f'OEBPS/{name}', f.read(), compress_type=zipfile.ZIP_STORED)
    os.replace(tmp, path)
