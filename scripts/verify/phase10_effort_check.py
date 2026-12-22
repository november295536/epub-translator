#!/usr/bin/env python3
"""Phase 10 measurement: does the project's reasoning effort reach the Claude CLI?

Makes REAL calls (they count against the Claude quota). For one
model it translates one invented paragraph (no book text; an
idiom, a pun and an ambiguous "he" make the model think) once per level
given, through the product's own command construction
(`build_command` of the Claude backend, with an LLMRequest carrying the level, as
TranslationEngine builds it), the product's environment and working
directory (the system temp dir), stdin empty, killed after --timeout
seconds. The prompt is the translator's real text prompt around that
paragraph.

The command is the product's with `--output-format json` added at the end,
so the CLI reports its usage (the product reads plain text). Per call it
prints: level, wall time (seconds, the whole process), input tokens (input
+ cache creation + cache read), output tokens and the reasoning tokens
inside them. Nothing else of the output is printed (no reply text, no
account data); the script writes no file. Copilot's check is
phase12_sdk_check.

A level the model does not accept is refused before any call (exit 2), as
the product refuses it.

Usage:
    python3 scripts/verify/phase10_effort_check.py --model opus
        [--levels low high] [--timeout 180]

Exit code: 0 when every call succeeded (no error by the backend's own
classification, a non-empty reply), 1 otherwise; 2 for invalid options.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
sys.path.insert(0, ROOT)

from src.core import validation  # noqa: E402
from src.core.project import DEFAULT_TIMEOUT, effort_levels  # noqa: E402
from src.core.segmenter import SegmentType  # noqa: E402
from src.core.translator import TranslationEngine  # noqa: E402
from src.llm import LLMRequest, Message  # noqa: E402
from src.llm.claude_cli import ClaudeCLI  # noqa: E402
from src.llm.cli import run_process  # noqa: E402
from src.llm.fake import FakeBackend  # noqa: E402

# Invented: no book text
PARAGRAPH = (
    'When Priya told her uncle that the new ferry service was "making waves", he assumed she '
    'meant the wake it left in the harbour. She did not. The operator, a former lighthouse '
    'keeper named Tomas, had added two routes in a single summer, and by six each morning the '
    'queue for the first boat stretched past the fish market. Priya\'s uncle rode it with his '
    'neighbour Ines, who had insisted that the crossing was a waste of a good morning until '
    'the dolphins appeared beside the bow; after that she said nothing at all. Later Tomas '
    'asked him what he thought, and he said it beat walking on water, which made Tomas laugh '
    'so hard he nearly dropped the mooring line. Nobody was sure whether he was joking. Priya, '
    'for her part, said the whole thing had been plain sailing.')


def prompt_text() -> str:
    engine = TranslationEngine(backend=FakeBackend())
    return engine._build_prompt('', SegmentType.TEXT,
                                html=validation.protect(f'<p>{PARAGRAPH}</p>').html)


def command(backend, prompt: str, model: str, level: str) -> list:
    """The product's command for this level (plus JSON output)."""
    request = LLMRequest(system='', messages=[Message('user', prompt)], model=model,
                         timeout=0, effort=level)
    return backend.build_command(prompt, request) + ['--output-format', 'json']


def claude_values(stdout: str) -> dict:
    """Reply and tokens of Claude Code's JSON result."""
    result = json.loads(stdout)
    usage = result['usage']
    return {
        'reply': result.get('result') or '',
        'in': (usage['input_tokens'] + usage.get('cache_creation_input_tokens', 0)
               + usage.get('cache_read_input_tokens', 0)),
        'out': usage['output_tokens'],
        'reasoning': (usage.get('output_tokens_details') or {}).get('thinking_tokens', 0),
        'error': 'error result' if result.get('is_error') else None,
    }


def one_call(backend, prompt: str, model: str, level: str, timeout: float) -> dict:
    start = time.monotonic()
    try:
        result = run_process(command(backend, prompt, model, level), timeout=timeout,
                             cwd=backend.working_directory(), env=backend.environment())
    except Exception as e:  # noqa: BLE001 - a failed call is counted, never printed in full
        return {'level': level, 'ok': False, 'error': type(e).__name__,
                'wall': time.monotonic() - start}
    wall = time.monotonic() - start
    error = backend.classify_error(result, prompt)
    if error is not None:
        return {'level': level, 'ok': False, 'error': type(error).__name__, 'wall': wall}
    try:
        values = claude_values(result.stdout)
    except (ValueError, KeyError, TypeError, IndexError, AttributeError):
        return {'level': level, 'ok': False, 'error': 'unreadable output', 'wall': wall}
    ok = values['error'] is None and bool(values['reply'].strip())
    return {'level': level, 'ok': ok, 'wall': wall, **values,
            'error': values['error'] or ('' if ok else 'empty reply')}


def line(model: str, call: dict) -> str:
    if 'in' not in call:
        return (f'{model:<8} {call["level"]:<7} FAIL {call["error"]} '
                f'after {call["wall"]:.1f} s')
    verdict = 'ok' if call['ok'] else f'FAIL {call["error"]}'
    return (f'{model:<8} {call["level"]:<7} wall {call["wall"]:7.2f} s  in {call["in"]:6d}  out {call["out"]:6d}  '
            f'reasoning {call["reasoning"]:6d}  {verdict}')


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--model', required=True, help="One of Claude's models")
    parser.add_argument('--levels', nargs='+', default=['low', 'high'], metavar='LEVEL',
                        help='Levels to call with, in order (default: low high)')
    parser.add_argument('--timeout', type=float, default=DEFAULT_TIMEOUT,
                        help=f'Seconds per call (default {DEFAULT_TIMEOUT}, the product default)')
    args = parser.parse_args(argv)
    accepted = effort_levels(ClaudeCLI.name, args.model)
    refused = [level for level in args.levels if level not in accepted]
    if refused:
        parser.error(f'{args.model} does not take {", ".join(refused)}; '
                     f'it takes: {", ".join(accepted) or "none"}')
    backend = ClaudeCLI()
    prompt = prompt_text()
    print(f'{args.model}  levels {" ".join(args.levels)}  timeout {args.timeout:g} s  '
          f'prompt {len(prompt)} characters (invented paragraph)')
    calls = []
    for level in args.levels:
        call = one_call(backend, prompt, args.model, level, args.timeout)
        calls.append(call)
        print(line(args.model, call), flush=True)
    return 0 if calls and all(c['ok'] for c in calls) else 1


if __name__ == '__main__':
    sys.exit(main())
