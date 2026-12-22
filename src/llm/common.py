"""What the providers' backends share: the system prompt, how a request is
sent as one prompt, the images they take and the text of their errors."""

from __future__ import annotations

import re

from src.llm.base import LLMRequest

# How often a running call is checked for cancellation (latency only: each
# wait is also bounded by the deadline)
POLL_SECONDS = 0.1

# Characters of a provider's error text quoted in an error message
ERROR_CHARS = 500

# Replaces the provider's own (coding agent) system prompt
SYSTEM_PROMPT = '你是一位專業的英文翻譯。'

# The image types sent, by the file extension of a display name, and the
# size of one image at most
IMAGE_TYPES = {'image/png': 'png', 'image/jpeg': 'jpeg'}
IMAGE_MAX_BYTES = 10 * 1024 * 1024
IMAGES_REFUSED_MESSAGE = '此模型不接受圖片輸入（或未經測試），請改選模型'

# What looks like an e-mail address (an account name) in kept error text
_EMAIL_PATTERN = re.compile(r'[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+')


def redact(text: str) -> str:
    """`text` with every e-mail-like string replaced by <redacted>."""
    return _EMAIL_PATTERN.sub('<redacted>', text)


def flatten_prompt(request: LLMRequest) -> str:
    """One prompt for a program that takes neither a separate system prompt
    nor several turns. A single message with no system prompt is passed
    through unchanged."""
    parts = [request.system] if request.system else []
    if len(request.messages) == 1:
        parts.append(request.messages[0].content)
    else:
        parts.extend(f'[{m.role}]\n{m.content}' for m in request.messages)
    return '\n\n'.join(parts)


def image_type(image) -> str:
    """The image's MIME type, normalised (no parameters, lower case);
    ValueError (a caller's mistake: no call could take it) for an empty
    image, one over IMAGE_MAX_BYTES or a type outside IMAGE_TYPES."""
    mime = image.mime_type.split(';')[0].strip().lower()
    if not image.data or len(image.data) > IMAGE_MAX_BYTES or mime not in IMAGE_TYPES:
        raise ValueError(f'not an image this backend sends: {len(image.data)} bytes of '
                         f'{image.mime_type!r} (PNG or JPEG, 1 byte to {IMAGE_MAX_BYTES} bytes)')
    return mime
