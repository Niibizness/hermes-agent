"""An interim usage snapshot carried on a content delta is not proof that the provider
finished: a clean EOF still has to classify as a partial-stream stub."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from hermes_constants import PARTIAL_STREAM_STUB_ID
from tests.agent.test_partial_stream_finish_reason import _make_agent, _make_stream_chunk


@patch("run_agent.AIAgent._create_request_openai_client")
@patch("run_agent.AIAgent._close_request_openai_client")
def test_metered_content_delta_then_eof_is_a_drop(_mock_close, mock_create, monkeypatch):
    def _metered_stream():
        chunk = _make_stream_chunk(content="Partial answer before drop")
        chunk.usage = SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15)
        yield chunk

    mock_client = MagicMock()
    mock_client.chat.completions.create.side_effect = lambda *a, **kw: _metered_stream()
    mock_create.return_value = mock_client

    agent = _make_agent()
    monkeypatch.setenv("HERMES_STREAM_RETRIES", "0")
    response = agent._interruptible_streaming_api_call({})

    assert response.id == PARTIAL_STREAM_STUB_ID


@patch("run_agent.AIAgent._create_request_openai_client")
@patch("run_agent.AIAgent._close_request_openai_client")
def test_terminal_choiceless_chunk_without_counts_still_completes(_mock_close, mock_create, monkeypatch):
    """An interim metered content delta followed by a terminal choiceless chunk whose usage
    carries no token counts: the choiceless chunk is still the provider's terminal receipt,
    so the stream must not be misclassified as a drop."""
    def _stream():
        first = _make_stream_chunk(content="Metered answer")
        first.usage = SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15)
        yield first
        yield SimpleNamespace(choices=[], model="test-model", usage={"no_counts": 1})

    mock_client = MagicMock()
    mock_client.chat.completions.create.side_effect = lambda *a, **kw: _stream()
    mock_create.return_value = mock_client

    agent = _make_agent()
    monkeypatch.setenv("HERMES_STREAM_RETRIES", "0")
    response = agent._interruptible_streaming_api_call({})

    assert response.id != PARTIAL_STREAM_STUB_ID
    assert response.choices[0].finish_reason == "stop"
    assert response.choices[0].message.content == "Metered answer"
    assert response.usage.prompt_tokens == 10
