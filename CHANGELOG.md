# Changelog

Newest first. Each pull request that changes `src/`, `translate.py` or
`requirements*.txt` raises `src.__version__` and adds its entry here (see
"Releases" in CLAUDE.md).

## 2.7.2

- Fix: exports no longer carry over two kinds of markup of the source that can
  make Kindle deliver the whole book without adjustable font size or layout: an
  SVG picture set to be stretched (`preserveAspectRatio="none"`, in calibre's
  cover pages) is scaled in proportion, and an `<ops:switch>` is replaced by
  its default content. In `chinese-only` a table's caption moves in front of
  its table: in a book marked `zh-TW` a caption had the same effect. Export a project again to get a corrected file.

## 2.7.1

- Fix: a book whose package names no language (`dc:language` empty or missing)
  is exported with one: `en` in the bilingual formats, `zh-TW` in
  `chinese-only` (which filled an empty element but did not add a missing
  one). Without it Kindle Previewer refuses the book (E23005); Send to Kindle
  delivered such a book with a fixed layout (E016). Export the project again
  to get a corrected file; nothing has to be translated again.

## 2.7.0

- The event record of a call has `cache_read` and `cache_write`: the parts of
  its input tokens read from and written to the provider's prompt cache (both
  providers report them; left out when one does not). `tokens_in` stays the
  whole input. `translate.py stats` and the statistics page show the input
  divided into read, written and uncached; records from before have no such
  numbers and read as 沒有紀錄, not 0. PDF conversion calls are recorded too.

## 2.6.0

- The `claude` provider runs on the Claude Agent SDK (`claude-agent-sdk`, pinned;
  `pip install -r requirements.txt` adds about 380 MB, mostly the Claude Code
  program it brings) instead of `claude -p`. Projects keep their provider and
  models. Log in once with `claude auth login`, or set `ANTHROPIC_API_KEY`.
- Claude takes images: it can rebuild and check PDF pages (`opus` for both roles
  unless another model is chosen), in the web and with `--rebuild-provider` /
  `--check-provider`.
- Claude calls report their tokens, and a usage limit its reset time, which the
  automatic pause waits for (at most an hour at a time). The program's own retries
  are cut to 2, so a limit pauses the run instead of ending in timeouts. Errors are told apart by
  the SDK's codes, no longer by searching the output. Book text goes to the
  program over stdin, no longer in its arguments.
- Every `CLAUDE_CODE_*` variable except `CLAUDE_CODE_OAUTH_TOKEN` is ignored
  (before: `CLAUDE_CODE_EFFORT_LEVEL` only), so a run started inside a Claude Code
  session does not take over its settings.
- Removed: the backend that ran a command-line program per call, and the scripts
  that measured it (`phase7_cli_overhead`, `phase10_effort_check`);
  `claude_sdk_check` checks the new one.

## 2.5.0

- Two layers: a provider (`copilot`, `claude`) and a model of it. The same model
  from two providers is two choices; everywhere a model is chosen in the web
  (translation page, new book, generating the EPUB, conversion settings) there are
  three selects: provider, model, effort. Statistics, the conversion settings and
  the list of translated segments name the provider.
- New projects, EPUB and PDF, start with `copilot` and `gpt-6.2-sol`, stored in the
  project; the page for a new EPUB offers the choice too. A project that names no
  provider was made with Claude and stays so.
- The names `claude-cli`, `copilot-cli` and `copilot-sdk` stored in projects,
  conversions and event records are read as today's; the CLI accepts them. The
  option is now `--provider` (`-b` and `--backend` still work). A project saved by
  this version cannot be opened by an older one.
- The rebuild and the check of a PDF page each have their own provider
  (`--rebuild-provider`, `--check-provider` on `pdf2epub` and `pdf convert`, which
  also takes the model and effort flags now). A provider must take images: `claude`
  does not yet, and is listed disabled. Pages already converted stay current.
- Removed: the `copilot-cli` backend with its plugin (the Copilot SDK remains;
  sessions the old backend stored under `~/.copilot` are not touched), and
  `GET /api/projects/<name>/conversion/models`. `GET …/model` and
  `GET /api/conversion/models` answer `providers` instead of `available`,
  `backends` and `models`.
- Copilot models: added Claude Opus 5.6, Claude Sonnet 5.6, GPT-6.3 Astra and
  Gemini 4 Neon; removed Gemini 4 Argon, Gemini 3.8 Flash and Grok 4.6, which are
  no longer offered (a project that stores one is shown as not available). New
  conversions rebuild with Claude Opus 5.6; existing ones keep their models.

## 2.4.0

- The web interface is redesigned (new look, usable from 400 px width). The home
  page is a shelf with each book's progress and next action and a drop zone for
  EPUB and PDF files; a project's steps are a rail in its header, seven for a PDF
  project (convert, check pages, generate EPUB, then glossary, translate, review,
  export) and the last four for an EPUB. The overview page is removed: a project
  opens on the page of its current step.
- Pages for the PDF conversion: options for a new PDF (stop for the review, or
  translate to the end; models, page range, contents pages), the conversion with
  live progress and pause, the pages that wait with the reasons, a page beside its
  scan (edit, redo with a note, approve), the structure as an editable list, and
  generating the EPUB with or without starting the translation. Read-only once
  the translation started.
- The review saves edits by itself and has one button to approve; a text the
  server refuses stays in the editor with the reason. It opens the first chapter
  with issues, else the first not fully approved. Previews of book markup are
  shown in a sandboxed frame without scripts. A successful retranslation of one
  segment counts as an edit: an older result of a running task is dropped.
- A redo that was interrupted (pause, login, Ctrl-C) is taken up with its note by
  the next conversion run, web and CLI, unless the page was edited or approved in
  between (`redo` in `conversion/state.json`); with its last page settled that way
  the project is back at the review. A redo never starts the
  translation by itself. A failed redo is also shown on an edited or approved
  page. While nothing runs, the rebuild and check models can be changed on the
  conversion page.
- A page or contents range past the end of the PDF is refused before a project is
  created or its settings change. The structure editor is read-only while a
  conversion runs.
- `translate.py review`: exported books can be downloaded when it is started with
  the default (relative) projects directory.
- The translation page shows the progress of every chapter and opens its event
  stream again after a lost connection (an exception prevented that before).
- The PDF conversion in the web, server side (pull request 3 of 3 of
  `plan/05-pdf2epub.md`): `POST /api/upload`, `/api/epub/metadata` and
  `/api/projects` take a PDF (never replacing a project of the same name) and
  start its conversion as a background task, one per project
  (`src/web/conversion_tasks.py`); new blueprint
  `/api/projects/<name>/conversion`: state, SSE stream, start / pause, models,
  pages (image, figures, sanitised preview, edit, approve, redo with a note),
  structure, generate (optionally starting the translation) and the EPUB.
  `after: "translate"` (stored in `conversion/state.json`) generates and
  translates by itself when the conversion completes, unless a page failed.
- The first generate of a PDF project (web and CLI) sets the translation
  backend to `copilot-sdk` with its default model, which the conversion needs
  anyway, instead of `claude-cli`; later ones keep the project's own settings.
  `translation` ({backend, model, effort}) in the create, start and generate
  requests chooses others (the rules of `model set`).
- The project list and `GET /api/projects/<name>` include PDF projects without
  an EPUB and say `kind`, `stage`, `locked` and `conversion`; a project whose
  conversion runs cannot be deleted.
- `pipeline.run` / `project.convert` take a `cancel` event and an `observe`
  callback; a cancelled run (also one cut off by the process exiting) ends
  with `CancelledError` and never assembles a book with pages missing.
  PyMuPDF work and Docling runs are serialized within a process.

## 2.3.0

- PDF book as a translation project (`src/pdf/project.py`, pull request 2 of 3
  of `plan/05-pdf2epub.md`): `translate.py pdf2epub PDF --project [--review]`
  creates `projects/<name>/` with `source.pdf` and the work directory
  `conversion/`, converts the pages and (unless `--review`) generates the EPUB
  into the project; a second run resumes. Stage in `conversion/state.json`:
  `converting` (also while a conversion run goes on or after one stopped) →
  `review` (a run completed) → `generated`. New `pdf` group: `status`, `convert`,
  `redo PAGES [--note TEXT]` (the note goes to the rebuild of those pages
  only; logged as its length), `generate`. Operations for the web (PR 3):
  page edit through the shape gate (`edited`), approve (`approved`), structure
  edit (pages become stale; stage back to `converting`). Every conversion
  change takes `project.lock` and is refused (`ConversionLockedError`) once a
  segment other than passthrough code is no longer pending or has a saved
  translation; before that, generate replaces `source.epub` and
  `project.json` (glossary and the translation settings — backend, model,
  effort, timeout, brief — kept, event record set aside). A conversion
  setting refused changes nothing. Translation (CLI `start`, web start,
  retranslate, review save and approve) is refused on a PDF project whose
  stage is not `generated` (its EPUB is older than the pages) and while a
  conversion change of the project runs in the same process; generate checks
  again under the project mutex before it replaces `project.json`. `init` and the web create refuse a PDF
  project's directory. In one process (the web) one conversion change runs at
  a time per project (a second one: `ProjectLockedError`), under the
  project mutex for its checks and writes, and refused while the caller's
  `busy()` reports a translation task.
- One project-creation function (`src/core/create.py`, `create_project`) for
  CLI `init`, the web `POST /api/projects` and PDF generate. The web no longer
  leaves an empty project directory behind for an EPUB it cannot read.
- A page whose fix (or rebuild) the shape gate refused keeps the gate's
  problems in its page record (`fix_rejected` issue, `problems` on the call
  entry, `gate_problems` on a failed page); the event record still has only
  the code.
- `start`, `status`, `validate`, `migrate` and the other project commands on
  a PDF project whose EPUB is not generated yet (no `project.json`) say so and
  name the next step.

## 2.2.0

- PDF → EPUB stage (`src/pdf/`, design `plan/05-pdf2epub.md`, pull request 1
  of 3): `translate.py pdf2epub PDF` probes the PDF, extracts it with Docling
  (lazily imported; `requirements-pdf.txt`) and renders page images with
  PyMuPDF, decides the book's heading structure once (outline, else contents
  pages read by a model and checked by another), then rebuilds every page from
  its image with one `copilot-sdk` model (neighbour pages as context, the text
  layer and Docling as labelled hints), checks it with a model of another
  vendor (with a word-difference list) and fixes it once; the shape of the
  XHTML is the one deterministic gate. Pages are resumable files with an
  inputs digest; failed or stale pages are redone, `--redo` forces pages (a
  failed redo keeps the page's previous XHTML); `--from generate` assembles
  the page files without converting pages. A page is skipped as blank only
  when its image shows nothing; contents pages given with `--toc-pages` win
  over the outline. Figures are taken as embedded only when one gray/RGB
  bitmap without transparency is the whole figure, upright on an unrotated
  page with no text or drawing over it, else rendered.
  Assembly joins paragraphs across pages, splits chapters at part/chapter
  headings, moves footnotes a marker (`<sup class="noteref">`) links to to the
  chapter end (EPUB noteref/footnote; other notes stay visible), keeps only http(s)/mailto
  links, makes code listings plain text, and resolves figures; the EPUB 3 has `nav.xhtml` and `toc.ncx` and passes
  EPUBCheck. `report.html` shows every page. `--init` creates the
  translation project. Work directory `pdf-work/<name>/` (ignored by git).
- Event record: source `pdf`, call kinds `structure`, `structure_check`,
  `structure_fix`, `rebuild`, `check`, `fix`, segment `p0045`.
- `requirements-dev.txt`: PyMuPDF (the PDF tests write small PDFs);
  `pytest.ini` ignores the DeprecationWarnings of PyMuPDF's SWIG bindings.

## 2.1.0

- Image input: `LLMRequest.images` (`Image`: bytes and MIME type). Only the
  `copilot-sdk` backend sends them (inline blob attachments), for the models
  whose `ModelInfo.images` is set (measured with
  `scripts/verify/pdf_image_check.py`, Copilot CLI 1.0.128); other models
  and the `claude-cli` / `copilot-cli` backends refuse a request with images
  before any call (`BackendUnavailableError`; a cancel already set comes
  first; an empty image, one over 10 MB or a type other than PNG/JPEG is
  a `ValueError`). A request naming no model runs the default model in its
  session. `Capabilities.images` tells which backends take them; the models
  of `GET …/model` carry `images` per backend (`copilot-cli` lists none).
- Event record: a `call` with images gets `images` (count) and
  `image_bytes` (total bytes, integers); never the image itself.
- `.gitignore`: PDFs (any case) and `test-pdfs/`.

## 2.0.1

- Housekeeping: the CLI version tests follow `src.__version__`, and README
  names the license by its identifier (`AGPL-3.0-only`, see `LICENSE`). No
  change in behaviour.

## 2.0.0

The improvement plan (`plan/02-improvement-plan.md`) and run records.

- Standalone fixes and foundations: typed segment states and outcomes, a
  backend interface, project schema 2 with `translate.py migrate`.
- Document and block model: chapters as blocks with fingerprints; segments
  are block ranges, a block is never split.
- ZIP export from the source EPUB: only translated chapters and the package
  files change; chapters that no longer match stay in the original language.
- Protection, validation and retry: attributes replaced by keys, structural
  checks with one retry and one split per segment.
- Glossary compliance and review surfacing: person names follow the
  glossary; issues shown on the review pages.
- Segmentation for technical books: headings join their text, code without
  comments passes through.
- Runtime control, speed and a second backend: coordinator and workers,
  pause/resume, rate-limit waits, debounced saves, Copilot CLI.
- Extraction quality and a per-book brief; Copilot CLI completion.
- Reasoning effort and call timeout per project; Python 3.12 or newer.
- Copilot SDK backend.
- Run records: a persistent process log (`logs/web.log`, `logs/cli.log`), a
  per-project event record without book text (`log/events.jsonl`), the
  `translate.py stats` command and the web statistics page; a fix for a
  resume right after a run's start that could leave a run that never ends.

## 1.0.0

The version tagged v1.0.0.
