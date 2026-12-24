# PDF input: extractor bake-off (spike)

Status: COMPLETE, awaiting the user's choice (section 9). Date: 2026-12-20/21. Branch `spike/pdf-bakeoff`. No change to `src/`.

Goal: a PDF → EPUB front stage, so that a PDF book can go through the existing pipeline
(extract → blocks → segments → translate → review → export). Before writing it we pick an
existing PDF extractor by measurement. This document records the method, the numbers and a
preliminary choice (section 6), the visual check (section 7), the model repair trial (section 8)
and the recommendation (section 9).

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
| Marker `--mode accurate` (section 10) | 0.973 | 0.998 | 0.966 | 1 | 0 | 0 | 8 | 0.811 | 0.974 | 17 / 1 | 2 | 2 | 6 / [1, 2, 3] | 11.93 | 3291 | 1461† |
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
  (full Surya VLM) mode was run later (section 10).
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
| Marker `--mode accurate` (section 10) | 0.969 | 0.996 | 0.941 | 1 | 1 | 1 | 3 | 7 / [1, 2, 3] | 8.32 | 3267 | 572† |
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
| Marker `--mode accurate` (section 10) | 0.942 | 0.985 | 0.901 | 2 | 0 | 15 | 7 | 22 | 14.58 | 3361 | 699† |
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
| Marker | marker-pdf 2.2.1 (surya-ocr 0.24.1, indra-ocr 1.3.1, onnxruntime 1.32.0) | code Apache-2.0 (no longer GPL-3 in this version); models OpenRAIL-M (README badge) | `uv pip install marker-pdf` (430 MB venv; no torch) | default on MPS = "fast" (Indra ONNX). `--mode accurate` needs `llama-server` (llama.cpp: `brew install llama.cpp` or `LLAMA_CPP_BINARY`); installed later with `brew install llama.cpp` (1.2.0, 31 MB with ggml); the mode downloads `datalab-to/surya-ocr-2.5-gguf` (`surya-2.5.gguf` + mmproj, 1.39 GB) on first use (section 10). |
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

The outputs were served from the scratchpad on `127.0.0.1` and opened in Chrome; structure was also read
from the DOM (counts only). Findings, without book text:

- **Docling, book A**
  - Code: the 7 code blocks are each one `<pre>` line (DOM: 7 blocks, 1 line each), so indentation and
    line breaks are gone. Confirms the score; code must be rebuilt from the text layer or by the model.
  - Chapter starts: the chapter number and title box is exported as an **image**, not as a heading; the
    `<h2>` that follows is the first section heading. A drop-cap first letter is split from its word
    ("A t"). Both need normalisation (title from the PDF outline; drop-cap join).
  - Table (sub 11): 22 × 3, header row and every cell correct against the page.
  - The table-of-contents page becomes a 20 × 2 table. Harmless: the EPUB writer builds its own nav.
  - All headings are `<h2>`.
- **MinerU, book A**
  - Code: 5 multi-line `<pre>` blocks (15–47 lines). Each source line is kept, but print-wrapped comment
    lines stay split, and the continuation line loses its comment marker, so the code as printed would
    not run. Blank lines appear between code lines.
  - Headings: two levels (`<h1>` chapter, `<h2>` section), the best of the four.
- **Book B (scanned)**
  - Marker: the chart pages come out as text tables of axis labels and annotations (garbled) and no
    chart image is exported (0 images). Not usable for books with charts.
  - MinerU: the three charts are cropped cleanly as images at about 1080 × 800 px; no stray chart text in
    the body.
  - Docling: the three charts are cropped correctly but at about 615 × 450 px (the default image scale;
    adjustable); the contents page becomes a 31 × 2 table.
- **Paper (two-column)**: reading order looked right in Docling and MinerU; Marker exported no figures.

Conclusion of the visual check: Docling's text, paragraphs and tables are clean; its weak points (code
flattened, chapter title as an image, single heading level, low default image resolution) are all
fixable on our side or by settings. MinerU gives the best structure out of the box on scans and code lines,
at 4.5× the time. Marker is out for this kind of book.

## 8. Model repair trial (copilot-sdk, with vs without page image)

Date 2026-12-21. Question: after Docling, does one model call per page repair what Docling
gets wrong (code line breaks and print-wrapped lines, tables, OCR), and what does the page
image add over text alone?

### 8.1 Method (`scripts/verify/pdf_repair_trial.py`)

- **Pages**: book A sub 3 (prose, paragraph runs on to the next page), 7, 8, 10 (MATLAB,
  Python+R, Python+R code), 11 (table); book B sub 3 (prose, continues on the next page) and
  sub 6 (chart, caption, numbered list).
- **Input per page**: (a) Docling's items on that page as HTML, built from Docling's JSON
  (re-run with `--to json --image-export-mode placeholder`, same settings as section 5) by
  page provenance; Docling merges a paragraph across a page break into one item with one
  character span per page, so only this page's span is given; (b) the PyMuPDF text layer, one
  printed line per line as `x y size font | text`; (c) variant IMG only: the page from
  `pdftoppm -r 150 -gray` as PNG. One short prompt (in the script) asks for XHTML body content
  in a fixed tag set (p, h1–h4, pre/code, table/tr/th/td, ul/ol/li, figure/img/figcaption, em,
  strong, sup, sub, a), header and folio left out, words as printed, code exact with
  print-wrapped lines joined, chart text not written out.
- **Check and retry**: well-formed XML, allowed tags and attributes only, recall/precision
  against the page's text layer (text-based: ≥ 0.95 / ≥ 0.97; scanned: ≥ 0.85 / ≥ 0.95, the
  OCR layer holds chart labels that should stay in the figure), code tokens in order ≥ 0.97.
  A failed reply gets one retry with the problems listed (first prompt, reply, feedback), as
  `translate_segment` does.
- **Backend**: the image-capable `CopilotSDK` of PR #20 (not yet merged, imported from its
  worktree), effort `low`, 4 calls at a time; models `claude-sonnet-5.5` and `gpt-6.2-sol`
  (both 1x); then `gpt-6.2-sol` at `medium` on the three code pages.
- **Scores**: the bake-off's `score` per page, plus
  - *code, logical lines*: the printed monospace lines with their print-wrapped continuations
    joined (a line indented deeper than its statement's first line whose first token would
    not have fitted on the line before; a hyphen after a letter at the break dropped). On the
    3 code pages: 77 logical lines from 113 printed lines, **28 of them wrapped** (11, 12, 5
    per page), **18 of those wrapped inside a comment**. Checked by hand against the page
    images: all 28 are real wraps and the indented program-output lines on sub 8 are
    correctly not joined. The heuristic misses **4 more wraps** on sub 10 that the layout
    set flush left (no hanging indent: a `print(...)` line and three output lines); corrected
    by hand below. A logical line counts as found when one output line equals it, whitespace
    ignored;
  - *table*: the reference is PyMuPDF `find_tables` on the page: 22 rows × 3 columns (the
    page image agrees); cells matched in the same row and column after whitespace and minus
    sign normalisation;
  - *OCR (book B)*: output words not in the scanner's OCR layer / OCR-layer words not in the
    output; every difference was then sorted by hand against the page image.
- The same scores for Docling's own page HTML are the baseline. Calls: 28 + 1 retry at `low`,
  6 at `medium`: **35 calls**.

### 8.2 Results

Recall/precision: mean over the 5 book A pages and the 2 book B pages (book B against the
scanner's OCR, which is imperfect: agreement, not truth). Code columns: sums over the 3 code
pages. Seconds and tokens: all calls of the row (7 pages; retries included), as reported by
the SDK.

| Run | A recall / precision | B recall / precision | code `<pre>` multi-line | wrapped lines joined (of 28; +4 flush-left) | comment wraps joined | logical lines found | tokens in order | table rows×cols, cells | B: OCR corrections / new errors | calls | retries | s (sum) | tokens in / out (sum) |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| Docling alone | 0.997 / 0.996 | 0.983 / 0.922 | 0 of 6 | 0 (+0) | 0 / 18 | 1 / 77 | 0.993 | 22×3, 66/66 | 1 / 3 (2 truncated endings, 1 glued pair); 47 chart words as 44 paragraphs | — | — | — | — |
| sonnet-5.5 TEXT low | 1.000 / 1.000 | 0.972 / 0.992 | 5 of 5 | 28 (+4) | 18 / 18 | 73 / 73* | 0.986 | 22×3, 66/66 | 5 / 0 | 8 | 1 | 44 | 27169 / 6343 |
| sonnet-5.5 IMG low | 1.000 / 1.000 | 0.965 / 0.997 | 5 of 5 | 28 (+4) | 18 / 18 | 73 / 73* | 0.986 | 22×3, 66/66 | 2 / 0 | 7 | 0 | 43 | 34711 / 5539 |
| gpt-6.2-sol TEXT low | 1.000 / 1.000 | 0.965 / 0.997 | 5 of 5 | 28 (+4) | 18 / 18 | 73 / 73* | 0.986 | 22×3, 66/66 | 2 / 0 | 7 | 0 | 62 | 15866 / 3814 |
| gpt-6.2-sol IMG low | 1.000 / 1.000 | 0.965 / 0.997 | 5 of 5 | 28 (+0) | 18 / 18 | 69 / 73* | 0.986 | 22×3, 66/66 | 2 / 0 | 7 | 0 | 67 | 26685 / 3839 |
| gpt-6.2-sol TEXT medium (code pages) | 1.000 / 1.000 | — | 5 of 5 | 28 (+4) | 18 / 18 | 73 / 73* | 0.986 | — | — | 3 | 0 | 26 | 6165 / 1453 |
| gpt-6.2-sol IMG medium (code pages) | 1.000 / 1.000 | — | 5 of 5 | 28 (+4) | 18 / 18 | 73 / 73* | 0.986 | — | — | 3 | 0 | 32 | 10862 / 1640 |

\* With the 4 flush-left wraps of sub 10 counted by hand: 73 logical lines. The script's own
count (77, those 4 wraps as 8 lines) gives 69/77 for every row joining them and 77/77 for
gpt-6.2-sol IMG low, the one run that left them split. Indentation of the found lines matched
the print in all but 2 lines on sub 8 (indented program output) in every run.

Notes on the columns:

- **Code**: every run turned Docling's 6 one-line code blocks into 5 multi-line `<pre>`
  blocks (Docling had split one block in two) and joined all 28 indented wraps, hyphenated
  ones included. *Tokens in order* falls from Docling's 0.993 to 0.986 for that reason only:
  an identifier split by the layout as `ab-` / `cd` is 3 source tokens and joined is 1 output token (on sub 8 all 5
  differing token runs are such joins); no code token was changed, dropped or reordered in
  any run.
- **Table**: Docling's table is already cell-exact on this page (22×3, 66/66); the models kept
  it so. Nothing to repair here.
- **Book B**: Docling's ocrmac text had 3 errors on sub 3 (two truncated endings, a word
  glued to the next across an em dash) and put 47 chart-label words into 44 paragraphs on sub
  6. Every run fixed all 3 (the scanner's OCR layer had them right) and dropped the chart
  text. Against the scanner's OCR, every run made the same 2 corrections on sub 3 (a
  run-together pair split; the footnote marker restored as `<sup>`; the scorer, which strips
  tags, counts the marker as a changed word) and sonnet TEXT 3 more in the chart's title above
  the plot (which it kept as text; the other runs left it in the figure), with no new error in
  any run. The models also restored the italics. Remaining "missing" words are chart
  labels and the item numbers of the list (now an `<ol>`). The scanner's OCR of this book is
  already good, so these pages test choosing between two OCR readings, not reading the image
  for a word both got wrong.
- **Retry**: 1 in 29 calls at `low`: sonnet TEXT left R's `<-` unescaped in a code block
  (not well-formed); the retry fixed it. All 35 final replies passed the check.

### 8.3 What the image adds

On these 7 pages, nothing measurable: the scores of TEXT and IMG are identical for each model,
except that gpt-6.2-sol IMG at `low` left the 4 flush-left wraps split (following what the page
shows; at `medium` it joined them) and sonnet TEXT kept and corrected a chart title. The image
costs **+1.55 to 1.7 k input tokens per page** (sonnet: 3.3 k → 5.0 k, +52%; gpt: 2.3 k →
3.8 k, +68%), +5–10% time, and no extra output. The text layer plus Docling's structure already
carry what the repair needs. Where the image could matter (a scan without an OCR layer, or a
much worse one, figure/text decisions) was not in this sample.

### 8.4 Cost for a 300-page book (one call per page, TEXT, `low`)

| | per page (mean) | 300 pages | wall time, 4 at a time |
|---|---|---|---|
| claude-sonnet-5.5 | 5.5 s, 3.4 k in / 0.8 k out | ~300 premium requests (1x), ~1.0 M in / 0.24 M out | ~7 min |
| gpt-6.2-sol | 8.8 s, 2.3 k in / 0.55 k out | ~300 premium requests (1x), ~0.7 M in / 0.16 M out | ~11 min |

Plus about 3% retries (1 in 29). IMG adds ~0.5 M input tokens per book and no requests.
Copilot bills premium requests, not tokens, so the count of calls is the cost: calling only the
pages that need repair (code, scanned pages, pages where a check fails) instead of every page
cuts it in proportion.

### 8.5 Conclusion

**Yes, a text-only model pass after Docling repairs what Docling gets wrong, and the image adds
nothing on this sample.** At effort `low`, both models rebuilt every code block with its lines
(0 → 5 multi-line blocks), rejoined all 28 indented print wraps (18 inside comments) and, in
3 of 4 runs, the 4 flush-left ones, without changing a code token; fixed all of Docling's OCR
errors on the scan and removed its chart-text paragraphs, with no new error; kept the
already-correct table and prose. One call per page, about 6–9 s, 1 premium request; 1 retry
in 29. Recommendation for the front stage: Docling, then one copilot-sdk TEXT call per page that
needs it (code pages, scanned pages, pages failing a check), with this check-and-retry; this
replaces the hand-written code rebuild from PyMuPDF spans of section 6. Keep the outline for
heading levels. Pick sonnet-5.5 for speed or gpt-6.2-sol for fewer tokens; both were equal on
quality. Revisit the image for scans without a usable OCR layer.

Limits: 7 pages, one run per configuration (no repeat to measure variance), one scan with good
OCR, and one table that Docling already got right.

**Copilot leftovers**: `~/.copilot/session-state/` 440 folders before and after the first run,
441 before and after the second (the +1 between runs came from another Copilot program); rows
in `~/.copilot/session-store.db` `sessions`/`turns` 46/38 before and after both runs. No session
was left behind and nothing entered the store.

Command (replies kept in a scratch folder with `--out`, never committed):

```text
PYTHONPATH=<image-input worktree>:<PyMuPDF site-packages> venv/bin/python scripts/verify/pdf_repair_trial.py \
    --doc A=SUB_A.pdf,testset.json,docling.json --doc B=SUB_B.pdf,testset.json,docling.json \
    --page A:3 --page A:7 --page A:8 --page A:10 --page A:11 --page B:3 --page B:6 --out DIR --json FILE
# then: --page A:7 --page A:8 --page A:10 --models gpt-6.2-sol --effort medium
```

## 9. Recommendation (after the visual check and the repair trial)

**Docling as the extractor for both text-based and scanned PDFs, followed by one checked
`copilot-sdk` text call per page that needs it (code pages, scanned pages, pages that fail the
check), with one retry. Heading levels and chapter titles from the PDF outline.**

- Docling gives clean prose, tables and figures (sections 3, 7); its weak points are fixed by
  the model pass (code: every block multi-line, all 28 wraps joined, no code token changed;
  scan: all of Docling's own OCR errors corrected, chart text dropped, no new errors) or by
  settings and normalisation (image scale, chapter title box exported as an image, drop caps,
  heading levels).
- The model pass replaces the hand-written code rebuild from PyMuPDF spans proposed in section 6:
  less of our own code, and it also covers OCR repair.
- The page image added nothing measurable on these pages (section 8) and costs 50–70 % more
  input tokens. Image input stays available (PR #20) for scans without a usable OCR layer;
  by default the repair call sends text only.
- Second choice: MinerU (best structure out of the box on scans and code lines, but 4.5× slower,
  twice the memory, it changes code characters, and its CLI changed under us). Marker and Calibre
  are out.
- Open limits: 18 test pages in all, one run per configuration, one scan whose OCR layer was
  already good; Marker `--mode accurate` measured on the test pages only, not on a whole book (section 10).

## 10. Marker `--mode accurate` (added after section 9)

Run on request after the recommendation, same test pages and scoring as section 3
(rows marked "section 10" in tables 3.1–3.3). Setup: `brew install llama.cpp` (1.2.0;
`llama-server` on PATH, which Surya finds by itself); on first use Surya downloads its GGUF
model (1.18 GB) and vision projector (0.21 GB) into `~/.cache/huggingface`. Marker starts
`llama-server` itself and stopped it after each command (none left running).
In this mode every page is OCR'd by the local VLM; the PDF text layer is not read.

† footprint is Marker's own process; `llama-server` runs as a separate process (its memory
shows in the RSS column, which `time -l` takes over the child processes as well).

Findings (numbers; no text quoted):

- **Far better than Marker's default mode**, which found no code and no image: book A has
  8 code blocks with 0.811 of the source lines kept (MinerU 0.732, Docling 0.008), both
  figures exported, and the only **three heading levels** with the fewest order disagreements
  with the outline (3; Docling and MinerU 8). On the scan the two charts are exported as images
  and no chart is turned into a table (the one table on both scan runs, Marker accurate and
  Docling, is the contents page). The paper: 7 of 7 figures (like Docling), 15 tables.
- **Code is not exact.** Of the token differences against the text layer most are fixes of
  print hyphenation inside identifiers (joined correctly), but it also renamed one variable
  occurrence (one letter dropped, so the code would no longer run), changed the case of one
  token in a comment and added one bracket: 0.974 tokens in order, the lowest of the tools that
  keep code lines (MinerU 0.986, Docling 0.993). 17 of 22 print-wrapped comments stay split.
- **Text** is about level with Docling: recall 0.973 / 0.969 / 0.942 and precision
  0.998 / 0.996 / 0.985 on book A / scan / paper.
- **Slow:** 8–15 s per page (11.9 on book A, 14.6 on the paper) including model load, against
  Docling's 1.3–2 s; a 300-page book would take roughly an hour (not measured; whole-book runs
  of Marker's default mode crashed, section 3.4). Peak RSS about 3.3 GB with `llama-server`.
- **Disk:** 430 MB venv + 1.39 GB model + 31 MB llama.cpp/ggml.

Effect on the recommendation (section 9): none. Accurate mode's gains (code lines, heading
levels) are exactly what the checked text-only repair pass already gives Docling's output
(all code multi-line, every wrap joined, no code token changed; heading levels from the
outline), while accurate mode changes code tokens, leaves wraps split and is 6–10x slower. It
would be the candidate for a scan with no usable OCR layer, where Docling's ocrmac and Surya
could be compared; this test set has no such scan.


## 11. Rebuild + cross-vendor check (one rebuild, one check, one fix)

Direction after the user's review: the page image is the authority, everything else is a
labelled hint, and correctness is checked by a second model instead of a rule table
(`scripts/verify/pdf_rebuild_verify.py`, its docstring has the prompts and the planting).

Setup: book A's 11 test pages twice: **A** as printed (hint: the exact text layer + Docling),
**S** an image-only render of the same pages (200 dpi gray, `make_scan`, no text layer; hint:
Docling's ocrmac OCR, labelled "may be wrong"). Both are scored against A's text layer, so S
has an exact answer key. Rebuild `claude-opus-5.5` high, check `gpt-6.2-sol` high, page image
200 dpi to both. Then four kinds of error were planted (seeded) into every final page (letters
swapped in a prose word, a digit changed, a sentence dropped, the case of a code identifier
changed) and a fresh check call run on it. One run, 76 calls, no errors.

| | A: Docling | A: rebuild | S: Docling OCR | S: rebuild | S: after fix |
|---|---|---|---|---|---|
| extra / missing words (11 pages) | 14 / 8 | 4 / 58 | 37 / 61 | 4 / 58 | 4 / 58 |
| code tokens in order (pages 6, 7, 8, 10) | 1.0 / 0.991 / 0.994 / 0.994 | 1.0 / 0.991 / 0.972 / 0.994 | 0.957 / 0.921 / 0.864 / 0.968 | same as A | same |
| logical code lines found | — | 83 / 91 | — | 83 / 91 | 83 / 91 |
| table cells (p. 11) | 66 / 66 | 66 / 66 | 65 / 66 | 66 / 66 | 66 / 66 |

- **The rebuild has no real text error on either version.** The 58 "missing" words are chart
  text the rules keep inside the figure (17 on p. 5, 36 on p. 6) and two reference
  artefacts: a ligature the text layer splits in two, and two words run together in the text
  layer that the model printed correctly; the 4 "extra" are those same words. All code token
  differences are print-hyphenated identifiers joined back (the reason 0.972 < 0.994); no code
  character changed. From the image-only render the model produced the **same XHTML as from
  the text layer** on pages 2, 5 and 6 and the same words everywhere: Docling's 37 + 61 OCR
  errors are gone.
- **The check caught every planted error: 46 of 46** (23 per version: 18 swapped letters,
  12 digits, 8 code identifier case changes, 8 dropped sentences), with 1 other issue in those
  22 calls (a heading level it had asked to change the other way the first time).
- **What the check reported on the real rebuilds** (no planted errors): no text error (there
  was none); structure and format opinions only: a heading level (h2 vs h3, 3 pages), a
  chapter label outside the chapter's h1 (2), bold or italic as printed (a figure label, a
  chapter label, 17 italic string literals in one code page), one URL split by a space. The
  fix call applied them. These are judgement calls on structure, not errors of content; the
  heading-level ones disagree between calls.
- **Tokens** (22 pages, including the planted check): rebuild+fix 166k in / 27k out
  (32 calls), check 195k in / 12k out (44 calls); all 76 calls answered. `~/.copilot` session folders and store rows were the same before and after (440; 46 / 38). Without the planted check about 7.5k in /
  1.2k out (rebuild) and 6–7k in / 0.4k out (check) per page; a 300-page book roughly 4.3M
  tokens in and 0.5M out.

Limits: a clean 200 dpi render is far easier than a real scan (noise, skew, 500 ppi photos of
paper); the planted errors are single, obvious edits (a subtle one such as a changed
punctuation mark or a letter case in prose was not planted); one run; one book. The real scan
(book B) has no answer key; its check needs a manual reading of the reported issues.

## 12. Real scan (book B) with a book structure first, subtle planted errors

**Book structure, decided once** (`scripts/verify/pdf_book_structure.py`): book B has no
outline, so its 4 contents pages (images, plus their OCR layer marked "may be wrong") went to
`claude-opus-5.5` high for a JSON list of entries (level, label, title, printed page), checked
by `gpt-6.2-sol` high against the images, fixed once. Result: 117 entries (2 parts, 25
chapters and front/back matter items, 90 sections). The check reported 9 issues, all real:
7 titles with straight quotes where the contents prints curly ones, 2 sections at chapter
level; the fix applied them. The printed-to-PDF page offset (+16) was found by searching the
OCR text of the pages for entry titles (40 votes; the other candidates come from running
headers) and agrees with both chapter starts in the test pages. 3 calls, 47k tokens in, 10k
out. Checked by hand against the contents page images: levels and page numbers right.

**Pages**: book B's 7 test pages (contents page, two chapter starts, a two-page paragraph,
two chart pages), same rebuild/check/fix as section 11, plus the structure and "this page =
PDF page N, printed page P" in both prompts. Hints: the scanner's OCR layer and Docling's OCR,
both marked "may be wrong". Then **subtle** errors planted into every final page: a comma
dropped, a mid-sentence word capitalised, `m` written as `rn` (look-alike), a short meaning
word dropped (`not`, `no`, `never`, `only`, `all`, `more`), a digit changed.

| | Docling OCR | rebuild | after fix |
|---|---|---|---|
| words not in / missing from the scanner's OCR (7 pages) | 84 / 40 | 9 / 74 | 9 / 74 |

- **No rebuild text error found.** Every difference from the scanner's OCR was read against
  the page image by hand: the 9 "extra" words are corrections of the OCR (a capital I read as
  `1`, a smudged word, two run-together pairs split, a possessive) and footnote markers now in
  `<sup>`; the "missing" words are the charts' inner text (48 and 19 on the chart pages, kept
  in the figure by the rules) plus the OCR's own run-together forms.
- **Headings follow the structure on every page**: both chapter starts h2 with the chapter
  number inside the heading, all sections h3 (in capitals as printed; the structure has them in
  title case: which form the EPUB shows is a design decision).
- **The check on the real rebuilds** reported 18 issues: straight quotes where the page has
  curly ones on one page (9, real; fixed), chapter numbers printed bold (8, real, cosmetic),
  nothing else.
- **Planted subtle errors: 26 of 27 caught, 0 other issues.** Caught: 6/6 commas, 6/6
  capitals, 6/6 look-alikes, 5/5 digits, 3/4 dropped short words. **Missed: a dropped `not`**
  on one page, the most dangerous kind (it reverses a sentence). The same check call found the
  other four errors planted on that page.
- Tokens (7 pages, including the planted check): rebuild+fix 122k in / 10k out (11 calls),
  check 120k in / 5k out (14 calls); `~/.copilot` unchanged (440; 46 / 38).

**Consequence for the design**: a single model check can miss a dropped word. Cheap and
general remedy: compute the word difference between the rebuild and the OCR / text-layer
readings (no rule table: only the list) and hand it to the check call as "these words are in
a reading but not in the rebuild (or the reverse): confirm each against the image". The
dropped `not` is in the OCR layer, so it would be on that list. Not yet measured.

## 13. Word-difference list for the check, small-caps headings (book B again)

Two changes after section 12 (user decisions): (1) the check call also gets a word list a
program computes, the words a machine reading (scanner OCR layer, Docling OCR) has but the
rebuild lacks and the rebuild's words no reading has, with "look up each on the image"
(`--diff-list`; DIFF_NOTE in the script); (2) a heading printed in capitals takes the book
structure's capitalisation and `class="smallcaps"` (the one class allowed). Same 7 pages,
structure and seeds as section 12. List length: 1–16 words on text pages (mostly the running
header and page number), about 75–80 on the two chart pages (chart text).

- **Planted subtle errors: 27 of 27 caught, 0 other issues** (section 12: 26 of 27). All four
  dropped short words were caught this time, including the dropped `not` on the page where it
  was missed before, and `not`, `only` and `more` dropped on other pages.
- The rebuild is unchanged in words (9 / 74 against the scanner OCR, all checked in section
  12). Section headings are now in title case with `class="smallcaps"` on all three section
  headings of the test pages; chapter headings h2 as before. Small inconsistency left: the
  chapter number is in `<strong>` on one chapter start and not on the other (the check reports
  the bold number; normalising the chapter label from the structure would settle it).
- The check on the real rebuilds: the same straight-vs-curly quotes on one page (9, fixed)
  and bold chapter numbers on the contents page (6) and a chapter start (1); nothing else.
- Tokens (7 pages, planted check included): rebuild+fix 112k in / 9k out (10 calls), check
  123k in / 6k out (14 calls); the list adds little (check input 120k → 123k).
  `~/.copilot` unchanged.

Limits: one run, 7 pages of one scan, planted errors of five kinds.
