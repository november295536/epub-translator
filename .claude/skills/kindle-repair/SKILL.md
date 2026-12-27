---
name: kindle-repair
description: Diagnose and repair an EPUB that Kindle does not let the reader resize (font size, font or layout controls missing or greyed out), that Send to Kindle rejects or warns about (E016), or that Kindle Previewer refuses or reports as "Enhanced Typesetting: Not Supported". Works on any EPUB, exported by this application or not. Use when the user says a book is broken on Kindle, cannot change its font size, or was not accepted by Amazon (字級/字型不能調整、書本格式壞掉、Send to Kindle 失敗).
---

# Repair a book for Kindle

Kindle lets a reader change font and size only in a book it converts with
"Enhanced Typesetting: Supported". One bad element on one page switches it off
for the whole book. Run everything from the repository root with the venv active.

Rules:
- Never write to the user's book. The result is a new file beside it.
- Conversions are heavy. Run one at a time, never beside another heavy job (test
  suite, mutation run). `previewer.py` waits for memory; do not work around it.
- The repository is public: no book title, text or file name of a book in a
  commit, test, PR or document. Tests use invented content.
- A book with DRM (its pages are not readable XML, `META-INF/encryption.xml`
  covers more than fonts) cannot be repaired. Say so and stop.

## 1. Look for the known causes (seconds)

    python3 scripts/verify/kindle_check.py BOOK.epub

It names the cause and the page. The causes are described in its docstring.

## 2. Repair

    python3 scripts/kindle/repair.py BOOK.epub        # writes BOOK-kindle.epub

- "names no language": look at the text, then pass `--language` (zh-TW, ja, ...).
- When the book is an export of this application, export it again instead: the
  exporter makes the same repairs. If the new export still fails, the exporter
  has a gap; fix it there.
- `unreadable_page`: the page is not well-formed XML. Correct that page by hand
  in a copy; the script leaves it alone.

## 3. Confirm with Kindle Previewer (0.5 to 4 minutes a book)

    python3 scripts/kindle/previewer.py setup         # once; may download 470 MB
    python3 scripts/kindle/previewer.py convert BOOK-kindle.epub

`PASS … Supported` is the goal. Step 1 passing is not enough: it knows only the
causes found so far. If `epubcheck` is installed, compare its errors for the
original and the copy: the repair must add none.

## 4. Not Supported although step 1 finds nothing: a new cause

    python3 scripts/kindle/previewer.py bisect BOOK-kindle.epub --keep DIR

It prints the pages at fault and saves each as a small book. Tell the user how
long it may take: roughly 2 × log2(pages) conversions for one bad page, each
shorter than the one before. Measured: a book of 370 pages with 7 bad ones took
70 conversions, 20 minutes. So repair the known causes first, and run it in the
background.

Then find the element, one change at a time on the small book, converting after
each: first the book's language set to `en`, then the page's unusual elements
and attributes, the stylesheets, halves of the body.

- Name a cause only when the same book with only that thing changed converts as
  Supported, and putting it back makes it Not Supported again. Plausible guesses
  were wrong several times: a stretched SVG cover does it in some books and not
  in others, and a table caption only in a book marked zh-TW / zh-Hant.
- Say what is not known instead of filling the gap with a theory.
- `refused` with an E-code is another kind of problem: look up the code.

## 5. Keep a new cause

In a worktree and a PR, in this order:
1. `scripts/verify/kindle_check.py`: the finding, with its description and what
   was and was not measured; tests in `tests/test_kindle_check.py`.
2. The repair: in `_make_resizable` (`src/epub/exporter.py`) when it is safe for
   every book, so that exports and `repair.py` both get it (then a version bump
   and changelog entry, see "Releases" in CLAUDE.md); else in
   `scripts/kindle/repair.py`.
3. `phase3_export_check.py` on the projects, then `convert` on the repaired book.

## 6. Report

Say which causes were found, what changed in the look of the book (a cover no
longer stretched, a caption above its table), where the new file is, and whether
Previewer said Supported. The final proof is the delivery itself: ask the user
to send the file with Send to Kindle; it cannot be tested from here.

When done, offer `python3 scripts/kindle/previewer.py clean` to free the disk space.
