#!/usr/bin/env python3
"""Image input check: which Copilot models take an image through the Copilot SDK?

Makes REAL model calls (one per model; they count against the Copilot
quota); run it only on purpose. The image is generated here (invented
content, no book page): a PNG of the text EXPECTED in a hand-made 5x7 pixel
font, dark blue on white. For every model of `copilot_models.MODELS` (or
--models) one call goes through the product's own backend
(`CopilotSDK().complete`, so its session options, attachments, abort and
delete) with the image and a prompt asking what text it shows. Every model
is called, also those whose ModelInfo says it takes no images (the
backend's refusal is lifted for the measurement only).

Classified per model (the reply's whitespace normalised, digits separated
by spaces joined, tokens matched whole):
  - `correct`: the reply has the word and the number of EXPECTED;
  - `misread`: it has the word, or a number starting with the number's first
    two digits (the image was seen; small pixel text is read wrongly now and
    then: a model that misreads still takes images);
  - `ignored`: a reply without any of them (the image was not seen; such a
    model does NOT count as taking images);
  - `error` with reason `no_reply`: an empty reply;
  - `error`: the call raised: its class and a reason from a closed set
    (`model_unavailable`, `auth`, `other`; never the message, which can
    hold paths).

Before and after the calls (after the SDK client is stopped, as at
interpreter exit, so a late delete is not counted) it counts the folders in
`~/.copilot/session-state/` and reports how many new ones are left (each
session should be deleted; another Copilot program running at the same time
can add folders too; a folder that cannot be read fails the check). It
prints the Copilot CLI version (the version number of `copilot --version`'s
first line when it exits 0 and looks like a version, else its exit code), a
table (model, result, seconds, input tokens, what ModelInfo.images records,
error), a line per mismatch with ModelInfo.images (a model recorded with
images that did not read the image, or one recorded without that did) and
nothing of the account; replies are not printed (only whether they match).
It writes no file.

Usage:
    python3 scripts/verify/pdf_image_check.py [--models claude-sonnet-5.5 ...] [--timeout 120]

Exit code: 0 when at least one model read the image (correct or misread),
every error is `model_unavailable`, every result agrees with
ModelInfo.images and no session folder was left; 1 otherwise (e.g. a run
that fails on login, an empty reply, a model whose record is out of date);
2 for invalid options (--timeout below 30 seconds or not an integer).
"""

from __future__ import annotations

import argparse
import dataclasses
import os
import re
import struct
import subprocess
import sys
import tempfile
import threading
import time
import zlib

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
sys.path.insert(0, ROOT)

from src.llm import AuthError, BackendUnavailableError, Image, LLMRequest, Message  # noqa: E402
from src.llm import copilot_models, copilot_sdk  # noqa: E402

# Only for `copilot --version` (tests replace it)
run_process = subprocess.run

EXPECTED = 'BLUE 7419'
PROMPT = 'What text is shown in the attached image? Answer with that text only.'
SESSION_STATE = os.path.expanduser('~/.copilot/session-state')
# What `copilot --version` prints first, e.g. "GitHub Copilot CLI 1.0.128."
VERSION = re.compile(r'[A-Za-z ]{0,40}(\d+\.\d+\.\d+)\.?')
MIN_TIMEOUT = 30
# The results of a model that saw the image
SEEN = ('correct', 'misread')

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


def tokens(reply: str) -> list:
    """The reply's words and numbers (letters and digits apart: BLUE7419 is
    BLUE and 7419), upper case; single digits separated by single spaces
    within one line (`7 4 1 9`) form one number."""
    lines = [re.sub(r'\b\d(?: \d\b)+', lambda m: m.group().replace(' ', ''), line)
             for line in reply.upper().splitlines()]
    return re.findall(r'[A-Z]+|[0-9]+', ' '.join(lines))


def classify(reply: str) -> str:
    """`correct` when the reply has both tokens of EXPECTED (whole tokens:
    74190 is not 7419); `misread` when it has the word, or a number that
    starts with the number's first two digits (the image was seen, read
    wrongly); else `ignored`."""
    word, number = EXPECTED.split()
    found = tokens(reply)
    if word in found and number in found:
        return 'correct'
    if word in found or any(t.isdigit() and t.startswith(number[:2]) for t in found):
        return 'misread'
    return 'ignored'


def reason(error: Exception) -> str:
    """Why a call failed, from a closed set (never the message itself, which
    can hold paths): `model_unavailable` (the model is not offered to the
    account), `auth`, else `other`."""
    if isinstance(error, BackendUnavailableError) and \
            copilot_models._UNAVAILABLE_PATTERN.search(str(error)):
        return 'model_unavailable'
    if isinstance(error, AuthError):
        return 'auth'
    return 'other'


def session_folders() -> set | None:
    """The folder names in SESSION_STATE (none when it does not exist);
    None when it cannot be read (the check then fails)."""
    try:
        return set(os.listdir(SESSION_STATE))
    except FileNotFoundError:
        return set()
    except OSError:
        return None


def copilot_version() -> str:
    try:
        result = run_process(['copilot', '--version'], capture_output=True, text=True, timeout=30,
                             cwd=tempfile.gettempdir())
    except Exception as e:  # noqa: BLE001 - reported, the check goes on
        return f'unknown ({type(e).__name__})'
    lines = result.stdout.strip().splitlines()
    found = VERSION.fullmatch(lines[0].strip()) if result.returncode == 0 and lines else None
    return found.group(1) if found else f'unknown (exit {result.returncode})'


def timeout_seconds(text: str) -> int:
    """--timeout: an integer of at least MIN_TIMEOUT seconds."""
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f'not an integer: {text!r}')
    if value < MIN_TIMEOUT:
        raise argparse.ArgumentTypeError(f'at least {MIN_TIMEOUT} seconds')
    return value


def measure(model: str, image: Image, timeout: float) -> dict:
    """One call of `model` with the image; its classification."""
    request = LLMRequest(system='', messages=[Message('user', PROMPT)], model=model,
                         timeout=timeout, images=[image])
    started = time.monotonic()
    try:
        response = copilot_sdk.CopilotSDK().complete(request, threading.Event())
    except Exception as e:  # noqa: BLE001 - every error is a result here
        return {'model': model, 'result': 'error', 'seconds': time.monotonic() - started,
                'tokens_in': None, 'error': f'{type(e).__name__} ({reason(e)})',
                'reason': reason(e)}
    if not response.text.strip():
        return {'model': model, 'result': 'error', 'seconds': time.monotonic() - started,
                'tokens_in': response.usage.input_tokens if response.usage else None,
                'error': 'empty reply (no_reply)', 'reason': 'no_reply'}
    return {'model': model, 'result': classify(response.text),
            'seconds': time.monotonic() - started,
            'tokens_in': response.usage.input_tokens if response.usage else None, 'error': '',
            'reason': None}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    aliases = [m.alias for m in copilot_models.MODELS]
    parser.add_argument('--models', nargs='+', choices=aliases, default=aliases)
    parser.add_argument('--timeout', type=timeout_seconds, default=120)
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
    # As at interpreter exit: the turns still running abort and delete their
    # sessions first, so a late delete is not counted as left
    copilot_sdk._runtime.close()
    after = session_folders()
    left = None if before is None or after is None else len(after - before)

    takes = {m.alias: m.images for m in recorded}
    print(f'\n{"model":<20} {"result":<13} {"seconds":>8} {"tokens in":>10}  {"recorded":<9} error')
    for r in results:
        used = '-' if r['tokens_in'] is None else str(r['tokens_in'])
        mark = 'images' if takes[r['model']] else 'no images'
        print(f'{r["model"]:<20} {r["result"]:<13} {r["seconds"]:8.1f} {used:>10}  {mark:<9} '
              f'{r["error"]}'.rstrip())
    # A model recorded as taking images must read the image, one recorded
    # without must not: either way ModelInfo.images is out of date
    mismatched = [r['model'] for r in results if (r['result'] in SEEN) != takes[r['model']]]
    for model in mismatched:
        print(f'mismatch with ModelInfo.images: {model} (recorded {takes[model]})')
    if left is None:
        print('\nsession folders: the folder could not be read')
    else:
        print(f'\nsession folders: {len(before)} before, {left} new left after')
    seen = any(r['result'] in SEEN for r in results)
    other = [r for r in results if r['result'] == 'error' and r['reason'] != 'model_unavailable']
    return 0 if seen and not other and not mismatched and left == 0 else 1


if __name__ == '__main__':
    sys.exit(main())
