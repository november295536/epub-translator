"""Term extractor - uses the project's model provider to extract technical terms from text."""

from __future__ import annotations

import json
import logging
import threading
import time
from collections import Counter

import src.llm as llm
import src.core.events as events
from src.core.project import DEFAULT_TIMEOUT
from src.llm import (
    AuthError, BackendUnavailableError, LLMError, LLMRequest, Message, RateLimitError,
)

logger = logging.getLogger(__name__)


# The issue code of an extraction or consolidation reply that could not be
# read (not a JSON list) in the event record
UNUSABLE_REPLY = 'unusable_reply'


class ExtractionError(Exception):
    """Raised when term extraction stops on an error that every further
    batch would hit too (rate limit, expired login, backend unavailable).
    `terms` holds what the batches finished before it found."""

    def __init__(self, message: str, terms: list[dict] | None = None):
        super().__init__(message)
        self.terms = terms if terms is not None else []


EXTRACT_PROMPT = """你是一位專業的術語提取專家。請從以下英文文本中提取「需要統一翻譯」的核心術語。

提取標準（嚴格遵守）：
- 只提取需要全書統一翻譯、且一般譯者可能拿捏不定的詞
- 包含人名、地名、作品名、組織名、專業術語、慣用語等
- 不要提取常見詞彙或一般英文片語（如 at scale、case study、stakeholders 等）
- 不要提取同一術語的不同形態（如 trace/traces/tracing 只取一個原形）
- 不要提取上位詞與下位詞重複
- 目標數量：寧精勿濫，通常一本書 20-40 個核心術語就夠了

輸出要求：
1. 輸出 JSON 陣列格式
2. 每個術語包含 term（英文術語，用原形單數）、translation（繁體中文翻譯，使用台灣用語）、category（類別）
3. 類別可選：person, place, work, organization, term, expression, other
4. 直接輸出 JSON，不要加任何說明或 markdown 格式

範例輸出：
[{{"term": "The Quiet Ledger", "translation": "靜默帳本", "category": "work"}}, {{"term": "heuristics", "translation": "捷思法", "category": "term"}}]

文本：
{text}"""

MAX_CHARS_PER_BATCH = 5000


CONSOLIDATE_PROMPT = """你是一位專業的術語編輯。以下術語是從同一本書的不同段落分別提取的，每個術語都得到了不只一種翻譯建議（數字是該翻譯被提出的次數）。請為每個術語決定全書統一使用的一個翻譯（繁體中文，台灣用語）和一個類別。

輸出要求：
1. 輸出 JSON 陣列，每個術語一個物件，包含 term（照抄下列的 term）、translation、category
2. 類別可選：person, place, work, organization, term, expression, other
3. 直接輸出 JSON，不要加任何說明或 markdown 格式

術語與翻譯建議（每行一個 JSON 物件）：
{candidates}"""

# Upper bound of the candidate lines sent in one consolidating call
MAX_CHARS_PER_CONSOLIDATION = 8000


def _batches(segments: list[dict]) -> list[str]:
    """The texts of the extraction calls: the segments' texts, split into
    chunks of at most MAX_CHARS_PER_BATCH (_split_text) and packed into
    batches of at most that size, joined by a blank line."""
    batches = []
    current_batch: list[str] = []
    current_len = 0
    texts = (chunk for seg in segments
             for chunk in _split_text(seg.get('text', ''), MAX_CHARS_PER_BATCH))
    for text in texts:
        if current_len + len(text) > MAX_CHARS_PER_BATCH and current_batch:
            batches.append('\n\n'.join(current_batch))
            current_batch = []
            current_len = 0
        current_batch.append(text)
        current_len += len(text) + 2  # the '\n\n' separator counts too
    if current_batch:
        batches.append('\n\n'.join(current_batch))
    return batches


def _top_level_list(reply: str) -> list:
    """The entries of a consolidation reply: it must be one JSON list (a
    surrounding Markdown fence is removed). No array is searched for inside
    other text, so a cut-off object cannot pass for an answer (the extraction
    replies keep that recovery, _parse_response). Raises ValueError when it
    is not JSON or not a list (an unusable reply)."""
    text = reply.strip()
    if text.startswith('```'):
        text = '\n'.join(line for line in text.split('\n') if not line.strip().startswith('```'))
    data = json.loads(text)
    if not isinstance(data, list):
        raise ValueError('not a list')
    return [d for d in data if isinstance(d, dict) and 'term' in d and 'translation' in d]


def _text(value) -> str:
    """`value` stripped when it is text, else ''."""
    return value.strip() if isinstance(value, str) else ''


def _most_common(counter: Counter) -> str:
    """The most frequent key; the first counted on a tie; '' for none."""
    return max(counter, key=counter.get, default='')  # max keeps the first of equal ones


def _candidate_line(group: dict) -> str:
    return json.dumps({'term': group['term'], 'category': _most_common(group['categories']),
                       'translations': dict(group['translations'])}, ensure_ascii=False)


def _consolidation_batches(groups: list[dict]) -> list[list[dict]]:
    """`groups` in order, cut so that each part's candidate lines stay
    within MAX_CHARS_PER_CONSOLIDATION (a longer single line is a part)."""
    parts: list[list[dict]] = []
    for group in groups:
        length = len(_candidate_line(group)) + 1
        if parts and size + length <= MAX_CHARS_PER_CONSOLIDATION:
            parts[-1].append(group)
            size += length
        else:
            parts.append([group])
            size = length
    return parts


def _final(groups: dict, decided: dict) -> list[dict]:
    """One entry per group: the decided one, else the most frequent
    proposal; sorted by term."""
    terms = [decided.get(key) or {'term': g['term'],
                                  'translation': _most_common(g['translations']),
                                  'category': _most_common(g['categories'])}
             for key, g in groups.items()]
    return sorted(terms, key=lambda x: x['term'].lower())


def _split_text(text: str, limit: int) -> list[str]:
    """Split text into chunks of at most `limit` characters, without loss.

    ''.join(result) == text. Each chunk ends after the last whitespace
    before the limit when there is one, so words are not cut; a run of
    more than `limit` characters without whitespace is cut at the limit.
    """
    chunks = []
    start = 0
    while len(text) - start > limit:
        window = text[start:start + limit]
        cut = max(window.rfind(' '), window.rfind('\n'), window.rfind('\t')) + 1
        if cut <= 0:
            cut = limit
        chunks.append(text[start:start + cut])
        start += cut
    if start < len(text):
        chunks.append(text[start:])
    return chunks


class TermExtractor:
    """Extracts technical terms from text through an LLM backend."""

    def __init__(self, model: str = '', timeout: int = DEFAULT_TIMEOUT,
                 backend: llm.LLMBackend | None = None, effort: str | None = None,
                 events: events.RunEvents | None = None):
        self.events = events  # one record per call (None: none)
        self.timeout = timeout
        self.effort = effort  # passed with every call (None: none)
        self.backend = backend if backend is not None else llm.default_backend()
        self.model = model  # '' : no --model flag, the program's own default
        # The model the event record names: with none given, the backend's
        # default (as TranslationEngine uses), not an empty string
        self.recorded_model = model or self.backend.default_model
        self._pending = None  # the last reply's record, until parsed

    def _record(self, kind: str, started: float, outcome: str, **fields) -> None:
        if self.events is None:
            return
        try:
            self.events.call(kind=kind, backend=self.backend.name, model=self.recorded_model,
                             effort=self.effort, timeout=self.timeout,
                             seconds=time.monotonic() - started, outcome=outcome, **fields)
        except Exception:  # noqa: BLE001 - a record never stops an extraction
            logger.warning("無法記錄模型呼叫", exc_info=True)

    def _parsed(self, usable: bool, error: BaseException | None = None) -> None:
        """Record the last reply: accepted, or rejected with the issue code
        UNUSABLE_REPLY when it could not be read (truncated either way when
        cut off); `error`: reading it was interrupted (Ctrl-C), the outcome
        is the error's class."""
        pending, self._pending = self._pending, None
        if pending is None or self.events is None:
            return
        kind, seconds, fields = pending
        truncated = fields.pop('truncated')
        if error is not None:
            outcome = events.error_outcome(error)
        elif truncated:
            outcome = 'truncated'
        else:
            outcome = 'accepted' if usable else 'rejected'
        try:
            self.events.call(kind=kind, backend=self.backend.name, model=self.recorded_model,
                             effort=self.effort, timeout=self.timeout, seconds=seconds,
                             outcome=outcome,
                             issues=None if usable or error is not None else [UNUSABLE_REPLY],
                             error=error, **fields)
        except Exception:  # noqa: BLE001 - a record never stops an extraction
            logger.warning("無法記錄模型呼叫", exc_info=True)

    def _call(self, prompt: str, kind: str = 'extract') -> str | None:
        """The reply to one prompt; None when the call failed (logged).
        Raises ExtractionError on an error every further call would hit too.
        `kind` (extract, consolidate) names the call in the event record."""
        request = LLMRequest(system='', messages=[Message('user', prompt)],
                             model=self.model, timeout=self.timeout, effort=self.effort)
        started = time.monotonic()
        try:
            try:
                response = self.backend.complete(request, threading.Event())
            except BaseException as e:
                self._record(kind, started, events.error_outcome(e), error=e,
                             chars_in=len(prompt), images=request.images)
                raise
            # Recorded once its reply is parsed (_parsed)
            self._pending = (kind, time.monotonic() - started, {
                'usage': response.usage, 'chars_in': len(prompt),
                'chars_out': len(response.text), 'images': request.images,
                'truncated': response.stop_reason == 'truncated'})
            return response.text
        except (AuthError, RateLimitError, BackendUnavailableError) as e:
            # Every further call would fail the same way
            raise ExtractionError(str(e))
        except LLMError as e:
            logger.warning("Term extraction failed: %s", e)
            return None

    def extract_from_text(self, text: str) -> list[dict]:
        """Extract terms from a single text chunk.

        Returns list of dicts with 'term', 'translation', 'category' keys.
        """
        reply = self._call(EXTRACT_PROMPT.format(text=text[:MAX_CHARS_PER_BATCH]))
        if reply is None:
            return []
        try:
            terms = self._parse_reply(reply.strip())
        except Exception as e:
            logger.warning("Term extraction error: %s", e)
            terms = None
        except BaseException as e:  # Ctrl-C while the reply is read: the call was made
            self._parsed(False, error=e)
            raise
        self._parsed(terms is not None)
        return terms or []

    def extract_from_segments(self, segments: list[dict]) -> list[dict]:
        """Extract terms from multiple segments in batches, then consolidate.

        Every batch proposes terms; the proposals are grouped by term
        (case-insensitive). A term proposed with more than one translation
        is decided by one consolidating call (more than one only when the
        conflicts exceed MAX_CHARS_PER_CONSOLIDATION). A term the
        consolidation does not decide (no reply, an unusable reply, left
        out) keeps its most frequent proposal, the first proposed on a tie.

        Args:
            segments: List of dicts with 'text' key.

        Returns:
            One entry per term ('term', 'translation', 'category'), sorted.

        Raises:
            ExtractionError: a rate limit, an expired login or an unusable
                backend stopped the extraction; its `terms` are those of the
                batches finished before, each with its most frequent proposal.
        """
        groups = self.collect_candidates(segments)
        decided = {}
        try:
            for batch in _consolidation_batches(
                    [g for g in groups.values() if len(g['translations']) > 1]):
                decided.update(self.consolidate(batch))
        except ExtractionError as e:
            raise ExtractionError(str(e), terms=_final(groups, decided)) from e
        return _final(groups, decided)

    def collect_candidates(self, segments: list[dict]) -> dict:
        """The proposals of every batch, by lowercased term: {'term': the
        first spelling, 'translations': Counter, 'categories': Counter},
        counted once per batch that proposed them (a reply listing a term
        twice counts once). Texts are stripped; a proposal without a term or
        a translation is skipped. Raises ExtractionError (with the terms of
        the batches before) like extract_from_segments."""
        groups: dict = {}
        for batch_text in _batches(segments):
            try:
                terms = self.extract_from_text(batch_text)
            except ExtractionError as e:
                # Stop, but keep the terms of the batches already done
                raise ExtractionError(str(e), terms=_final(groups, {})) from e
            counted = set()  # (term key, field, value) of this batch
            for t in terms:
                term, translation = _text(t['term']), _text(t['translation'])
                if not term or not translation:
                    continue
                category = _text(t.get('category'))
                group = groups.setdefault(term.lower(), {
                    'term': term, 'translations': Counter(), 'categories': Counter()})
                for field, value in (('translations', translation), ('categories', category)):
                    # an empty category is no vote (see _most_common)
                    if value and (term.lower(), field, value) not in counted:
                        counted.add((term.lower(), field, value))
                        group[field][value] += 1
        return groups

    def consolidate(self, groups: list[dict]) -> dict:
        """One call that decides a translation and a category for each of
        `groups` (see collect_candidates). Returns {lowercased term: entry}
        for the terms the reply decided with a non-empty translation (texts
        stripped; an empty category keeps the batches' most common one); a
        term that two rows decide differently stays undecided. {} when the
        call or its reply is unusable (also when parsing it raises). Raises
        ExtractionError on a rate limit, an expired login or an unusable
        backend."""
        lines = '\n'.join(_candidate_line(g) for g in groups)
        reply = self._call(CONSOLIDATE_PROMPT.format(candidates=lines), 'consolidate')
        if reply is None:
            return {}
        try:
            items = _top_level_list(reply)
        except Exception as e:  # noqa: BLE001 - e.g. not JSON, or a too deeply nested reply
            logger.warning("Term consolidation error: %s", type(e).__name__)
            items = None
        except BaseException as e:  # Ctrl-C while the reply is read
            self._parsed(False, error=e)
            raise
        self._parsed(items is not None)
        items = items or []
        wanted = {g['term'].lower(): g for g in groups}
        decided: dict = {}
        contradicted = set()
        for item in items:
            key, translation = _text(item['term']).lower(), _text(item['translation'])
            if key not in wanted or not translation:
                continue
            if key in decided and decided[key]['translation'] != translation:
                contradicted.add(key)
            group = wanted[key]
            category = _text(item.get('category')) or _most_common(group['categories'])
            decided.setdefault(key, {'term': group['term'], 'translation': translation,
                                     'category': category})
        for key in contradicted:
            del decided[key]
        if len(decided) < len(wanted):
            logger.warning("Term consolidation decided %d of %d terms",
                           len(decided), len(wanted))
        return decided

    @staticmethod
    def _parse_response(output: str) -> list[dict]:
        """Parse Claude's JSON response, handling potential formatting
        issues; [] when it cannot be read."""
        return TermExtractor._parse_reply(output) or []

    @staticmethod
    def _parse_reply(output: str) -> list[dict] | None:
        """The entries of an extraction reply; None when it cannot be read."""
        # Try to find JSON array in the output
        output = output.strip()

        # Remove markdown code fences if present
        if output.startswith('```'):
            lines = output.split('\n')
            lines = [l for l in lines if not l.strip().startswith('```')]
            output = '\n'.join(lines)

        # Try parsing directly; JSON that is not a list is no answer
        try:
            data = json.loads(output)
        except json.JSONDecodeError:
            pass
        else:
            if isinstance(data, list):
                return [d for d in data
                        if isinstance(d, dict) and 'term' in d and 'translation' in d]
            logger.warning("Could not parse term extraction response")
            return None

        # Try to find JSON array within the text
        start = output.find('[')
        end = output.rfind(']')
        if start != -1 and end != -1:
            try:
                data = json.loads(output[start:end + 1])
                if isinstance(data, list):
                    return [d for d in data
                            if isinstance(d, dict) and 'term' in d and 'translation' in d]
            except json.JSONDecodeError:
                pass

        logger.warning("Could not parse term extraction response")
        return None
