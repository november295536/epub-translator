"""Model calls of the conversion (plan/05-pdf2epub.md section 5): every call
goes through `Caller.call`, which records it (event record and the page's
call list), retries transient errors with backoff within its tries, waits
out a rate limit for all workers, and stops the run on an expired login or
an unavailable backend."""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import Callable

from src.core.events import RunEvents, _generation, error_outcome
from src.core.runcontrol import resume_delay
from src.llm import (
    AuthError, BackendUnavailableError, CancelledError, Image, LLMError, LLMRequest, Message, RateLimitError,
)

logger = logging.getLogger(__name__)

# Waits before the 2nd, 3rd ... try after a transient error (seconds)
BACKOFF_SECONDS = (5, 15, 45)


class RunStopped(Exception):
    """A run-level error (expired login, backend unavailable): the run stops;
    pages already written are kept."""

    def __init__(self, error: LLMError):
        super().__init__(str(error))
        self.error = error


class PdfEvents(RunEvents):
    """The conversion's event record: `events.jsonl` in the work directory,
    source `pdf`."""

    def __init__(self, events_file: str):
        super().__init__(project_dir=events_file, source='pdf')
        self.path = events_file
        self.generation = _generation(events_file)


@dataclass
class Reply:
    value: object
    text: str
    problem: str | None = None    # set only with retry_unusable=False


class Caller:
    """`backends`: the backend of a provider's name (each role of a page has
    its own provider)."""

    def __init__(self, backends: Callable[[str], object], events: PdfEvents | None, timeout: float, cancel: threading.Event,
                 notify: Callable[[str], None] | None = None,
                 observe: Callable[[str, dict], None] = lambda _event, _data: None):
        self.backends = backends
        self.events = events
        self.timeout = timeout
        self.cancel = cancel
        self.notify = notify or (lambda _msg: None)
        self.observe = observe
        self._lock = threading.Lock()
        self._pause_until = 0.0
        self.stop_error: LLMError | None = None

    def _wait_rate_limit(self) -> None:
        while True:
            with self._lock:
                remaining = self._pause_until - time.monotonic()
            if remaining <= 0:
                return
            if self.cancel.wait(min(remaining, 1.0)):
                raise CancelledError('cancelled')

    def check_stop(self) -> None:
        if self.stop_error is not None:
            raise RunStopped(self.stop_error)
        if self.cancel.is_set():
            raise CancelledError('cancelled')

    def call(self, *, kind: str, segment: str | None, provider: str, model: str,
             effort: str | None, messages: list[Message], images: list[Image], log: list,
             parse: Callable[[str], tuple[object, str | None]], tries: int = 2,
             retry_unusable: bool = True) -> Reply | None:
        """Call the model until `parse(reply)` gives (value, None) or `tries`
        tries are used (a rate limit does not use one). `parse` returns
        (value, issue code) where a code means the reply was unusable; with
        `retry_unusable` False such a reply is returned (its `problem` set)
        for the caller to retry with feedback. Returns None when out of
        tries. Raises RunStopped, CancelledError."""
        used = 0
        while used < tries:
            self.check_stop()
            self._wait_rate_limit()
            self.check_stop()
            request = LLMRequest(system='', messages=list(messages), model=model, timeout=self.timeout,
                                 effort=effort, images=list(images))
            started = time.monotonic()
            entry = {'kind': kind, 'provider': provider, 'model': model}
            try:
                response = self.backends(provider).complete(request, self.cancel)
            except RateLimitError as e:
                delay = resume_delay(e)
                with self._lock:
                    self._pause_until = max(self._pause_until, time.monotonic() + delay)
                self._record(kind, segment, provider, model, effort, started, log, entry, request, error=e)
                self.notify(f'用量上限：{delay:.0f} 秒後繼續')
                self.observe('rate_limit', {'resume_in': delay})
                continue
            except (AuthError, BackendUnavailableError) as e:
                self._record(kind, segment, provider, model, effort, started, log, entry, request, error=e)
                with self._lock:
                    if self.stop_error is None:
                        self.stop_error = e
                # the other workers' calls and rate-limit waits end now
                self.cancel.set()
                raise RunStopped(e) from e
            except CancelledError as e:
                self._record(kind, segment, provider, model, effort, started, log, entry, request, error=e)
                raise
            except LLMError as e:
                used += 1
                self._record(kind, segment, provider, model, effort, started, log, entry, request, error=e)
                logger.warning('%s %s: %s (%s)', kind, segment or '', type(e).__name__, e)
                if used < tries and self.cancel.wait(BACKOFF_SECONDS[min(used - 1, len(BACKOFF_SECONDS) - 1)]):
                    raise CancelledError('cancelled') from e
                continue
            used += 1
            if response.stop_reason != 'complete':
                self._record(kind, segment, provider, model, effort, started, log, entry, request, response=response,
                             outcome='truncated' if response.stop_reason == 'truncated' else 'refusal')
                continue
            value, problem = parse(response.text)
            self._record(kind, segment, provider, model, effort, started, log, entry, request, response=response,
                         outcome='rejected' if problem else 'accepted', issues=[problem] if problem else None)
            if problem is None or not retry_unusable:
                return Reply(value, response.text, problem)
        return None

    def _record(self, kind, segment, provider, model, effort, started, log, entry, request, *, response=None,
                error=None, outcome=None, issues=None) -> None:
        seconds = time.monotonic() - started
        usage = response.usage if response is not None else None
        outcome = outcome or error_outcome(error)
        entry.update(seconds=round(seconds, 1), outcome=outcome,
                     tokens_in=usage.input_tokens if usage else None,
                     tokens_out=usage.output_tokens if usage else None)
        log.append(entry)
        if self.events is not None:
            self.events.call(kind=kind, backend=provider, model=model, effort=effort, timeout=self.timeout,
                             seconds=seconds, outcome=outcome, segment=segment, attempt=len(log), usage=usage,
                             issues=issues, error=error,
                             chars_in=sum(len(m.content) for m in request.messages),
                             chars_out=len(response.text) if response is not None else None,
                             images=request.images)
