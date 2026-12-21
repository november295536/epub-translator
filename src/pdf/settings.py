"""Conversion settings (plan/05-pdf2epub.md section 4): stored in
`settings.json` at the first run, reused on resume; a flag changes them."""

from __future__ import annotations

from src.llm.copilot_sdk import CopilotSDK

BACKEND = 'copilot-sdk'

DEFAULTS = {
    'rebuild_model': 'claude-opus-5.5',
    'rebuild_effort': 'high',
    'check_model': 'gpt-6.2-sol',
    'check_effort': 'high',
    'workers': 6,
    'timeout': 900,
    'dpi': 200,
    'figure_dpi': 300,
    'toc_pages': None,     # [first, last] PDF pages; None: auto
    'pages': None,         # [first, last] PDF pages; None: all
    'title': None,         # None: from the PDF metadata, else the first heading
    'author': None,
    'diff_list': True,
}

# The settings that go into a page's inputs digest: changing one redoes the pages
PAGE_KEYS = ('rebuild_model', 'rebuild_effort', 'check_model', 'check_effort', 'dpi', 'diff_list')

MAX_WORKERS = 20
# An override that sets a setting back to None (`--pages all`, `--toc-pages auto`)
CLEAR = 'clear'
TIMEOUT_RANGE = (30, 3600)


class SettingError(ValueError):
    """A setting that cannot be used; the message names it."""


def merge(stored: dict | None, overrides: dict) -> dict:
    """The stored settings (or the defaults) with the overrides that are not
    None applied (CLEAR: back to None), validated."""
    settings = dict(DEFAULTS)
    settings.update({k: v for k, v in (stored or {}).items() if k in DEFAULTS})
    settings.update({k: (None if v == CLEAR else v) for k, v in overrides.items()
                     if v is not None and k in DEFAULTS})
    validate(settings)
    return settings


def validate(s: dict) -> None:
    models = {m.alias: m for m in CopilotSDK().list_models()}
    for role in ('rebuild', 'check'):
        name = s[f'{role}_model']
        model = models.get(name)
        if model is None:
            raise SettingError(f'{role} model: {name!r} is not a {BACKEND} model '
                               f'(one of {", ".join(sorted(models))})')
        if not model.images:
            raise SettingError(f'{role} model: {name!r} does not take image input')
        effort = s[f'{role}_effort']
        if model.efforts and effort not in model.efforts:
            raise SettingError(f'{role} effort: {effort!r} is not a level of {name} '
                               f'({", ".join(model.efforts)})')
        if not model.efforts:
            s[f'{role}_effort'] = None
    if not 1 <= int(s['workers']) <= MAX_WORKERS:
        raise SettingError(f'workers: 1–{MAX_WORKERS}')
    if not TIMEOUT_RANGE[0] <= int(s['timeout']) <= TIMEOUT_RANGE[1]:
        raise SettingError(f'timeout: {TIMEOUT_RANGE[0]}–{TIMEOUT_RANGE[1]} seconds')
    for key in ('dpi', 'figure_dpi'):
        if not 50 <= int(s[key]) <= 600:
            raise SettingError(f'{key}: 50–600')
    for key in ('toc_pages', 'pages'):
        r = s[key]
        if r is not None and not (isinstance(r, list) and len(r) == 2 and 1 <= r[0] <= r[1]):
            raise SettingError(f'{key}: A-B with 1 <= A <= B')


def parse_range(text: str | None) -> list | None | str:
    """`A-B` (or `A`) as [A, B]; 'all' / 'auto' as the string 'clear';
    None as None. Raises SettingError."""
    if text is None:
        return None
    text = text.strip().lower()
    if text in ('all', 'auto'):
        return CLEAR
    first, sep, last = text.partition('-')
    try:
        a = int(first)
        b = int(last) if sep else a
    except ValueError:
        raise SettingError(f'not a page range: {text!r} (A-B)') from None
    if not 1 <= a <= b:
        raise SettingError(f'not a page range: {text!r} (A-B with 1 <= A <= B)')
    return [a, b]


def parse_pages(text: str) -> set[int]:
    """`12,45-47` as {12, 45, 46, 47}. Raises SettingError."""
    pages: set[int] = set()
    for part in text.split(','):
        if not part.strip():
            continue
        r = parse_range(part)
        if not isinstance(r, list):
            raise SettingError(f'not a page list: {text!r}')
        pages.update(range(r[0], r[1] + 1))
    return pages
