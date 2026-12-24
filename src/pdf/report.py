"""Step 6, report.html (plan/05-pdf2epub.md section 3.6): one row per page
(thumbnail, rendered XHTML, status, the check's issues), a filter for
disputed / failed pages, totals per call kind and the structure. A static
file in the work directory (it holds book text: local only)."""

from __future__ import annotations

import html
import re

from src.pdf.workdir import WorkDir, write_bytes

STYLE = """body { font-family: -apple-system, sans-serif; margin: 1em; }
table { border-collapse: collapse; width: 100%; }
td, th { border: 1px solid #ccc; padding: 0.4em; vertical-align: top; text-align: left; }
td.thumb img { width: 220px; border: 1px solid #ddd; }
td.page { font-family: Georgia, serif; max-width: 45em; }
td.page pre { white-space: pre-wrap; background: #f6f6f6; }
td.page img { max-width: 300px; }
.smallcaps { font-variant: small-caps; }
aside.footnote { font-size: 0.85em; border-top: 1px solid #ddd; }
p.cont { border-left: 3px solid #9cf; padding-left: 4px; }
p.open { border-right: 3px solid #9cf; padding-right: 4px; }
.status-ok { color: #080; } .status-disputed { color: #c60; font-weight: bold; }
.status-failed { color: #c00; font-weight: bold; }
.issues li { margin-bottom: 0.3em; }
body.only-problems tr.row-ok { display: none; }
"""


def _esc(text) -> str:
    return html.escape('' if text is None else str(text))


def totals(calls: list) -> dict:
    out: dict = {}
    for c in calls:
        t = out.setdefault(c['kind'], {'calls': 0, 'tokens_in': 0, 'tokens_out': 0, 'seconds': 0.0})
        t['calls'] += 1
        t['tokens_in'] += c.get('tokens_in') or 0
        t['tokens_out'] += c.get('tokens_out') or 0
        t['seconds'] += c.get('seconds') or 0
    return out


def write_report(work: WorkDir, pages: list[int], records: dict, structure: dict | None, figures: list,
                 problems: list, epub_path: str | None) -> None:
    fig_files = {f['id']: f['file'] for f in figures if f.get('file')}
    calls = list((structure or {}).get('calls', []))
    counts: dict = {}
    rows = []
    for p in pages:
        rec = records.get(p)
        status = rec['status'] if rec else 'missing'
        counts[status] = counts.get(status, 0) + 1
        if rec:
            calls += rec.get('calls', [])
        xhtml = (rec or {}).get('xhtml') or ''
        xhtml = re.sub(r'src="(fig-\d{4}-\d+)"', lambda m: f'src="{_esc(fig_files.get(m.group(1), ""))}"', xhtml)
        issues = ''.join(f'<li><b>{_esc(i.get("kind"))}</b>: {_esc(i.get("found"))} → {_esc(i.get("expected"))}'
                         f' <i>({_esc(i.get("where"))})</i></li>' for i in (rec or {}).get('issues', []))
        detail = []
        if rec and rec.get('fixed'):
            detail.append('fixed')
        if rec and rec.get('diff'):
            detail.append(f'diff: {rec["diff"]["missing"]} missing / {rec["diff"]["extra"]} extra')
        if rec and rec.get('error'):
            detail.append(_esc(rec['error']))
        page_problems = ''.join(f'<li>{_esc(m)}</li>' for pp, m in problems if pp == p)
        page_problems += ''.join(f'<li>figure {_esc(f["id"])}: {_esc(f["warning"])}</li>'
                                 for f in figures if f.get('page') == p and f.get('warning'))
        row_class = 'row-ok' if status == 'ok' and not page_problems else 'row-problem'
        thumb = f'pages/{p:04d}.png'
        rows.append(
            f'<tr class="{row_class}" id="p{p}"><td>{p}</td>'
            f'<td class="thumb"><a href="{thumb}"><img loading="lazy" src="{thumb}" alt="page {p}"/></a></td>'
            f'<td class="page">{xhtml}</td>'
            f'<td><span class="status-{_esc(status)}">{_esc(status)}</span><br/>{"<br/>".join(detail)}'
            f'<ul class="issues">{issues}{page_problems}</ul></td></tr>')
    total_rows = ''.join(
        f'<tr><td>{_esc(k)}</td><td>{t["calls"]}</td><td>{t["tokens_in"]}</td><td>{t["tokens_out"]}</td>'
        f'<td>{t["seconds"]:.0f}</td></tr>' for k, t in sorted(totals(calls).items()))
    s = structure or {}
    entries = ''.join(f'<tr><td>{_esc(e["level"])}</td><td>{_esc(e["label"])}</td><td>{_esc(e["title"])}</td>'
                      f'<td>{_esc(e["printed_page"])}</td><td>{_esc(e["pdf_page"])}</td></tr>'
                      for e in s.get('entries', []))
    check = s.get('check') or {}
    summary = ', '.join(f'{k} {v}' for k, v in sorted(counts.items()))
    doc = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"/><title>PDF → EPUB report</title><style>{STYLE}</style></head>
<body>
<h1>PDF → EPUB report</h1>
<p>Pages: {summary or 'none'}. EPUB: {_esc(epub_path or 'not written')}</p>
<p><label><input type="checkbox" onchange="document.body.classList.toggle('only-problems', this.checked)"/>
only disputed / failed pages and pages with problems</label></p>
<h2>Calls</h2>
<table><tr><th>kind</th><th>calls</th><th>tokens in</th><th>tokens out</th><th>seconds</th></tr>{total_rows}</table>
<h2>Structure</h2>
<p>Source: {_esc(s.get('source', 'none'))}; contents pages: {_esc(s.get('toc_pages'))}; offset: {_esc(s.get('offset'))};
entries: {len(s.get('entries', []))}; check issues: {_esc(check.get('issues'))}, fixed: {_esc(check.get('fixed'))}.
{'No outline and no contents pages: every page decided its own heading levels.' if s.get('source') == 'inferred' else ''}</p>
<details><summary>Entries</summary>
<table><tr><th>level</th><th>label</th><th>title</th><th>printed page</th><th>PDF page</th></tr>{entries}</table>
</details>
<h2>Pages</h2>
<table><tr><th>page</th><th>image</th><th>rebuilt XHTML</th><th>status</th></tr>
{''.join(rows)}
</table>
</body></html>
"""
    write_bytes(work.report, doc.encode('utf-8'))
