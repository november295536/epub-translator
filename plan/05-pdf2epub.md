# PDF → EPUB stage (step 2): design

Status: agreed with the user 2026-12-21; implemented in three pull requests (section 9).
Evidence for every choice here: `plan/04-pdf-input.md` (sections 8–13).

## 1. Goal and principles

A PDF (text-based, scanned with an OCR layer, or image-only) becomes an EPUB 3 that the existing
pipeline takes unchanged (`init`, segmentation, translation, review, export). Reflowable,
semantic XHTML, not the PDF's look.

- **The page image is the authority** for what is printed. Text layer, OCR readings and Docling's
  blocks are hints, each labelled with how far it can be trusted (a publisher's text layer:
  exact characters; any OCR: may be wrong).
- **One rebuild, one check, one fix** per page, by models of two vendors. The only
  deterministic gate is the shape of the XHTML (well-formed, allowed tags and attributes).
- **The heading structure is decided once per book**, before any page, and given to every page
  call: heading levels do not drift between pages.
- **Every intermediate result is a file**: a run can stop and resume, a person can edit one
  result (a page, the structure) and only the later steps run again.
- Good enough beats perfect: English books that translate well are the target; rare layouts
  may need a manual fix in review.

## 2. Pipeline

```
PDF ─1 probe─► probe.json
    ─2 extract─► docling.json, figures.json, images/, pages/NNNN.png
    ─3 structure─► structure.json
    ─4 pages─► pages/NNNN.json            (rebuild → shape gate → check → fix)
    ─5 generate─► EPUB  (assemble chapters + write EPUB 3)
    ─6 report─► report.html
```

Work directory (PR 1: `--work DIR`, default `pdf-work/<sanitised file name>/`; PR 2 moves it
to `projects/<name>/conversion/`):

```
source.pdf  settings.json  probe.json  docling.json  figures.json  structure.json
pages/0001.png  pages/0001.json  ...  images/fig-0045-1.png ...  events.jsonl  report.html
```

These files hold book text: local only, never committed (`pdf-work/` and `projects/` are
ignored).

## 3. Steps: input, output, format

### 3.1 probe → `probe.json`

Input: the PDF. No model call.

```json
{"version": 1, "pdf_sha256": "...", "pages": 308, "outline": false,
 "metadata": {"title": "...", "author": "..."},
 "page_types": ["text", "ocr_layer", "image", ...]}
```

`page_types[i]`: `text` (a text layer in visible fonts), `ocr_layer` (a text layer that is
invisible, render mode 3, or in GlyphLessFont, over a page-sized image), `image` (no text).

### 3.2 extract → `docling.json`, `figures.json`, `images/`, `pages/NNNN.png`

- Docling over the whole PDF (OCR engine `ocrmac` on macOS, else Docling's default; OCR only on
  pages that need it, Docling's default) → `docling.json` (Docling's own JSON, page
  provenance per item).
- Page images for the models: PyMuPDF render, gray PNG, `dpi` (default 200) →
  `pages/NNNN.png`. (PyMuPDF, not poppler: one dependency less.)
- Figures: Docling's picture items → `figures.json`
  `[{"id": "fig-0045-1", "page": 45, "bbox": [x0, y0, x1, y1], "file": "images/fig-0045-1.png", "source": "raster|render"}]`.
  A figure that is one embedded raster image covering the whole box (≥ 97 %), gray or RGB
  without a soft mask, placed upright and unflipped on an unrotated page with no text or vector
  drawing inside the box, is extracted as is (original bytes and resolution); anything else
  (vector drawing, composite, CMYK, transparency, labels or arrows on the picture, a rotated
  placement or page) is rendered from its bbox, clipped to the
  page, at `figure_dpi` (default 300); a box with nothing left on the page is skipped with a
  `warning` (shown in the report). Ornaments are figures too; the rebuild decides whether to
  use them.

### 3.3 structure → `structure.json`

Source in this order:

1. contents pages given (`toc_pages`): they win over the outline;
2. the PDF outline (no model call);
3. contents pages found: pages in the first 30 whose text layer or
   OCR (Docling) has a "Contents" heading and lines ending in page numbers; if none, the first
   30 page images at low resolution go to the rebuild model, asking which pages are the
   contents (no usable reply after its tries: the step stops with an error, nothing is
   stored). Their images (+ their text as a hint "may be wrong") → rebuild model → JSON;
   check model against the images → issues; one fix (prompts: `scripts/verify/pdf_book_structure.py`);
4. none: `source: "inferred"`: no entries; pages get no structure and the rebuild decides
   levels (h1 chapter, h2 section, h3 subsection); the report says so.

Printed-to-PDF page offset: the most common difference between an entry's printed page and the
PDF page whose text starts with the entry's title words (`find_offset` in the spike script).

```json
{"version": 1, "source": "outline|contents|inferred", "toc_pages": [7, 10], "offset": 16,
 "entries": [{"id": "e12", "level": 2, "label": "4", "title": "...", "printed_page": "29", "pdf_page": 45}],
 "check": {"issues": 9, "fixed": true}}
```

Levels: 1 part, 2 chapter (and front/back matter items), 3 section, 4 subsection.
`pdf_page` from the outline, else `printed_page + offset` (arabic numbers only; roman front
matter: `null`, placed by the page rebuild that finds the heading). Editable by hand (PR 3:
in the web page); editing it marks every page stale for its headings (section 3.4).

### 3.4 pages → `pages/NNNN.json`

Per page, independent (parallel, `workers`):

Input to the **rebuild** call:
- images: the page (authority) and the page before and after (marked "context only: do not
  transcribe");
- hints: text layer listing (`x y size font | text`) labelled by trust (`text`: exact
  characters; `ocr_layer`: scanner OCR, may be wrong), Docling's blocks of the page (HTML; on a
  scan its OCR, may be wrong);
- the book structure, "this page = PDF page N, printed page P", the entries expected on it;
- the page's figures: id and position (`fig-0045-1 at top half`).

Rebuild reply: an XHTML fragment. **Allowed** (anything else is refused by the gate and the
call is retried once with the problems):

| tags | attributes |
|---|---|
| `p h1 h2 h3 h4 pre code blockquote ul ol li table tr th td figure img figcaption em strong sup sub a aside` | `alt`, `src` (a figure id) on `img`; `href` on `a`; `start` (a positive integer), `type` (`1 a A i I`) on `ol`; `colspan`, `rowspan` on `th`/`td`; `class` only: `smallcaps` on `h1`–`h4`, `footnote` on `aside`, `noteref` on `sup`, `cont` / `open` on `p` |

Rules given to the model (the spike prompt, plus):
- headings: level and text from the structure; a heading printed in capitals takes the
  structure's capitalisation and `class="smallcaps"`;
- `class="cont"` on a first paragraph that continues the previous page, `class="open"` on a
  last paragraph that continues on the next page (judged with the neighbour images);
- footnotes: the marker as `<sup class="noteref">N</sup>` in the text (any other superscript a
  plain `<sup>`), the note as
  `<aside class="footnote"><sup>N</sup> text</aside>` where it is printed;
- figures: `<figure><img src="fig-…" alt="short description"/><figcaption>…</figcaption></figure>`;
  no text from inside a chart;
- code exactly as plain text (no tags inside), print-wrapped lines joined; tables one `<tr>`
  per row; a numbered list continuing from the previous page keeps its numbering (`start`).

The **check** call (model of another vendor): the page image, the same hints, the rebuilt XHTML
and the **word-difference list** (words a reading has that the rebuild lacks, and the reverse;
computed by `word_diff`) → `{"issues": [{"kind", "found", "expected", "where"}]}`.

The **fix** call (rebuild conversation continued) when there are issues: fix what the image
confirms, keep the rest. The result passes the shape gate again and must not be empty when the
rebuild was not (if it fails, the rebuilt XHTML is kept and the page is `disputed`). A check
reply whose `issues` is not a list of objects is unusable (asked again, then `disputed`).

```json
{"version": 1, "page": 45, "status": "ok|disputed|failed|edited|approved",
 "xhtml": "...", "rebuilt": "...", "issues": [...], "fixed": true,
 "diff": {"missing": 3, "extra": 0}, "inputs": "<digest of the inputs and settings>",
 "calls": [{"kind": "rebuild|check|fix", "model": "...", "seconds": 31.2, "tokens_in": 9000, "tokens_out": 1100}]}
```

Status: `ok` (check found nothing, or the fix was applied); `disputed` (the fix failed the gate,
or the fix call itself failed); `failed` (no usable rebuild after the call budget); `edited` and
`approved` are set by a person (PR 2/3). A page is redone when its file is missing, its status is
`failed`, it is named in `--redo`, or its `inputs` digest no longer matches (structure or
settings changed), except `edited`/`approved` pages, which are never overwritten without
`--redo` naming them. A redone page that fails while its file had XHTML keeps that XHTML
(and its `rebuilt` and `inputs`, so a stale page is tried again by the next run): `edited` /
`approved` keep their status, any other page becomes `disputed`; an issue `redo_failed` is
added and the failed calls are appended.

Blank pages (no text, no figure, and a page image without ink: fewer than 1/10 000 of its
pixels away from its background) are skipped without a call (`status: "ok"`, empty xhtml); a
page the readings missed but whose image shows something goes to the rebuild.

### 3.5 generate → EPUB

Assemble (no model call):
- pages in order; a `p.open` followed by the next page's `p.cont` become one paragraph (a
  hyphen at the join is dropped when the next word starts lower case), also across a page
  whose only paragraph is such a join and open again, or that holds no paragraph (a figure,
  a table, a note); a heading or a failed/missing page ends it;
- chapters: a new XHTML file at each structure entry of level ≤ 2 (a part gets its own short
  file); pages before the first entry form a front-matter file; with `source: "inferred"`, at
  each `h1`;
- footnotes: a note's label is its first `<sup>` (at any depth); markers are only
  `sup.noteref` (a plain `<sup>`, e.g. an exponent, is never altered); notes a marker links to are
  collected per chapter, moved to its end as `<aside epub:type="footnote" id="fn-N">`,
  markers become `<a epub:type="noteref" href="#fn-N">`, numbered per chapter; a note no
  marker links to is no footnote (reading systems hide those): without a label, as the first
  note of its page, it is appended to the note before it when that one ended on the previous
  page (a note continued from the previous page; also over three pages), else it stays in
  place as a visible `aside`;
- links: `href` kept only for an http(s) or mailto URL; any other `<a>` (`www.…`, `#…`) is
  unwrapped, its text kept;
- code: every `<pre>` becomes one text-only `<code>` (the exporter keeps a listing with markup
  in English);
- figures: `src="fig-…"` → the image file; an unknown id: the figure is kept without the image
  and the page is reported;
- `cont`/`open`/`noteref` classes are removed; `smallcaps` and `footnote` stay (CSS).

Write EPUB 3: `mimetype`, `META-INF/container.xml`, OPF (title, author, language `en`,
identifier `urn:uuid:` from the PDF digest), `nav.xhtml` and `toc.ncx` from the structure (both,
as the exporter updates both), chapter XHTML, images, one stylesheet (serif body, monospace
code, `.smallcaps { font-variant: small-caps }`, figures). The XHTML must suit
`src/epub/extractor.py` and `walk_blocks` (code in `<pre><code>`, so code without comments is
passthrough). Must pass EPUBCheck.

### 3.6 report → `report.html`

One row per page: thumbnail of the page, the rendered XHTML, status, the check's issues; filter
"only disputed / failed"; totals (calls, tokens, seconds per kind); the structure with its
source. A static file (PR 1); the web pages of PR 3 replace it for review.

## 4. Configuration

Stored in `settings.json` at the first run, reused on resume; a flag changes it (and pages whose
inputs digest changes are redone).

| setting | default | flag |
|---|---|---|
| rebuild provider / model / effort | `copilot` / `claude-opus-5.6` (`claude-opus-5.5` before 2.5.0) / `high` | `--rebuild-provider`, `--rebuild-model`, `--rebuild-effort` |
| check provider / model / effort | `copilot` / `gpt-6.2-sol` / `high` | `--check-provider`, `--check-model`, `--check-effort` |
| workers | 6 | `-w` |
| call timeout | 900 s | `--timeout` |
| page image dpi / figure dpi | 200 / 300 | `--dpi`, `--figure-dpi` |
| contents pages | auto | `--toc-pages A-B` |
| page range | all | `--pages A-B` (a test run) |
| title / author | from the PDF metadata, else the first page's rebuild | `--title`, `--author` |
| word-difference list | on | `--no-diff-list` |

Providers: each role its own, one that takes images (2.5.0; only `copilot` so far); both models must have `ModelInfo.images`. A
provider is part of a page's digest only when it is not `copilot`. Models are validated like
`select_model` (a model of the provider, an effort it takes).

## 5. Calls, errors, records

- Calls go through the `complete` of the role's provider with `LLMRequest.images`; nothing new in the backend.
- Errors: a rate limit pauses dispatch and waits (`RATE_LIMIT_WAIT_SECONDS`, as `runcontrol`); an
  expired login or unavailable backend stops the run (pages done are kept, exit 1); a transient
  error or timeout is retried with backoff within the page's budget (rebuild ≤ 2 tries + 1 gate
  retry, check ≤ 2, fix ≤ 2); a page out of budget is `failed`, the run goes on. Ctrl-C: pages
  already written stay; calls in flight are cancelled (the SDK backend deletes their sessions).
- Record: `events.jsonl` in the work directory, the format of `src/core/events.py` (version 1),
  `source: "pdf"`, events `run_start` / `call` / `run_end`; call `kind` one of `structure`,
  `structure_check`, `structure_fix`, `rebuild`, `check`, `fix`; `segment` = `p0045`; images and
  image bytes as already recorded. No book text.
- Page files are written atomically after each page; the run is resumable by design.

## 6. Command line (PR 1)

```text
translate.py pdf2epub PDF [-o OUT.epub] [--work DIR] [--from probe|extract|structure|pages|generate]
                      [--redo 12,45-47] [--pages A-B] [settings flags of section 4] [--init]
```

Default: every step, then `OUT.epub` (default: beside the work directory, `<name>.epub`) and
`report.html`; `--init` then runs `init` on the EPUB. Steps whose output exists and is current
are skipped. `--from` reruns from that step (pages: only the pages that need it, section 3.4;
`generate`: no page is converted but those named in `--redo`, the EPUB is assembled from the
page files as they are).
Progress on stderr (pages done / disputed / failed, tokens).

## 7. Project integration (PR 2, built in 2.3.0)

A PDF book is a translation project with a conversion stage before translation
(`src/pdf/project.py`):

```
projects/<name>/source.pdf          the project's copy of the PDF (the only copy)
projects/<name>/conversion/         the work directory of section 2 (same layout), plus state.json
projects/<name>/conversion/book.epub   the last generated EPUB
projects/<name>/source.epub         written by generate
projects/<name>/project.json        written by generate, as `init` does
```

- Stage, stored in `conversion/state.json`: `converting` (pages to convert) → `review` (a
  conversion run completed) → `generated` (generate). A convert (also a redo) checks its setting
  overrides first (a refused one changes nothing), sets `converting` before the run and `review`
  only when it completes, so a run that stopped (new settings stored, pages missing) cannot be
  generated. A page edit after generate goes back to `review` (the EPUB is older than the
  pages); a changed structure goes back to `converting` (every page's inputs digest holds the
  structure, so every page but edited/approved ones is stale). Generate is refused in
  `converting`. Translation (CLI `start`, web start and retranslate, checked under the lock;
  `translation_refused`) is refused while the stage is not `generated`: the project.json is
  the old book.
- **Generate** assembles the page files as they are (`pipeline.run(from_step='generate')`, with
  a backend that refuses calls) into `conversion/book.epub`, then creates the project with the
  function shared by CLI `init` and the web `POST /api/projects` (`src/core/create.py`,
  `create_project`): an ordinary schema 2 project. Run again before translation it replaces
  `source.epub` and `project.json`; `glossary.json` and the translation settings (backend,
  model, effort, timeout, brief) are kept and `log/events.jsonl` set aside (as the web replace
  does), so statistics do not mix two EPUBs. `init` and the web create refuse a PDF project's
  directory.
- **Locked once translation starts** (user decision): when any segment other than passthrough
  code (created `translated`) is not `pending` or has a saved translation (a review save keeps
  it pending), every conversion change (convert/redo,
  generate, page edit, page approve, structure edit) raises `ConversionLockedError` (CLI:
  message, exit 1; the web maps it to 409 in PR 3).
- Operations (each holds `project.lock`, like translation runs and edits): `create`,
  `convert` (resume; `redo` pages, also edited/approved ones, with an optional `note` that goes
  into the rebuild prompt of those pages only and is stored in the page record, not in its
  digest), `status` (stage, page counts by status, disputed/failed pages, calls and tokens, the
  last assembly's problems, `translation_started`), `edit_page` (through `xhtml.shape_problems`;
  status `edited`), `approve_page` (`approved`; a failed page without XHTML cannot be
  approved), `save_structure` (entries checked: level 1–4, a title, a PDF page in the book or
  none; renumbered `e1…`; no entries → `inferred`), `generate`. In one process (the web
  server, whose threads share `project.lock`) a change also holds a per-project in-process lock
  for its whole length (a second change: `ProjectLockedError` at once, no waiting request
  thread) and `project_mutex` for its checks and its writes of `state.json`/`project.json`;
  every changing operation takes `busy` (a callable; PR 3 passes the TaskManager's
  `task_active` for the project), checked under the mutex: true → `ProjectLockedError`.
- CLI: `translate.py pdf2epub PDF --project [--review]` (creates `projects/<name>/`, or resumes
  the project made from the same PDF; default: converts, generates, ready to translate;
  `--review` stops at `review`), `translate.py pdf status -p DIR`, `translate.py pdf convert -p DIR
  [--review]` (resume without the original PDF path, e.g. after a structure edit),
  `translate.py pdf generate -p DIR`, `translate.py pdf redo -p DIR PAGES [--note TEXT]` (stops at
  `review`). The note is logged as its length only. `start` and the other project commands on a
  PDF project without `project.json` name its stage and the next step.
- A fix (or rebuild) the shape gate refused keeps its problems in the page record (the call
  entry's `problems`; issue `fix_rejected`, or `fix_failed` when no fix reply came; a failed
  page's `gate_problems`), so review shows why a page is disputed; `events.jsonl` keeps the code.

## 8. Web (PR 3, 2.4.0)

One product and one flow: PDF → EPUB → Traditional Chinese in one project; an EPUB project has
the last steps only.

- **Pages**: the whole web interface is redesigned; a project's steps are a rail in its header
  (PDF: convert, check pages, generate EPUB; then for every project glossary, translate, review,
  export). The overview page is removed: a project opens at its current step. Review saves edits
  by itself (status unchanged) and has one button, approve; a save the structural check refuses
  shows the reason and keeps the text in the editor.
- **New**: a PDF upload creates the project and starts the conversion, with `after`: stop for the
  review, or generate and translate at once. The latter stops at the review when a page is
  `failed` (its text would be missing, and the translation locks the pages).
- **Conversion** (`/project/<name>/conversion`, one page while it converts and for the review):
  the pages as a grid by status with filters, progress, pause / continue, the pages that wait
  with their reasons in plain words, the structure's summary, generate (optionally starting the
  translation, with its model) and the EPUB's download. A failed page is named: its text would
  be missing, and it cannot be redone after the translation started (asked again before that).
- **Page** (`…/conversion/page/<n>`): the scan (click to enlarge) beside the preview (model
  output, sanitised) or the XHTML editor (through the shape gate; a refused text stays), the
  check's issues as found / expected, marked in the result where the text is found exactly once
  (the scan has no positions, so nothing is marked there), redo with a note, approve, the
  previous / next page that waits.
- **Structure** (`…/conversion/structure`): an editable list (level, label, title, printed page,
  PDF page); saving a change means every page is converted again. All read-only once
  translation started.
- **Task** (`src/web/conversion_tasks.py`): one per project in the server process, a thread around
  `project.convert`; a pause cancels the run (`cancel` event of `pipeline.run`) and a start
  resumes it from the page files, also after a server restart; an expired login or unavailable
  backend pauses with its message; progress over SSE. PyMuPDF and Docling run one at a time.
- **Translation settings**: a first generate gives the project `copilot` with its default
  model, as every new project (CLI too); create, start and generate take
  another `translation` {backend, model, effort}; later generates keep the project's own.
- API: `src/web/blueprints/conversion.py`, listed in CLAUDE.md.

## 9. Pull requests and acceptance

| PR | version | content | acceptance |
|---|---|---|---|
| 1 | 2.2.0 | `src/pdf/` (probe, extract, structure, pages, assemble, epub writer, report), `requirements-pdf.txt`, `translate.py pdf2epub`, tests | both test books converted whole (real calls); EPUBCheck passes; `init` + `validate` on each EPUB; a few chapters translated and exported; output viewed in Chrome (code page, table, chapter start, chart page, footnote); events hold no book text; no session left in `~/.copilot` |
| 2 | 2.3.0 | project stage, shared creation function, lock after translation starts, `pdf` CLI group | a PDF project through review → generate → translate → export; lock refuses edits after the first translated segment |
| 3 | 2.4.0 | web pages of section 8 | the whole flow driven in Chrome: upload, progress, review a disputed page, edit, redo, approve, generate, start translation |

Each PR: an implementer in `.worktree/`, review by three models (gpt-6.2-astra xhigh,
claude-opus-5.5 xhigh, gemini-4-neon high) asked for **important bugs in normal use only, no
edge-case lists**; at most three review→fix rounds (a fourth means something is wrong: stop and
discuss); tests pass without warnings; version and CHANGELOG raised.

Tests use small PDFs generated in the test (PyMuPDF can write text, images and an outline), a
stub in place of Docling (Docling and torch are not needed to run the suite) and `FakeBackend`
with scripted replies; one optional test runs real Docling when it is installed.

## 10. Not in scope (first version)

Fixed-layout EPUB; embedding the PDF's fonts; MathML (formulas stay as text or images);
non-English source books (the prompts assume English); `claude-cli` / `copilot-cli` as backends
for conversion (no image input).
