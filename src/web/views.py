"""What the page templates show: a project's counts, its step rail, its
chapters and its place on the shelf.

The step rail (templates/project/_steps.html) takes a list of groups:

    [{'label': '翻譯成繁體中文', 'steps': [step(...), ...]}, ...]

An EPUB project has the one group of `translation_steps`; a PDF project puts
a group with its conversion steps before it.
"""

from __future__ import annotations

import html
import os
import re
import zlib

from flask import render_template

from src.core.project import ProjectManager
from src.glossary.glossary_manager import load_glossary
from src.web.tasks import TaskManager

# Cloth colours of the covers (classes cloth-0 ... in static/style.css)
CLOTHS = 6

_HEADING = re.compile(r'<h[1-6]\b[^>]*>(.*?)</h[1-6]>', re.DOTALL | re.IGNORECASE)
_TAG = re.compile(r'<[^>]+>')
_CJK = re.compile(r'[\u3040-\u30ff\u3400-\u9fff\uf900-\ufaff]')


def step(name: str, label: str, status: str, detail: str = '', href: str | None = None) -> dict:
    """One step of the rail. status: `done`, `now` (the work is here),
    `alert` (needs the user) or `todo`; href None: it cannot be opened, and
    `detail` says why."""
    return {'name': name, 'label': label, 'status': status, 'detail': detail, 'href': href}


def counts(pm: ProjectManager) -> dict:
    """The project's segments that need a translation: code kept as it is
    (passthrough) is in none of the numbers but its own."""
    progress = pm.get_progress()
    return {
        'total': progress['total'] - progress['passthrough'],
        'done': progress['translated'] + progress['reviewed'] - progress['passthrough'],
        'reviewed': progress['reviewed'],
        'pending': progress['pending'],
        'failed': progress['failed'],
        'passthrough': progress['passthrough'],
        'issues': sum(1 for s in pm.data.segments if s.issues),
    }


def current_step(n: dict, active: bool = False) -> str:
    """The page a project opens on. `active`: a translation task has it."""
    if active or n['pending'] or n['failed']:
        return 'translation'
    if n['issues'] or n['reviewed'] < n['total']:
        return 'review'
    return 'export'


def step_url(project_name: str, name: str, n: dict) -> str:
    """The page of a step; the review opens on the segments with issues."""
    url = f'/project/{project_name}/{name}'
    return url + '?issues=1' if name == 'review' and n['issues'] else url


def _has_export(project_dir: str) -> bool:
    try:
        return any(f.endswith('.epub') for f in os.listdir(os.path.join(project_dir, 'output')))
    except OSError:
        return False


def translation_steps(project_name: str, pm: ProjectManager, n: dict) -> list[dict]:
    """術語表, 翻譯, 審閱, 匯出: the steps every project ends with."""
    base = f'/project/{project_name}'
    glossary = load_glossary(os.path.join(pm.project_dir, 'glossary.json'))
    terms = len(glossary.entries) if glossary is not None else 0
    if glossary is None:
        glossary_step = ('alert', '無法讀取')
    else:
        glossary_step = ('done', f'{terms} 個') if terms else ('todo', '選用，還沒建立')

    if n['pending']:
        translation = ('now', f"{n['done']} / {n['total']} 段")
    elif n['failed']:
        translation = ('alert', f"{n['failed']} 段失敗")
    else:
        translation = ('done', f"{n['total']} 段")

    if n['issues']:
        review = ('alert', f"{n['issues']} 段待看")
    elif n['pending'] or n['failed']:
        review = ('todo', '可以邊翻邊看')
    elif n['reviewed'] < n['total']:
        review = ('now', f"{n['reviewed']} / {n['total']} 段通過")
    else:
        review = ('done', '全部通過')

    # as the export API: nothing translated, nothing to export
    if _has_export(pm.project_dir):
        export = ('done', '已匯出過', f'{base}/export')
    elif n['done']:
        export = ('now' if review[0] == 'done' else 'todo', '隨時可以匯出', f'{base}/export')
    else:
        export = ('todo', '翻譯後才能匯出', None)
    return [
        step('glossary', '術語表', *glossary_step, href=f'{base}/glossary'),
        step('translation', '翻譯', *translation, href=f'{base}/translation'),
        step('review', '審閱', *review, href=f'{base}/review'),
        step('export', '匯出', export[0], export[1], export[2]),
    ]


def step_groups(project_name: str, pm: ProjectManager, n: dict) -> list[dict]:
    return [{'label': '翻譯成繁體中文', 'steps': translation_steps(project_name, pm, n)}]


def project_page(template: str, project_name: str, pm: ProjectManager, page: str, **data) -> str:
    """Render a page of a project under its header. `page`: the step it
    belongs to, or `search` / `stats`."""
    with pm.mutex:
        n = counts(pm)
        groups = step_groups(project_name, pm, n)
    return render_template(template, project_name=project_name, title=pm.data.title,
                           author=pm.data.author, counts=n, step_groups=groups,
                           current_page=page, **data)


def _heading(markup: str) -> str:
    match = _HEADING.search(markup)
    return ' '.join(html.unescape(_TAG.sub('', match.group(1))).split()) if match else ''


def chapters(pm: ProjectManager) -> list[dict]:
    """The chapters in book order: the counts of `get_chapters`, a `title`
    (the first heading, translated when it is; else the chapter's id), the
    segments with issues and the passthrough ones."""
    result = {c['chapter_id']: {**c, 'title': '', 'issues': 0, 'passthrough': 0}
              for c in pm.get_chapters()}
    for seg in pm.data.segments:
        chapter = result[seg.chapter_id]
        chapter['issues'] += bool(seg.issues)
        chapter['passthrough'] += seg.passthrough
        if not chapter['title']:
            chapter['title'] = _heading(seg.translated_text) or _heading(seg.html)
    for chapter in result.values():
        chapter['title'] = chapter['title'] or chapter['chapter_id']
    return list(result.values())


def cover(name: str, title: str) -> dict:
    """A project's cover: always the same cloth, a vertical label for a
    title in Chinese characters."""
    return {'title': title or name, 'cloth': zlib.crc32(name.encode()) % CLOTHS,
            'vertical': bool(_CJK.search(title or ''))}


def _next_action(n: dict, chapter_count: int, task) -> tuple[str, str, str, str]:
    """(tone, headline, detail, button) of a project on the shelf. tone:
    `alert` (waits for the user's decision), `go` (the next step can start)
    or `calm`."""
    translated = f"{n['done']} / {n['total']} 段"
    failed = f"{n['failed']} 段失敗" if n['failed'] else '沒有失敗段落'
    if task is not None and task.state == 'paused':
        if task.error and task.resume_at is None:   # e.g. an expired login
            return 'alert', f'翻譯停下來了，{translated}', task.error, '看原因'
        return 'calm', f'翻譯已暫停，{translated}', failed, '看進度'
    if task is not None:
        return 'calm', f'翻譯中，{translated}', f'{chapter_count} 個章節，{failed}', '看進度'
    if not n['done'] and not n['failed']:
        return 'go', '還沒開始翻譯', f"{chapter_count} 個章節，{n['total']} 段", '開始翻譯'
    if n['pending']:
        return 'go', f'翻譯到一半，{translated}', failed, '繼續翻譯'
    if n['failed']:
        return 'alert', f"{n['failed']} 段翻譯失敗", f"其餘 {n['done']} 段已翻譯", '處理失敗段落'
    if n['issues']:
        return 'alert', f"{n['issues']} 段需要審閱", f"{n['total']} 段已全部翻譯", '審閱譯文'
    if n['reviewed'] < n['total']:
        return ('go', '翻譯完成，可以審閱', f"{n['reviewed']} / {n['total']} 段已通過", '審閱譯文')
    return 'calm', '全部審閱完成', f"{n['total']} 段都通過了", '匯出'


def shelf(projects_dir: str) -> list[dict]:
    """The books of the home page, by project name."""
    books = []
    if not os.path.isdir(projects_dir):
        return books
    manager = TaskManager()
    for name in sorted(os.listdir(projects_dir)):
        if not ProjectManager(os.path.join(projects_dir, name)).exists():
            continue
        # A running task's project in memory (the file lags by the save window)
        pm = manager.get_or_load_pm(name, projects_dir)
        with pm.mutex:
            n = counts(pm)
            groups = step_groups(name, pm, n)
            chapter_count = len(pm.get_chapters())
        task = manager.get_task(name) if manager.task_active(name) else None
        tone, headline, detail, button = _next_action(n, chapter_count, task)
        books.append({
            'name': name, 'title': pm.data.title or name, 'author': pm.data.author, 'kind': 'EPUB',
            'cover': cover(name, pm.data.title), 'step_groups': groups,
            'tone': tone, 'headline': headline, 'detail': detail, 'button': button,
            'href': step_url(name, current_step(n, task is not None), n),
        })
    return books
