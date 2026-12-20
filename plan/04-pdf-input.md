# PDF input: extractor bake-off (spike)

Status: PRELIMINARY. Date: 2026-12-20/21. Branch `spike/pdf-bakeoff`. No change to `src/`.

Goal: a PDF → EPUB front stage, so that a PDF book can go through the existing pipeline
(extract → blocks → segments → translate → review → export). Before writing it we pick an
existing PDF extractor by measurement. This document records the method, the numbers and a
preliminary choice. Two sections are left open for the orchestrator (marked TODO).

Privacy: the two sample books are copyrighted. They are called *book A* and *book B* here; no
title, identifier or text of theirs appears in this document or in the scripts, and neither
the PDFs nor any tool output is committed. The scripts take the PDF paths as arguments.

## 1. Inputs

| Document | Kind | Pages used | Why |
|---|---|---|---|
| Book A | text-based PDF, 256 pages, born-digital (iText), running header + folio on every page, code in Python/MATLAB/R set in a monospace font with print-wrapped lines, vector and raster figures, tables, outline (bookmarks) with 3 levels | 11 pages chosen by script | the main target: programming/trading books |
| Book B | scanned book, 308 pages, every page one image (JPEG 2000 + JBIG2 mask, 500 ppi) with an invisible OCR text layer from the scanner (font GlyphLessFont, render mode 3; a PDF reader shows it as not selectable), no outline | 7 pages chosen by script | scanned books |
| Paper | arXiv 1512.03385v1 (a two-column conference paper with an appendix), 12 pages, 14 tables, 7 figures | all 12 | two-column reading order, tables |

The public-domain scan suggested in the brief was replaced by book B (a real scan the user
supplied).

### 1.1 Test pages (`scripts/verify/pdf_testset.py`)

Book A (`pdf_testset.py BOOK.pdf --out-dir DIR`): page numbers are PDF page indexes (1-based)
of the full book; "sub" is the page in the cut test PDF.

| Page | Sub | Reason (as printed by the script) |
|---|---|---|
| 9 | 1 | front matter: table of contents (outline entry "Contents") |
| 25 | 2 | chapter start: first outline chapter |
| 31 | 3 | continuation: last body paragraph runs on to the next page (first such pair) |
| 32 | 4 | continuation: page that finishes the paragraph of the previous page |
| 47 | 5 | figure: vector drawing under a FIGURE caption, no raster image (16 drawing items) |
| 79 | 6 | figure: raster image under a FIGURE caption (first such page) |
| 88 | 7 | code: MATLAB page with most monospace text (1178 chars, 2 monospace lines ending in a hyphen) |
| 93 | 8 | code: Python page with most monospace text (1394 chars, 3 lines ending in a hyphen) |
| 117 | 9 | chapter start: middle outline chapter (5 of 8) |
| 202 | 10 | code: R page with most monospace text (1528 chars, 1 line ending in a hyphen) |
| 208 | 11 | table: most aligned multi-cell rows on a page without code (17 rows) |
| — | — | footnote: no page with a detectable footnote (the book has none: its superscripts are exponents) |

The table on page 208 has no "TABLE" caption, so the expected table count (1) is given on the
command line (`--tables-expected 1`); the expected figures (2) are the two FIGURE captions.
The contents page and the two chapter-start pages also carry small raster ornaments (3 images
that are not figures).

Book B (`pdf_testset.py BOOK.pdf --out-dir DIR --scanned`, from the OCR words and the page
images):

| Page | Sub | Reason |
|---|---|---|
| 8 | 1 | front matter: table of contents (first page with "contents" in its header line) |
| 45 | 2 | chapter start: 1 of 9 pages after the contents that follow a blank page and have no header line |
| 46 | 3 | continuation: last body paragraph runs on to the next page |
| 47 | 4 | continuation: page that finishes the paragraph of the previous page |
| 52 | 5 | figure: "Figure" caption, 5% of the page dark outside OCR words (chart) |
| 58 | 6 | figure: "Figure" caption, 2% of the page dark outside OCR words (chart) |
| 65 | 7 | chapter start: 2 of 9 |
| — | — | table: none detected after the first chapter start (the book's figures are charts) |

## 2. Method

Each tool ran on the three test PDFs (book A's 11 pages, book B's 7 pages, the paper) one
at a time, under `/usr/bin/time -l`, from a separate virtualenv per tool (Python 3.12, uv) in
a scratch folder, never the project venv. Settings: each tool's default for macOS; MPS where
the tool supports it. For book B each tool ran twice where it has a switch: default (it may
use the scanner's text layer) and forced OCR that ignores it. A few extra variants were run
where the default looked like it left quality on the table (Calibre `--enable-heuristics`,
Docling `--enrich-code`, Marker `--mode balanced`/`accurate`).

`scripts/verify/pdf_bakeoff.py --pdf SUB.pdf [--testset testset.json] [--source BOOK.pdf]
--result NAME=DIR ...` scores the outputs and prints numbers only (its docstring has the exact
definitions):

- **recall / precision**: word multiset of the output against the PDF text layer of the same
  pages (`pdftotext` per page; header band cut; a folio line at the page bottom dropped;
  NFKC, same de-hyphenation and lowercasing on both sides). Recall low = dropped text,
  precision low = invented, garbled or repeated text. Text inside vector figures (axis labels)
  is in the reference, so a tool that renders a figure as an image loses those words: that
  costs Docling and MinerU about 1–3 points of recall on book A and the paper.
- **bigram recall**: share of the reference's adjacent word pairs found in the output; a proxy
  for reading order (interleaved columns or moved blocks lower it).
- **residue**: running-header strings beyond their count in the reference body; paragraphs
  that are only a folio.
- **broken joins**: paragraph without terminal punctuation followed by one starting lowercase.
- **code** (book A only; 127 monospace source lines, 1372 tokens): code blocks (`<pre>` or
  fenced); *lines kept* = share of source monospace lines found as an identical line inside a
  code block; *tokens in order* = share of source code tokens matched in order by tokens inside
  code blocks (case-sensitive); *wrapped comments*: the 22 source lines that are a comment
  wrapped by the print layout (they become syntax errors if left on their own line): left
  split vs joined back.
- **tables / images / headings**: `<table>` or markdown tables, `<img>` or `![]()`, headings
  found for the outline entries of the chosen pages (book A: 7 entries over levels 1–3) and the
  heading levels the tool used.
- **s/page, memory**: wall time of the whole command (model loading included) over the pages;
  maximum RSS and macOS "peak memory footprint" (the latter includes MPS/GPU memory).

For book B the reference is the scanner's own OCR layer, which has errors of its own: there
recall/precision measure *agreement with that OCR*, not truth. Truth is approached by the
pairwise agreement between tools and a spot check of the differing words (section 4.2).

## 3. Results

### 3.1 Book A (text-based, 11 pages, 2538 reference words)

| Tool / variant | recall | precision | bigram | joins | header residue | folios | code blocks | lines kept | tokens in order | wrapped comments split / joined | tables (exp. 1) | images (2 figures + 3 ornaments) | headings: found of 7 / levels used | s/page | RSS MB | footprint MB |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| Calibre | 0.998 | 0.981 | 0.985 | 154 | 4 | 3 | 0 | 0 | 0 | 0 / 0 | 0 | 4 | 1 / [2] | 0.11 | 152 | 93 |
| Calibre `--enable-heuristics` | 0.994 | 0.973 | 0.978 | 42 | 4 | 3 | 0 | 0 | 0 | 0 / 0 | 0 | 4 | 1 / [2] | 0.11 | 159 | 93 |
| Docling | 0.968 | 0.997 | 0.961 | 0 | 0 | 0 | 7 | 0.008 | 0.993 | 0 / 19* | 2 | 4 | 5 / [2] | 1.61 | 1240 | 2438 |
| Docling `--enrich-code` (CPU) | 0.968 | 0.968 | 0.955 | 0 | 1 | 0 | 7 | 0.858 | 0.984 | 19 / 0 | 2 | 4 | 5 / [2] | 53.8 | 2961 | 3637 |
| Marker (auto = fast on MPS) | 0.985 | 0.995 | 0.973 | 2 | 0 | 0 | 0 | 0 | 0 | 0 / 0 | 2 | 0 | 6 / [2] | 0.36 | 914 | 848 |
| Marker `--mode balanced` | 0.989 | 0.995 | 0.977 | 2 | 0 | 0 | 0 | 0 | 0 | 0 / 0 | 2 | 0 | 6 / [2] | 0.53 | 1061 | 1050 |
| MinerU (default tier) | 0.976 | 0.996 | 0.968 | 1 | 0 | 0 | 5 | 0.732 | 0.986 | 18 / 1 | 1 | 2 | 6 / [1, 2] | 7.48 | 2494 | 4762 |

\* Docling's "joined" is an artefact: it joins *every* line of a code block into one line
(lines kept 0.008), so a wrapped comment is "joined" along with all the code after it.

Structural observations (no text quoted):

- **Calibre** keeps almost every word but writes one paragraph per printed line in many places
  (335 paragraphs for 11 pages; 154 broken joins), keeps the running header (4 strings) and 3
  folios in the body, makes no code blocks (code becomes paragraphs) and no tables, and
  exports only raster images: the vector figure on page 47 is lost, the 4 images are the
  raster figure plus 3 ornaments. Headings: 1 of 7. Heuristics mode reduces broken joins to
  42 and nothing else. On the paper, `--enable-heuristics` ran at 100% CPU for over 5 minutes
  and was stopped.
- **Docling** has clean paragraphs (0 broken joins, 0 header/folio residue), finds both
  figures plus the ornaments (4 image files: two of ornament size, two of figure size, so the vector figure is apparently exported as a cropped render; to confirm visually), the table (and renders the
  contents page as a second table), and 5 of 7 headings, but **all at one level** (h2). Its
  code blocks hold the right tokens in the right order (0.993) but **every code block is one
  line**: line breaks are lost in HTML, Markdown and its JSON alike, so a `#`/`%` comment
  swallows the code after it. `--enrich-code` restores the lines (0.858 kept) but leaves the
  wrapped comments split, costs precision (0.968: it rewrites some tokens) and is CPU-only
  (MPS refused) at 54 s/page.
- **Marker 2.2.1** has the best recall among the layout tools and clean paragraphs, but on
  MPS its default ("fast": Indra ONNX layout/OCR) and "balanced" modes recognised **no code
  block and no picture at all** (its block counts list Text, SectionHeader, Table, PageHeader,
  ListGroup, TableOfContents; no Code, no Picture/Figure): code is flattened into
  paragraphs and the EPUB would have no figures. Headings 6 of 7, one level. The "accurate"
  (full Surya VLM) mode needs `llama-server` from llama.cpp and could not be run (section 5).
- **MinerU 4.4.6** is the only tool with **code blocks that keep their lines** at a normal
  speed (0.732 lines kept, 0.986 tokens in order), the only one with **two heading levels**,
  and finds the table and exports 2 images (embedded as base64 in its Markdown; which two is for the visual check). But it reads the page as an image:
  in code it changed letter case and dropped characters in a few tokens (so exact code is not
  guaranteed), it lost indentation (the 18 wrapped comment lines are still split, now no
  longer even indented), and it is the slowest and largest (7.5 s/page on 11 pages including
  model load; 4.8 GB footprint).

### 3.2 Book B (scanned, 7 pages, 2273 words in the scanner's OCR layer)

| Tool / variant | recall vs scanner OCR | precision vs scanner OCR | bigram | joins | header residue | tables | images (2 charts) | headings / levels | s/page | RSS MB | footprint MB |
|---|---|---|---|---|---|---|---|---|---|---|---|
| Calibre | 0.000 | — | 0 | 0 | 0 | 0 | 14 | 0 | 29.0 | 333 | 119 |
| Docling (default) | 0.967 | 0.993 | 0.935 | 1 | 1 | 1 | 4 | 6 / [2] | 1.96 | 1776 | 3214 |
| Docling `--ocr-mode full_page` | 0.969 | 0.995 | 0.937 | 2 | 1 | 1 | 4 | 6 / [2] | 1.94 | 1994 | 3343 |
| Marker (default) | 0.987 | 0.976 | 0.946 | 1 | 2 | 2 | 0 | 7 / [2] | 0.85 | 1664 | 1598 |
| Marker `--force_ocr` | 0.987 | 0.976 | 0.946 | 1 | 2 | 2 | 0 | 7 / [2] | 0.78 | 1676 | 1610 |
| MinerU (default `--ocr-mode auto`) | 0.971 | 0.994 | 0.939 | 0 | 1 | 0 | 3 | 5 / [1, 2] | 11.45 | 2539 | 3567 |
| MinerU `--ocr-mode ocr` | 0.971 | 0.994 | 0.939 | 0 | 1 | 0 | 3 | 5 / [1, 2] | 11.03 | 2538 | 3553 |

Agreement between tools (word-multiset F1): Docling~MinerU 0.994, Docling~Marker 0.976,
Marker~MinerU 0.979; default vs forced OCR: Docling 0.997, Marker 1.000, MinerU 1.000.

- **Calibre** ignores the invisible text layer: 0 words; each page becomes images (14 image
  files for 7 pages) and the conversion took 203 s. Calibre is not an option for scans.
- Marker and MinerU give identical output with and without forced OCR, and Marker's metadata
  says it used OCR (Surya) on every page in both runs: on this scan the three layout tools
  already OCR the page image by default instead of trusting the scanner's layer.
- The ~3% "missing" words common to Docling and MinerU are mostly chart axis labels and dates
  that the scanner's OCR read inside the two charts and the tools leave in the image.

### 3.3 Paper (two-column, 12 pages, 10466 reference words, 14 tables, 7 figures)

| Tool | recall | precision | bigram | joins | folios | tables (exp. 14) | images (exp. 7) | headings | s/page | RSS MB | footprint MB |
|---|---|---|---|---|---|---|---|---|---|---|---|
| Calibre | 0.975 | 0.965 | 0.855 | 320 | 12 | 0 | 0 | 1 | 0.20 | 160 | 101 |
| Docling | 0.942 | 0.998 | 0.903 | 0 | 0 | 15 | 7 | 22 | 1.35 | 1269 | 3657 |
| Marker | 0.966 | 0.988 | 0.924 | 7 | 0 | 19 | 0 | 22 | 0.72 | 1572 | 1505 |
| MinerU | 0.930 | 0.983 | 0.888 | 0 | 0 | 15 | 12 | 22 | 10.65 | 2559 | 5048 |

Calibre's low bigram recall (0.855) and 682 paragraphs show columns broken into lines; the
three layout tools read the columns in order. Docling and MinerU drop the text inside vector
figures (lower recall, highest precision); Marker splits some tables (19 for 14) and again
exports no image. Docling is the only tool with images = figures.

### 3.4 Full-book throughput (book A, 256 pages)

Whole book in one command, same settings as above (Calibre not repeated: 0.1 s/page):

| Tool | wall time | s/page | RSS MB | footprint MB | result |
|---|---|---|---|---|---|
| Docling | 181 s | 0.71 | 2070 | 6401 | completed |
| Marker | 28 s | — | 1872 | 1775 | **crashed** (`TypeError` in its section-header processor, `sectionheader.py`), no output |
| MinerU | 823 s | 3.22 | 3711 | 7700 | completed (log: "hybrid" backend, 4 windows of 64 pages, a llama.cpp VLM for part of the page content) |

The per-page cost on 7–12 test pages is dominated by model loading; on a whole book Docling
runs at about 0.7 s/page and MinerU at about 3.2 s/page. Both peak at 6–8 GB footprint, a
large share of a 16 GB machine: run one conversion at a time.

## 4. Observations the numbers miss

1. **Code fidelity is a structural problem none of the defaults solves.** The print layout
   wraps long code lines and comments (22 wrapped comment lines and 6 hyphen splits on 3 code
   pages). No tool rejoins them correctly: Docling joins everything (one line per block),
   MinerU and Docling `--enrich-code` keep the print lines. Because the source PDF has a real
   text layer with monospace fonts and x positions, code can be rebuilt *deterministically*
   from PyMuPDF spans (font = monospace, indent from x0, a continuation line indented deeper
   than its comment start) better than any of the four tools; MinerU's OCR-based code also
   changed letters, which a text-layer path cannot do.
2. **Heading levels**: only MinerU produced two levels; the others flatten everything to one
   level. For book A the PDF outline (bookmarks) gives the true levels and titles, so the front
   stage should take headings from the outline when there is one, whatever the tool.
3. **Running headers and folios**: all three layout tools remove them (0–2 residue strings);
   Calibre does not.
4. **Ornaments vs figures**: Docling and Calibre export decorative chapter ornaments as images;
   MinerU exported 2 images; Marker exports nothing.
5. **Scans**: on book B all three layout tools reached 0.97–0.99 agreement with the scanner's
   OCR and with each other; which is closer to the page is the spot check below (4.1), not a
   number.
6. **Recall vs vector figures**: Docling's and MinerU's lower recall on book A and the paper is
   mostly figure-internal text (axis labels) that is correctly kept inside the figure image.
7. **Not measured**: inline formatting (italic/bold), lists, footnotes (book A has none),
   tables' cell structure (only counted), figure crop quality, math. These need the visual
   check.

### 4.1 Spot check, book B (differing words, counted, not quoted)

Words each tool output beyond the scanner's OCR, sorted by hand into corrections of the
scanner's OCR and the tool's own errors:

| Tool | extra words | corrections of the scanner OCR | own errors | words the scanner OCR has and the tool lacks |
|---|---|---|---|---|
| Docling (default) | 15 | 7 (a run-together word split in three, a misread capital, a split possessive, a garbled long word read right twice) | 8: truncated endings (last letter missing, 4), one run-together pair, 3 misreads | 75 |
| Docling `full_page` | 12 | 6 | 6 (same kinds, truncations again) | 71 |
| Marker | 54 | 8 (the same corrections, plus the contents header) | about 8 in chart text (garbled labels), a footnote marker glued to a word, 2 misread words; the other ~38 are chart axis labels, months and numbers it OCRs inside the charts | 30 |
| MinerU | 13 | 13 (the same corrections plus two hyphen/suffix fixes) | none seen | 66 |

The "lacks" column is mostly chart labels and the chapter numbers of chapter-start pages
(and, for Docling, the words it truncated). So on this scan MinerU's body text looks
cleanest, Marker reads the most (chart text included, some of it garbled), and Docling's
ocrmac OCR has a systematic truncated-ending error. This is one 7-page sample.

## 5. Install notes, versions, licences

Machine: macOS 26 arm64, 10 cores, 16 GB RAM. Python 3.12.7, one uv venv per tool.

| Tool | Version | Licence (from the installed package) | Install | Notes |
|---|---|---|---|---|
| Calibre `ebook-convert` | 8.5.0 | GPL-3 | already installed (app) | no OCR; text-layer only |
| Docling | 2.159.1 (core 2.110.0, models 4.0.6, parse 7.29.1; torch 2.16.0) | MIT | `uv pip install docling ocrmac` (1.1 GB venv) | the default OCR engine (auto → RapidOCR on torch) failed on MPS (`torch.load weights_only` error on its checkpoint); `--ocr-engine ocrmac` (macOS Vision) works and was used for every run. `--enrich-code` is CPU-only. |
| Marker | marker-pdf 2.2.1 (surya-ocr 0.24.1, indra-ocr 1.3.1, onnxruntime 1.32.0) | code Apache-2.0 (no longer GPL-3 in this version); models OpenRAIL-M (README badge) | `uv pip install marker-pdf` (430 MB venv; no torch) | default on MPS = "fast" (Indra ONNX). `--mode accurate` needs `llama-server` (llama.cpp: `brew install llama.cpp` or `LLAMA_CPP_BINARY`); not installed: running a downloaded llama.cpp binary was blocked by this session's permission policy, so the VLM mode is untested. |
| MinerU | 4.4.6 (torch 2.16.0) | "MinerU Open Source License": Apache-2.0 plus a commercial threshold (100 M MAU or USD 20 M monthly revenue) and an attribution duty for online services (no longer AGPL in this version) | `uv pip install mineru` (the `[core]` extra no longer exists; 1.3 GB venv, ~1.2 GB models from Hugging Face on first run) | the CLI was rewritten: `mineru` is now a "document library" client with telemetry and a server; batch parsing is `mineru-kit parse IN -o OUT [--ocr-mode auto|txt|ocr] [--tier ...]` (tier default "standard" on MPS). Run with `MINERU_TELEMETRY_DISABLED=1`; never with `--remote` (that uploads to mineru.net). First run hung for 6 min in a safetensors model-loading deadlock after the download (0% CPU) and was stopped; the second run worked. |
| PyMuPDF (scripts) | 2.3 (MuPDF 1.28.7) | AGPL-3 / commercial | `uv pip install pymupdf` | |
| poppler `pdftotext` | 26.04.0 | GPL | installed | reference text layer |

The project itself is AGPL-3, so every licence above is compatible for a local tool;
MinerU's attribution clause matters only for an online service.

Commands (each run inside its output folder, under `/usr/bin/time -l`):

```text
ebook-convert IN.pdf out.epub [--enable-heuristics]
docling convert IN.pdf --to html --to md --image-export-mode referenced --device mps --ocr-engine ocrmac --output . [--ocr-mode full_page] [--enrich-code --device cpu]
marker_single IN.pdf --output_format html --output_dir . --disable_tqdm [--force_ocr] [--mode balanced]
MINERU_TELEMETRY_DISABLED=1 mineru-kit parse IN.pdf -o . -f markdown [--ocr-mode ocr]
python3 -I scripts/verify/pdf_testset.py BOOK.pdf --out-dir DIR [--scanned]
python3 -I scripts/verify/pdf_bakeoff.py --pdf DIR/testset.pdf --testset DIR/testset.json [--source BOOK.pdf] \
    [--tables-expected N] [--figures-expected N] --result NAME=OUTDIR ... [--json FILE]
```

## 6. Preliminary recommendation

**Docling as the extractor for text-based PDFs (prose, layout, tables, figures), with code
blocks and heading levels rebuilt from the PDF text layer and outline by our own code. For
scanned books no winner yet: MinerU had the cleanest OCR text in the spot check, Marker the
most complete, Docling (ocrmac) a systematic error; decide after the visual check.**

Reasons:

- Docling has the best structure per second on text-based PDFs: 0 broken joins, 0 header or
  folio residue, figures exported (including vector figures) on book A and exactly 7 of 7 on
  the paper, tables found, highest precision (0.997–0.998), 1.3–2 s/page, MIT licence, a
  stable Python API (`DocumentConverter`) and a document model with page/bbox provenance per
  item, which is what lets us replace its code blocks with text-layer code from the same
  region. It converted the whole 256-page book in 3 minutes.
- Its two weaknesses are fixable on our side: code line breaks (rebuild from PyMuPDF
  monospace spans in the code item's bbox; the text layer also lets us rejoin print-wrapped
  comment lines by indentation) and flat heading levels (take levels from the PDF outline;
  without one, from font size).
- MinerU has the best code and heading levels out of the box but alters code characters
  (it reads images; its log shows a VLM in the loop), is 4.5x slower on the whole book, needs about twice the memory, hung once on first run, and
  its CLI/telemetry/server design changed under us; it stays the second choice.
- Marker is fast and reads the most text on the scan, but with no code block and no image on
  book A (and no image on the paper), and a crash on the whole of book A, it cannot be the
  main extractor; its accurate VLM mode is untested.
- Calibre is out: line-per-paragraph output, header residue, no code, no tables, no vector
  figures, nothing at all from a scan.

What would change this: the visual check (figure crops, table cells, chapter starts), a
Marker `--mode accurate` run, and the model repair trial below.

## 7. Visual check in Chrome

TODO (orchestrator).

## 8. Model repair trial (copilot-sdk, with vs without page image)

TODO (orchestrator).
