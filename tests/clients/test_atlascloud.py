"""Tests for the Atlas Cloud backend routing and API key resolution."""

from unittest.mock import patch

from rlm.clients import get_client
from rlm.clients.openai import OpenAIClient

ATLASCLOUD_BASE_URL = "https://api.atlascloud.ai/v1"


class TestAtlasCloudBackend:
    def test_get_client_sets_default_base_url(self):
        client = get_client("atlascloud", {"api_key": "test-key", "model_name": "m"})
        assert isinstance(client, OpenAIClient)
        assert client.base_url == ATLASCLOUD_BASE_URL

    def test_get_client_keeps_custom_base_url(self):
        client = get_client(
            "atlascloud",
            {"api_key": "test-key", "model_name": "m", "base_url": "https://example.com/v1"},
        )
        assert client.base_url == "https://example.com/v1"

    def test_env_key_used_for_atlascloud_url(self):
        with patch("rlm.clients.openai.DEFAULT_ATLASCLOUD_API_KEY", "env-key"):
            client = OpenAIClient(model_name="m", base_url=ATLASCLOUD_BASE_URL)
        assert client.client.api_key == "env-key"

    def test_explicit_key_wins_over_env(self):
        with patch("rlm.clients.openai.DEFAULT_ATLASCLOUD_API_KEY", "env-key"):
            client = OpenAIClient(api_key="explicit", model_name="m", base_url=ATLASCLOUD_BASE_URL)
        assert client.client.api_key == "explicit"
