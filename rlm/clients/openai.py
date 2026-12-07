import os
from collections import defaultdict
from collections.abc import Iterator
from typing import Any

import openai
from dotenv import load_dotenv

from rlm.clients.base_lm import BaseLM
from rlm.core.types import ModelUsageSummary, UsageSummary

load_dotenv()

# Load API keys and base URL from environment variables
DEFAULT_OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
DEFAULT_OPENAI_API_BASE = os.getenv("OPENAI_API_BASE")
DEFAULT_OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY")
DEFAULT_VERCEL_API_KEY = os.getenv("AI_GATEWAY_API_KEY")
DEFAULT_PRIME_API_KEY = os.getenv("PRIME_API_KEY")
DEFAULT_PRIME_INTELLECT_BASE_URL = "https://api.pinference.ai/api/v1/"


def _normalize_sampling_args(sampling_args: dict[str, Any]) -> dict[str, Any]:
    """Match the rename done by verifiers' OpenAIChatCompletionsClient so the
    same sampling_args dict produces byte-equivalent chat.completions.create
    calls in both harnesses. Pops ``extra_body`` so the caller can merge it
    with its own ``extra_body`` rather than passing it twice (TypeError).
    """
    args = dict(sampling_args or {})
    if "max_tokens" in args:
        args["max_completion_tokens"] = args.pop("max_tokens")
    args.pop("extra_body", None)
    # Set by the call site, not sampling_args — else duplicate-kwarg TypeError.
    args.pop("stream", None)
    args.pop("stream_options", None)
    return {k: v for k, v in args.items() if v is not None}


def _merge_extra_body(
    hardcoded: dict[str, Any], sampling_args: dict[str, Any] | None
) -> dict[str, Any]:
    """Merge an ``extra_body`` from sampling_args into the hardcoded extra_body."""
    merged = dict(hardcoded or {})
    user = (sampling_args or {}).get("extra_body")
    if user:
        merged.update(user)
    return merged


class OpenAIClient(BaseLM):
    """
    LM Client for running models with the OpenAI API. Works with vLLM as well.

    Any additional keyword arguments (e.g. default_headers, default_query, max_retries)
    are passed through to the underlying openai.OpenAI and openai.AsyncOpenAI constructors.
    Only model_name is excluded, since it is not a client constructor argument.
    """

    supports_streaming = True

    def __init__(
        self,
        api_key: str | None = None,
        model_name: str | None = None,
        base_url: str | None = None,
        sampling_args: dict[str, Any] | None = None,
        **kwargs,
    ):
        super().__init__(model_name=model_name, sampling_args=sampling_args, **kwargs)

        # Fall back to OPENAI_API_BASE env var if base_url is not explicitly provided.
        if base_url is None:
            base_url = DEFAULT_OPENAI_API_BASE

        if api_key is None:
            if base_url == "https://api.openai.com/v1" or base_url is None:
                api_key = DEFAULT_OPENAI_API_KEY
            elif base_url == "https://openrouter.ai/api/v1":
                api_key = DEFAULT_OPENROUTER_API_KEY
            elif base_url == "https://ai-gateway.vercel.sh/v1":
                api_key = DEFAULT_VERCEL_API_KEY
            elif base_url == DEFAULT_PRIME_INTELLECT_BASE_URL:
                api_key = DEFAULT_PRIME_API_KEY
            else:
                # For any custom/unknown base URL (e.g. org proxies set via OPENAI_API_BASE),
                # fall back to OPENAI_API_KEY so the client is not left unauthenticated.
                api_key = DEFAULT_OPENAI_API_KEY

        # Pass through arbitrary kwargs to the OpenAI client (e.g. default_headers, default_query, max_retries).
        # Exclude model_name since it is not an OpenAI client constructor argument.
        client_kwargs = {
            "api_key": api_key,
            "base_url": base_url,
            "timeout": self.timeout,
            **{k: v for k, v in self.kwargs.items() if k != "model_name"},
        }
        self.client = openai.OpenAI(**client_kwargs)
        self.async_client = openai.AsyncOpenAI(**client_kwargs)
        self.model_name = model_name
        self.base_url = base_url  # Track for cost extraction

        # Per-model usage tracking
        self.model_call_counts: dict[str, int] = defaultdict(int)
        self.model_input_tokens: dict[str, int] = defaultdict(int)
        self.model_output_tokens: dict[str, int] = defaultdict(int)
        self.model_total_tokens: dict[str, int] = defaultdict(int)
        self.model_costs: dict[str, float] = defaultdict(float)  # Cost in USD

    def _prepare_request(
        self, prompt: str | list[dict[str, Any]], model: str | None
    ) -> tuple[list[dict[str, Any]], str, dict[str, Any]]:
        """Normalize prompt/model/extra_body shared by the completion paths."""
        if isinstance(prompt, str):
            messages = [{"role": "user", "content": prompt}]
        elif isinstance(prompt, list) and all(isinstance(item, dict) for item in prompt):
            messages = prompt
        else:
            raise ValueError(f"Invalid prompt type: {type(prompt)}")

        model = model or self.model_name
        if not model:
            raise ValueError("Model name is required for OpenAI client.")

        extra_body: dict[str, Any] = {}
        if self.client.base_url == DEFAULT_PRIME_INTELLECT_BASE_URL:
            extra_body["usage"] = {"include": True}
        extra_body = _merge_extra_body(extra_body, self.sampling_args)

        return messages, model, extra_body

    def completion(self, prompt: str | list[dict[str, Any]], model: str | None = None) -> str:
        messages, model, extra_body = self._prepare_request(prompt, model)

        response = self.client.chat.completions.create(
            model=model,
            messages=messages,
            extra_body=extra_body,
            **_normalize_sampling_args(self.sampling_args),
        )
        self._track_cost(response, model)
        return response.choices[0].message.content

    async def acompletion(
        self, prompt: str | list[dict[str, Any]], model: str | None = None
    ) -> str:
        messages, model, extra_body = self._prepare_request(prompt, model)

        response = await self.async_client.chat.completions.create(
            model=model,
            messages=messages,
            extra_body=extra_body,
            **_normalize_sampling_args(self.sampling_args),
        )
        self._track_cost(response, model)
        return response.choices[0].message.content

    def stream_completion(
        self, prompt: str | list[dict[str, Any]], model: str | None = None
    ) -> Iterator[str]:
        """Yield response text as it arrives.

        ``include_usage`` requests a final token-count message. Without it,
        record the call but leave token usage unknown.
        """
        messages, model, extra_body = self._prepare_request(prompt, model)

        stream = self.client.chat.completions.create(
            model=model,
            messages=messages,
            stream=True,
            stream_options={"include_usage": True},
            extra_body=extra_body,
            **_normalize_sampling_args(self.sampling_args),
        )

        usage_chunk = None
        try:
            for chunk in stream:
                if getattr(chunk, "usage", None):
                    usage_chunk = chunk
                if chunk.choices:
                    delta = chunk.choices[0].delta.content
                    if delta:
                        yield delta
        finally:
            stream.close()
            if usage_chunk is not None:
                self._track_cost(usage_chunk, model)
            else:
                self._track_stream_without_usage(model)

    def _track_stream_without_usage(self, model: str) -> None:
        """Record a streamed call whose endpoint returned no usage."""
        self.model_call_counts[model] += 1
        self.last_prompt_tokens = 0
        self.last_completion_tokens = 0
        self.last_cost = None

    def _track_cost(self, response: Any, model: str):
        """Takes a ChatCompletion or a stream's final usage chunk."""
        self.model_call_counts[model] += 1

        usage = getattr(response, "usage", None)
        if usage is None:
            raise ValueError("No usage data received. Tracking tokens not possible.")

        self.model_input_tokens[model] += usage.prompt_tokens
        self.model_output_tokens[model] += usage.completion_tokens
        self.model_total_tokens[model] += usage.total_tokens

        # Track last call for handler to read
        self.last_prompt_tokens = usage.prompt_tokens
        self.last_completion_tokens = usage.completion_tokens

        # Extract cost from OpenRouter responses (cost is in USD)
        # OpenRouter returns cost in usage.model_extra for pydantic models
        self.last_cost: float | None = None
        cost = None

        # Try direct attribute first
        if hasattr(usage, "cost") and usage.cost:
            cost = usage.cost
        # Then try model_extra (OpenRouter uses this)
        elif hasattr(usage, "model_extra") and usage.model_extra:
            extra = usage.model_extra
            # Primary cost field (may be 0 for BYOK)
            if extra.get("cost"):
                cost = extra["cost"]
            # Fallback to upstream cost details
            elif extra.get("cost_details", {}).get("upstream_inference_cost"):
                cost = extra["cost_details"]["upstream_inference_cost"]

        if cost is not None and cost > 0:
            self.last_cost = float(cost)
            self.model_costs[model] += self.last_cost

    def get_usage_summary(self) -> UsageSummary:
        model_summaries = {}
        for model in self.model_call_counts:
            cost = self.model_costs.get(model)
            model_summaries[model] = ModelUsageSummary(
                total_calls=self.model_call_counts[model],
                total_input_tokens=self.model_input_tokens[model],
                total_output_tokens=self.model_output_tokens[model],
                total_cost=cost if cost else None,
            )
        return UsageSummary(model_usage_summaries=model_summaries)

    def get_last_usage(self) -> ModelUsageSummary:
        return ModelUsageSummary(
            total_calls=1,
            total_input_tokens=self.last_prompt_tokens,
            total_output_tokens=self.last_completion_tokens,
            total_cost=getattr(self, "last_cost", None),
        )
