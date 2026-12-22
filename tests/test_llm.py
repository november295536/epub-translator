"""Tests for the LLM backend interface (src/llm)."""

import threading

import pytest

from src.llm import (
    LLMError, LLMRequest, LLMResponse, Message, RateLimitError, Usage,
)
from src.llm.common import flatten_prompt
from src.llm.fake import FakeBackend, FakeBackendExhausted


def _request(prompt='Translate this.', model='haiku', timeout=30, system=''):
    return LLMRequest(system=system, messages=[Message('user', prompt)],
                      model=model, timeout=timeout)


class TestFlattenPrompt:

    def test_single_message_unchanged(self):
        assert flatten_prompt(_request('just this')) == 'just this'

    def test_system_and_turns(self):
        request = LLMRequest(system='RULES', model='m', timeout=1, messages=[
            Message('user', 'Q1'), Message('assistant', 'A1'), Message('user', 'Q2')])
        assert flatten_prompt(request) == \
            'RULES\n\n[user]\nQ1\n\n[assistant]\nA1\n\n[user]\nQ2'

    def test_system_with_one_message(self):
        assert flatten_prompt(_request('Q', system='S')) == 'S\n\nQ'


class TestFakeBackend:

    def test_scripted_replies_and_errors(self):
        fake = FakeBackend(['one', RateLimitError('limit'),
                            LLMResponse('two', 'complete', Usage(3, 4), 'm')])
        assert fake.complete(_request('a'), threading.Event()).text == 'one'
        with pytest.raises(RateLimitError):
            fake.complete(_request('b'), threading.Event())
        response = fake.complete(_request('c'), threading.Event())
        assert response.usage == Usage(3, 4)
        assert fake.prompts == ['a', 'b', 'c']
        with pytest.raises(FakeBackendExhausted):
            fake.complete(_request('d'), threading.Event())
        FakeBackend.overcalls.clear()  # intended

    def test_responder(self):
        fake = FakeBackend(responder=lambda request: request.model.upper())
        response = fake.complete(_request(model='haiku'), threading.Event())
        assert response.text == 'HAIKU'
        assert response.model == 'haiku'
        assert response.usage is None


class TestInterfaceDetails:
    """Exact values of the interface types and backends (mutation survivors)."""

    def test_request_hints_default_to_none(self):
        request = _request()
        assert (request.temperature, request.max_output_tokens, request.effort) == \
            (None, None, None)

    def test_error_fields(self):
        assert LLMError('m').raw == ''
        assert str(LLMError('m', raw='r')) == 'm'
        error = RateLimitError('limit', raw='r', retry_after=5.0)
        assert (str(error), error.raw, error.retry_after) == ('limit', 'r', 5.0)
        assert RateLimitError('limit').raw == ''

    def test_fake_identity(self):
        from src.llm import Capabilities, ModelInfo
        fake = FakeBackend()
        assert fake.name == 'fake'
        assert fake.capabilities == Capabilities(
            separate_system=True, multi_turn=True, reports_usage=True,
            sampling_params=True, suggested_concurrency=4, images=True)
        assert fake.list_models() == [ModelInfo('fake-model', 'Fake', '', images=True)]
        with pytest.raises(FakeBackendExhausted, match='^FakeBackend: no scripted reply left$'):
            fake.complete(_request(), threading.Event())
        FakeBackend.overcalls.clear()  # intended

    def test_fake_string_reply_is_complete(self):
        response = FakeBackend(['x']).complete(_request(model='m'), threading.Event())
        assert response == LLMResponse(text='x', stop_reason='complete', usage=None, model='m')


class TestBackendDefaults:
    """Item 12: backends name their default model."""

    def test_fake(self):
        backend = FakeBackend()
        assert backend.default_model == 'fake-model'
        assert [m.alias for m in backend.list_models()] == ['fake-model']


class TestRound3FakeOverCall:
    """Item 10: a FakeBackend called beyond its script is not swallowed."""

    def test_exhausted_is_a_base_exception(self):
        fake = FakeBackend(['one'])
        assert fake.complete(_request(), threading.Event()).text == 'one'
        with pytest.raises(FakeBackendExhausted):
            fake.complete(_request(), threading.Event())
        assert not isinstance(FakeBackendExhausted(), Exception)
        assert len(FakeBackend.overcalls) == 1
        FakeBackend.overcalls.clear()  # this test's over-call is intended

    def test_not_turned_into_an_outcome(self):
        from src.core.translator import TranslationEngine, translate_segment
        from src.core.project import SegmentState
        seg = SegmentState(segment_id='c1_seg0001', chapter_id='c1', html='<p>A.</p>',
                           text='A.', word_count=1, segment_type='text')
        engine = TranslationEngine(model='m', backend=FakeBackend([]))
        with pytest.raises(FakeBackendExhausted):
            translate_segment(engine, seg, [seg])
        FakeBackend.overcalls.clear()
