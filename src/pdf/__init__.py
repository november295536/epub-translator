"""PDF → EPUB stage (design: plan/05-pdf2epub.md).

A PDF becomes an EPUB 3 that the translation pipeline takes unchanged.
Steps, each writing files into a work directory (`WorkDir`), so a run can
stop and resume:

1. probe (`probe.py`) → probe.json: page count, outline, metadata, page types;
2. extract (`extract.py`) → docling.json, figures.json, images/, pages/NNNN.png;
3. structure (`structure.py`) → structure.json: the book's headings, once;
4. pages (`pages.py`) → pages/NNNN.json: rebuild → shape gate → check → fix;
5. generate (`assemble.py`, `epub_writer.py`) → the EPUB;
6. report (`report.py`) → report.html.

`pipeline.run` runs them. Model calls go through the provider of each role
only (image input), via `calls.Caller`. Docling is imported lazily (only the
extract step needs it); PyMuPDF is needed by every step that reads the PDF.
"""
