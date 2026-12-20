#!/usr/bin/env python3
"""Image input check: which Copilot models take an image through copilot-sdk?

Makes REAL model calls (one per model; they count against the Copilot
quota); run it only on purpose. The image is generated here (invented
content, no book page): a PNG of the text EXPECTED in a hand-made 5x7 pixel
font, dark blue on white. For every model of `copilot_cli.MODELS` (or
--models) one call goes through the product's own backend
(`CopilotSDK().complete`, so its session options, attachments, abort and
delete) with the image and a prompt asking what text it shows. Every model
is called, also those whose ModelInfo says it takes no images (the
backend's refusal is lifted for the measurement only).

Classified per model:
  - `correct`: the reply contains the number and the word of EXPECTED;
  - `misread`: it contains one of them or the number's first two digits
    (the image was seen; small pixel text is read wrongly now and then: a
    model that misreads still takes images);
  - `ignored`: a reply without any of them (the image was not seen; such a
    model does NOT count as taking images);
  - `error`: the call raised (its class, and the end of its message,
    which the backend has already redacted).

Before and after the calls it counts the folders in
`~/.copilot/session-state/` and reports how many new ones are left (each
session should be deleted; another Copilot program running at the same time
can add folders too). It prints the Copilot CLI version (`copilot
--version`), a table (model, result, seconds, input tokens, error) and
nothing of the account; replies are not printed (only whether they match).
It writes no file.

Usage:
    python3 scripts/verify/pdf_image_check.py [--models claude-sonnet-5.5 ...] [--timeout 120]

Exit code: 0 when every call was made and classified and no session folder
was left, 1 otherwise; 2 for invalid options.
"""

from __future__ import annotations

import argparse
import dataclasses
import os
import struct
import sys
import tempfile
import threading
import time
import zlib

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
sys.path.insert(0, ROOT)

from src.llm import Image, LLMRequest, Message  # noqa: E402
from src.llm import copilot_cli, copilot_sdk  # noqa: E402
from src.llm.cli import run_process  # noqa: E402

EXPECTED = 'BLUE 7419'
PROMPT = 'What text is shown in the attached image? Answer with that text only.'
SESSION_STATE = os.path.expanduser('~/.copilot/session-state')

# 5x7 glyphs of the characters of EXPECTED, one string per row
GLYPHS = {
    'B': ('11110', '10001', '10001', '11110', '10001', '10001', '11110'),
    'L': ('10000', '10000', '10000', '10000', '10000', '10000', '11111'),
    'U': ('10001', '10001', '10001', '10001', '10001', '10001', '01110'),
    'E': ('11111', '10000', '10000', '11110', '10000', '10000', '11111'),
    '7': ('11111', '00001', '00010', '00100', '01000', '01000', '01000'),
    '4': ('00010', '00110', '01010', '10010', '11111', '00010', '00010'),
    '1': ('00100', '01100', '00100', '00100', '00100', '00100', '01110'),
    '9': ('01110', '10001', '10001', '01111', '00001', '00010', '01100'),
    ' ': ('00000',) * 7,
}
INK, PAPER = b'\x10\x30\xa0', b'\xff\xff\xff'


def text_png(text: str = EXPECTED, scale: int = 8, margin: int = 2) -> bytes:
    """A PNG (RGB, 8 bit) of `text` in GLYPHS, each font pixel `scale`
    pixels, `margin` font pixels of paper around it."""
    glyph_rows = [margin * '0' + ''.join(GLYPHS[c][row] + '0' for c in text) + margin * '0'
                  for row in range(7)]
    width = len(glyph_rows[0])
    rows = ['0' * width] * margin + glyph_rows + ['0' * width] * margin
    raw = b''.join(
        b'\x00' + b''.join((INK if bit == '1' else PAPER) * scale for bit in row)
        for row in rows for _ in range(scale))

    def chunk(kind: bytes, data: bytes) -> bytes:
        return (struct.pack('>I', len(data)) + kind + data
                + struct.pack('>I', zlib.crc32(kind + data) & 0xffffffff))

    header = struct.pack('>IIBBBBB', width * scale, len(rows) * scale, 8, 2, 0, 0, 0)
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', header)
            + chunk(b'IDAT', zlib.compress(raw, 9)) + chunk(b'IEND', b''))


def classify(reply: str) -> str:
    """`correct` when the reply names both parts of EXPECTED; `misread` when
    it names one of them, or the number's first two digits (the image was
    seen, read wrongly); else `ignored`."""
    word, number = EXPECTED.split()
    if word in reply.upper() and number in reply:
        return 'correct'
    if word in reply.upper() or number[:2] in reply:
        return 'misread'
    return 'ignored'


def session_folders() -> set:
    try:
        return set(os.listdir(SESSION_STATE))
    except OSError:
        return set()


def copilot_version() -> str:
    try:
        result = run_process(['copilot', '--version'], timeout=30, cwd=tempfile.gettempdir(),
                             env=dict(os.environ))
    except Exception as e:  # noqa: BLE001 - reported, the check goes on
        return f'unknown ({type(e).__name__})'
    lines = result.stdout.strip().splitlines()
    return lines[0] if lines else f'unknown (exit {result.returncode})'


def measure(model: str, image: Image, timeout: float) -> dict:
    """One call of `model` with the image; its classification."""
    request = LLMRequest(system='', messages=[Message('user', PROMPT)], model=model,
                         timeout=timeout, images=[image])
    started = time.monotonic()
    try:
        response = copilot_sdk.CopilotSDK().complete(request, threading.Event())
    except Exception as e:  # noqa: BLE001 - every error is a result here
        return {'model': model, 'result': 'error', 'seconds': time.monotonic() - started,
                'tokens_in': None, 'error': f'{type(e).__name__}: …{str(e)[-80:]}'}
    return {'model': model, 'result': classify(response.text),
            'seconds': time.monotonic() - started,
            'tokens_in': response.usage.input_tokens if response.usage else None, 'error': ''}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    aliases = [m.alias for m in copilot_cli.MODELS]
    parser.add_argument('--models', nargs='+', choices=aliases, default=aliases)
    parser.add_argument('--timeout', type=int, default=120)
    args = parser.parse_args(argv)

    print(f'Copilot CLI: {copilot_version()}')
    image = Image(text_png(), 'image/png')
    print(f'image: {len(image.data)} bytes, text {EXPECTED!r}')
    before = session_folders()
    # Measure every model, also those recorded as not taking images
    recorded = copilot_sdk.MODELS
    copilot_sdk.MODELS = [dataclasses.replace(m, images=True) for m in recorded]
    try:
        results = [measure(model, image, args.timeout) for model in args.models]
    finally:
        copilot_sdk.MODELS = recorded
    left = len(session_folders() - before)

    print(f'\n{"model":<20} {"result":<13} {"seconds":>8} {"tokens in":>10}  error')
    for r in results:
        tokens = '-' if r['tokens_in'] is None else str(r['tokens_in'])
        print(f'{r["model"]:<20} {r["result"]:<13} {r["seconds"]:8.1f} {tokens:>10}  {r["error"]}')
    print(f'\nsession folders: {len(before)} before, {left} new left after')
    return 0 if results and not left else 1


if __name__ == '__main__':
    sys.exit(main())
