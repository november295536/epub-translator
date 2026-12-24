#!/usr/bin/env python3
"""Check of the Claude provider (`claude_sdk.ClaudeSDK`) with the real SDK.

Makes REAL model calls (15, small; they count against the Claude account's
usage); run it only on purpose. Every prompt is invented, the image is the
one of pdf_image_check.py. All calls go through the product's own backend;
the script only watches the messages of the SDK's stream.

Steps:
  1. an unknown model is a BackendUnavailableError and its error text is no
     reply;
  2. every model reads the image, with its highest effort level; the model
     version that answered is printed;
  3. every effort level on --model;
  4. three calls at the same time, answered in Chinese, overlapping;
  5. a long reply cancelled while its process runs and one that times out:
     each returns within 1 s with its error, and its process ends;
  6. a call still running at the exit of the program: the exit hook ends it;
  7. no process of the script and no session folder of its working directory
     (a new temporary directory) is left in the Claude configuration.
Printed per call: seconds, tokens, the model that answered. No reply text,
no account data; it writes no file.

Usage:
    python3 scripts/verify/claude_sdk_check.py [--model haiku]

Exit code: 0 when every check passed, 1 otherwise; 2 for invalid options.
"""

from __future__ import annotations

import argparse
import glob
import os
import re
import subprocess
import sys
import tempfile
import threading
import time

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
sys.path.insert(0, ROOT)

from scripts.verify.pdf_image_check import PROMPT, classify, text_png  # noqa: E402
from src.llm import (  # noqa: E402
    BackendUnavailableError, CallTimeoutError, CancelledError, Image, LLMRequest, Message,
)
from src.llm import claude_sdk  # noqa: E402

SENTENCES = ['The red kite flew over the quiet field.',
             'A small boat waited at the end of the pier.',
             'Snow covered the narrow mountain road.']
LONG = ('Write a 1500-word story in Traditional Chinese about a lighthouse keeper who '
        'paints every door of the village blue.')
HAN = re.compile(r'[一-鿿]')
CALL_TIMEOUT = 180
# The SDK lets a stopped process exit by itself for 5 s, then ends it
SETTLE_SECONDS = claude_sdk.EXIT_WAIT_SECONDS

TIMEOUT_SECONDS = 4  # of the call that times out (its model call has started by then)
# The waits into a model call (tests replace it)
_pause = time.sleep

failed: list = []
answered: list = []  # the models that answered, in the order of the messages


def check(name: str, ok: bool, detail='') -> None:
    print(f'  {"ok  " if ok else "FAIL"} {name}{f"  {detail}" if detail != "" else ""}', flush=True)
    if not ok:
        failed.append(name)


def watch() -> None:
    """Note the model of every answering assistant message."""
    real = claude_sdk._query

    async def watched(prompt, options):
        async for message in real(prompt, options):
            if type(message).__name__ == 'AssistantMessage' and not message.error:
                answered.append(message.model)
            yield message

    claude_sdk._query = watched


def children() -> list:
    """The processes this script started (the SDK's `claude`)."""
    out = subprocess.run(['pgrep', '-P', str(os.getpid()), '-f', 'claude'], capture_output=True).stdout
    return [int(p) for p in out.split()]


def until(condition, seconds: float) -> bool:
    end = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > end:
            return False
        time.sleep(0.05)
    return True


def session_folders(workdir: str) -> list:
    """Session folders of `workdir` in the Claude configuration (named by its path)."""
    config = os.environ.get('CLAUDE_CONFIG_DIR') or os.path.expanduser('~/.claude')
    tag = re.sub(r'[^A-Za-z0-9]', '-', os.path.basename(workdir))
    return glob.glob(os.path.join(glob.escape(config), 'projects', f'*{tag}*'))


def call(label: str, prompt: str, model: str, *, effort=None, images=(), timeout=CALL_TIMEOUT,
         cancel=None) -> dict:
    request = LLMRequest(system='', messages=[Message('user', prompt)], model=model, timeout=timeout,
                         effort=effort, images=list(images))
    start = time.monotonic()
    response = error = None
    try:
        response = claude_sdk.ClaudeSDK().complete(request, cancel or threading.Event())
    except Exception as e:  # noqa: BLE001 - named, never printed in full
        error = e
    end = time.monotonic()
    usage = response.usage if response else None
    print(f'  {label:<18} {type(error).__name__ if error else "reply":<24} {end - start:6.1f} s  '
          f'in {usage.input_tokens if usage else "-":>6}  out {usage.output_tokens if usage else "-":>6}',
          flush=True)
    return {'text': response.text if response else '', 'error': error, 'usage': usage,
            'start': start, 'end': end}


def main(argv=None) -> int:
    models = {m.alias: m for m in claude_sdk.MODELS}
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--model', choices=list(models), default='haiku',
                        help='model of every step but the images (default %(default)s)')
    args = parser.parse_args(argv)
    failed.clear()
    watch()
    # Its own working directory, so that a session folder is told apart
    tempfile.tempdir = workdir = tempfile.mkdtemp(prefix='claude-sdk-check-')

    print('1. unknown model')
    result = call('unknown model', 'Say OK.', 'no-such-model-check')
    check('BackendUnavailableError', type(result['error']) is BackendUnavailableError)

    print('2. the image, on every model')
    image = Image(text_png(), 'image/png')
    for alias, model in models.items():
        n = len(answered)
        result = call(f'{alias} {model.efforts[-1]}', PROMPT, alias, effort=model.efforts[-1], images=[image])
        check(f'{alias} read the image', classify(result['text']) in ('correct', 'misread'),
              f'{classify(result["text"])}, answered by {", ".join(sorted(set(answered[n:]))) or "-"}')
        check(f'{alias} reports usage', result['usage'] is not None)

    print(f'3. effort levels on {args.model}')
    for level in models[args.model].efforts:
        result = call(f'effort {level}', f'Translate to Traditional Chinese: {SENTENCES[0]}', args.model,
                      effort=level)
        check(f'effort {level}', bool(HAN.search(result['text'])))

    print('4. three calls at the same time')
    results = [None] * len(SENTENCES)

    def one(i):
        results[i] = call(f'concurrent {i}', f'Translate to Traditional Chinese: {SENTENCES[i]}', args.model)

    threads = [threading.Thread(target=one, args=(i,)) for i in range(len(SENTENCES))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    check('all answered in Chinese', all(HAN.search(r['text']) for r in results))
    check('they overlapped', max(r['start'] for r in results) < min(r['end'] for r in results))

    print('5. cancel and timeout')
    cancel, cancelled_at = threading.Event(), []

    def canceller():
        until(children, 30)
        _pause(3)  # into the model call
        cancelled_at.append(time.monotonic())
        cancel.set()

    threading.Thread(target=canceller).start()
    result = call('cancelled', LONG, args.model, cancel=cancel)
    check('CancelledError', isinstance(result['error'], CancelledError))
    check('returned within 1 s', bool(cancelled_at) and result['end'] - cancelled_at[0] < 1)
    check('its process ended', until(lambda: not children(), SETTLE_SECONDS),
          f'{time.monotonic() - result["end"]:.1f} s later')
    result = call('timed out', LONG, args.model, timeout=TIMEOUT_SECONDS)
    check('CallTimeoutError', isinstance(result['error'], CallTimeoutError))
    check('returned within 1 s of the timeout', result['end'] - result['start'] < TIMEOUT_SECONDS + 1)
    check('its process ended', until(lambda: not children(), SETTLE_SECONDS),
          f'{time.monotonic() - result["end"]:.1f} s later')

    print('6. a call running at exit')
    running = threading.Thread(target=call, args=('at exit', LONG, args.model))
    running.start()
    check('its process runs', until(children, 30))
    _pause(2)
    start = time.monotonic()
    claude_sdk._runner.close()
    running.join()
    check('the exit hook ended it', not children(), f'{time.monotonic() - start:.1f} s')

    print('7. what is left')
    check('no process', not children())
    check('no session folder', not session_folders(workdir))
    left = os.listdir(workdir)
    check('nothing written to the working directory', not left, len(left))
    if not left:
        os.rmdir(workdir)

    print('PASS' if not failed else f'FAIL: {", ".join(failed)}')
    return 0 if not failed else 1


if __name__ == '__main__':
    sys.exit(main())
