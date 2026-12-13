from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from rlm.clients.anthropic import AnthropicClient


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["sync", "async", "stream"])
async def test_generation_limits_reach_anthropic_requests(mode, monkeypatch):
    sync = MagicMock()
    async_client = MagicMock()
    monkeypatch.setattr("anthropic.Anthropic", lambda **kwargs: sync)
    monkeypatch.setattr("anthropic.AsyncAnthropic", lambda **kwargs: async_client)
    response = SimpleNamespace(
        content=[SimpleNamespace(text="ok")],
        usage=SimpleNamespace(input_tokens=4, output_tokens=1),
    )
    sync.messages.create.return_value = response
    async_client.messages.create = AsyncMock(return_value=response)
    stream = sync.messages.stream.return_value.__enter__.return_value
    stream.text_stream = iter(["ok"])
    stream.get_final_message.return_value = response

    client = AnthropicClient(
        api_key="test",
        model_name="default",
        sampling_args={"max_tokens": 64, "stop_sequences": ["DONE"]},
    )
    prompt = [{"role": "system", "content": "Be concise."}, {"role": "user", "content": "Hello"}]
    if mode == "stream":
        assert list(client.stream_completion(prompt, model="override")) == ["ok"]
        request = sync.messages.stream
    elif mode == "async":
        assert await client.acompletion(prompt, model="override") == "ok"
        request = async_client.messages.create
    else:
        assert client.completion(prompt, model="override") == "ok"
        request = sync.messages.create

    request.assert_called_once_with(
        model="override",
        messages=prompt[1:],
        system="Be concise.",
        stop_sequences=["DONE"],
        max_tokens=64,
    )
