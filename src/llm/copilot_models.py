"""What the Copilot backend (copilot_sdk.py) knows about Copilot: its models
and the texts of its errors."""

from __future__ import annotations

import re

from src.llm.base import EFFORT_LEVELS, ModelInfo

# The models Copilot offers for chat (not `auto`, coding-specific or
# internal ones), ids as the CLI spells them; the multiplier is the premium
# requests Copilot counts per request on the account when they were listed.
# Effort levels: the ones Copilot CLI 1.0.114 accepted for `--reasoning-effort`
# with each model, probed without a model call (plan/03-acceptance-log.md,
# Phase 10, review round 1); no command lists them and they can change with
# the CLI. Claude Haiku 4.5 takes none.
# Images: the model read a generated PNG through the SDK
# (scripts/verify/pdf_image_check.py). Last measured 2026-12-22 with Copilot
# CLI 1.0.128 (plan/03-acceptance-log.md, "Copilot model refresh (2.5.0)").
# Newest first inside a family.
_TO_HIGH = ('low', 'medium', 'high')
_TO_XHIGH = ('low', 'medium', 'high', 'xhigh')
_WITH_NONE = ('none',) + EFFORT_LEVELS
MODELS = [
    ModelInfo('claude-sonnet-5.6', 'Claude Sonnet 5.6', '品質與速度兼顧（1x）', EFFORT_LEVELS, images=True),
    ModelInfo('claude-sonnet-5.5', 'Claude Sonnet 5.5', '前一代 Sonnet（1x）', EFFORT_LEVELS, images=True),
    ModelInfo('claude-sonnet-5', 'Claude Sonnet 5', '較舊的 Sonnet（1x）', EFFORT_LEVELS, images=True),
    ModelInfo('claude-opus-5.6', 'Claude Opus 5.6', '最高品質，費用高（15x）', EFFORT_LEVELS, images=True),
    ModelInfo('claude-opus-5.5', 'Claude Opus 5.5', '前一代 Opus，費用高（15x）', EFFORT_LEVELS, images=True),
    ModelInfo('claude-haiku-5.5', 'Claude Haiku 5.5', '快速（1x）', EFFORT_LEVELS, images=True),
    ModelInfo('claude-haiku-4.5', 'Claude Haiku 4.5', '最便宜，適合簡單內容（0.33x）', images=True),
    ModelInfo('gpt-6.3-astra', 'GPT-6.3 Astra', 'OpenAI 模型（1x）', EFFORT_LEVELS, images=True),
    ModelInfo('gpt-6.2-sol', 'GPT-6.2 Sol', 'OpenAI 模型（1x）', EFFORT_LEVELS, images=True),
    ModelInfo('gpt-6.2-astra', 'GPT-6.2 Astra', 'OpenAI 模型（1x）', EFFORT_LEVELS, images=True),
    ModelInfo('gpt-6.1-sol', 'GPT-6.1 Sol', 'OpenAI 模型（1x）', EFFORT_LEVELS, images=True),
    ModelInfo('gpt-6.1-terra', 'GPT-6.1 Terra', 'OpenAI 模型（1x）', EFFORT_LEVELS, images=True),
    ModelInfo('gpt-6-sol', 'GPT-6 Sol', 'OpenAI 模型（1x）', _WITH_NONE, images=True),
    ModelInfo('gpt-6-luna', 'GPT-6 Luna', 'OpenAI 模型（1x）', _WITH_NONE, images=True),
    ModelInfo('gpt-6-astra', 'GPT-6 Astra', 'OpenAI 模型（1x）', EFFORT_LEVELS, images=True),
    ModelInfo('gpt-5.6-sol', 'GPT-5.6 Sol', 'OpenAI 模型（1x）', _WITH_NONE, images=True),
    ModelInfo('gpt-5.6-luna', 'GPT-5.6 Luna', 'OpenAI 模型（1x）', _WITH_NONE, images=True),
    ModelInfo('gemini-4-neon', 'Gemini 4 Neon', 'Google 模型（1x）', _TO_XHIGH, images=True),
    ModelInfo('gemini-4-carbon', 'Gemini 4 Carbon', 'Google 模型，較慢（1x）', _TO_HIGH, images=True),
    ModelInfo('gemini-4-hydrogen', 'Gemini 4 Hydrogen', 'Google 模型（1x）', _TO_HIGH, images=True),
    ModelInfo('grok-4.7', 'Grok 4.7', 'xAI 模型（1x）', _TO_XHIGH, images=True),
]

DEFAULT_MODEL = 'gpt-6.2-sol'

AUTH_HINT = '請在終端執行 copilot login 重新登入'

# Error text of the Copilot runtime. Rate limits: the messages `copilot help
# limits` documents all say "rate limit" ("Rate limited." too); not observed.
# Expired or missing credentials and refusals could not be produced: those
# patterns are guesses kept narrow
_RATE_LIMIT_PATTERN = re.compile(r'rate.?limit', re.IGNORECASE)
_AUTH_PATTERN = re.compile(r'not (?:logged in|authenticated)|copilot login|unauthori[sz]ed',
                           re.IGNORECASE)
_UNAVAILABLE_PATTERN = re.compile(r'Model "[^"]*" is not available', re.IGNORECASE)
_REFUSAL_PATTERN = re.compile(r'content.?filter', re.IGNORECASE)
# The model does not take the reasoning effort passed (refused before any
# model call): every call with this setting would fail the same way
_EFFORT_REJECTED_PATTERN = re.compile(
    r'Reasoning effort ["\'][^"\']*["\'] is not supported for model'
    r'|does not support reasoning effort configuration', re.IGNORECASE)
EFFORT_REJECTED_MESSAGE = 'Copilot 不接受此模型的推理強度設定，請改選推理強度或模型'

# What looks like an e-mail address (an account name) in kept error text
_EMAIL_PATTERN = re.compile(r'[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+')


def redact(text: str) -> str:
    """`text` with every e-mail-like string replaced by <redacted>."""
    return _EMAIL_PATTERN.sub('<redacted>', text)
