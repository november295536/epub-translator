"""Conversion settings (plan/05-pdf2epub.md section 4): stored in
`settings.json` at the first run, reused on resume; a flag changes them."""

from __future__ import annotations

import src.llm as llm

# A provider none of whose models takes images
IMAGES_UNSUPPORTED_MESSAGE = '目前不支援圖片'

DEFAULTS = {
    'rebuild_provider': 'copilot',
    'rebuild_model': 'claude-opus-5.6',
    'rebuild_effort': 'high',
    'check_provider': 'copilot',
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

# The two models of a page, each with its own provider, model and effort
ROLES = ('rebuild', 'check')
# The model of both roles on a provider that does not have the one of DEFAULTS
ROLE_MODELS = {'claude': 'opus'}

# The settings that go into a page's inputs digest (see page_settings):
# changing one redoes the pages
PAGE_KEYS = ('rebuild_model', 'rebuild_effort', 'check_model', 'check_effort', 'dpi', 'diff_list')

MAX_WORKERS = 20
# An override that sets a setting back to None (`--pages all`, `--toc-pages auto`)
CLEAR = 'clear'
TIMEOUT_RANGE = (30, 3600)


class SettingError(ValueError):
    """A setting that cannot be used; the message names it."""


def read(stored: dict | None) -> dict:
    """The settings of a settings.json (None: the defaults), what it does not
    hold filled with the defaults (no provider before 2.5.0: copilot)."""
    settings = {**DEFAULTS, **{k: v for k, v in (stored or {}).items() if k in DEFAULTS}}
    for role in ROLES:
        settings[f'{role}_provider'] = llm.provider_name(settings[f'{role}_provider'])
    return settings


def merge(stored: dict | None, overrides: dict) -> dict:
    """The stored settings (see read) with the overrides that are not None
    applied (CLEAR: back to None), validated. A role that changes its
    provider without naming a model takes role_default's model and effort."""
    settings = read(stored)
    given = {k: (None if v == CLEAR else v) for k, v in overrides.items() if v is not None and k in DEFAULTS}
    for role in ROLES:
        provider = llm.provider_name(given.get(f'{role}_provider', settings[f'{role}_provider']))
        if provider != settings[f'{role}_provider'] and provider in llm.BACKENDS and f'{role}_model' not in given:
            settings.update(role_default(role, provider))
        given[f'{role}_provider'] = provider
    settings.update(given)
    validate(settings)
    return settings


def role_default(role: str, provider: str) -> dict:
    """The model and effort settings of a role on `provider`: the role's
    default model when the provider has it, else the provider's (ROLE_MODELS)."""
    backend = llm.backend_for(provider)
    model = DEFAULTS[f'{role}_model']
    if model not in [m.alias for m in backend.list_models()]:
        model = ROLE_MODELS.get(provider, backend.default_model)
    return {f'{role}_model': model, f'{role}_effort': DEFAULTS[f'{role}_effort']}


def role_call(settings: dict, role: str) -> dict:
    """The provider, model and effort arguments of Caller.call for a role."""
    return {key: settings[f'{role}_{key}'] for key in ('provider', 'model', 'effort')}


def page_settings(settings: dict) -> dict:
    """The settings part of a page's inputs digest. A provider is in it only
    when it is not copilot, the only one before 2.5.0: the pages converted
    then stay current."""
    providers = [f'{role}_provider' for role in ROLES if settings[f'{role}_provider'] != 'copilot']
    return {k: settings[k] for k in (*PAGE_KEYS, *providers)}


def validate(s: dict) -> None:
    for role in ROLES:
        provider = s[f'{role}_provider']
        if provider not in llm.BACKENDS:
            raise SettingError(f'{role} provider: {provider!r} is not one of {", ".join(llm.BACKENDS)}')
        models = {m.alias: m for m in llm.backend_for(provider).list_models()}
        if not any(m.images for m in models.values()):
            raise SettingError(f'{role} provider: {llm.provider_label(provider)} {IMAGES_UNSUPPORTED_MESSAGE}'
                               '，不能用來轉換頁面')
        name = s[f'{role}_model']
        model = models.get(name)
        if model is None:
            raise SettingError(f'{role} model: {name!r} is not a model of {provider} '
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
