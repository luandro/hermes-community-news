"""Tests for the embedding provider chain (no network: httpx is faked)."""

from __future__ import annotations

import logging
import math

import pytest

from lib import embed


class FakeResponse:
    def __init__(self, payload, status_code=200):
        self.status_code = status_code
        self._payload = payload
        self.text = str(payload)

    def json(self):
        return self._payload


class FakeClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def post(self, url, headers=None, json=None, timeout=None):
        self.calls.append({"url": url, "headers": headers, "json": json})
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def vector_response(count, dim=4):
    return FakeResponse(
        {
            "data": [
                {"index": index, "embedding": [float(index)] * dim}
                for index in range(count)
            ]
        }
    )


def ollama_response(*vectors):
    return FakeResponse({"embeddings": [list(vector) for vector in vectors]})


def test_build_input_uses_newline_between_title_and_body():
    assert embed.build_input("Título", "corpo do texto") == "titulo\ncorpo do texto"


def test_cosine_identical_vectors():
    assert math.isclose(embed.cosine([1.0, 2.0, 3.0], [1.0, 2.0, 3.0]), 1.0)


def test_cosine_orthogonal_and_opposite():
    assert math.isclose(embed.cosine([1.0, 0.0], [0.0, 1.0]), 0.0)
    assert math.isclose(embed.cosine([1.0, 0.0], [-1.0, 0.0]), -1.0)


def test_cosine_handles_zero_and_mismatched_lengths():
    assert embed.cosine([], [1.0]) == 0.0
    assert embed.cosine([0.0, 0.0], [1.0, 1.0]) == 0.0
    assert embed.cosine([1.0, 2.0], [1.0]) == 0.0


def test_build_input_uses_normalized_title_and_body_prefix():
    body = "x" * 700
    text = embed.build_input("Desmatamento na Amazônia!", body)
    assert text.startswith("desmatamento na amazonia")
    assert len(text) == len("desmatamento na amazonia") + 1 + embed.MAX_BODY_CHARS
    assert text.endswith("x" * 10)


def test_build_input_accepts_empty_body():
    assert embed.build_input("Título", None) == "titulo"


def test_embed_requires_api_key(monkeypatch):
    monkeypatch.delenv("ZAI_API_KEY", raising=False)
    with pytest.raises(embed.EmbedError, match="ZAI_API_KEY"):
        embed.embed(["hello"])


def test_embed_batches_at_32(monkeypatch):
    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    client = FakeClient([vector_response(32), vector_response(1)])
    texts = [f"text {index}" for index in range(33)]

    vectors = embed.embed(texts, client=client)

    assert len(vectors) == 33
    assert len(client.calls) == 2
    assert len(client.calls[0]["json"]["input"]) == 32
    assert len(client.calls[1]["json"]["input"]) == 1


def test_embed_uses_env_model_and_base_url(monkeypatch):
    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    monkeypatch.setenv("CN_EMBED_MODEL", "custom-embed")
    monkeypatch.setenv("ZAI_BASE_URL", "https://example.test/v4/")
    client = FakeClient([vector_response(1)])

    embed.embed(["hello"], client=client)

    call = client.calls[0]
    assert call["url"] == "https://example.test/v4/embeddings"
    assert call["json"]["model"] == "custom-embed"
    assert call["headers"]["Authorization"] == "Bearer test-key"


def test_embed_defaults_model_to_embedding_3(monkeypatch):
    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    monkeypatch.delenv("CN_EMBED_MODEL", raising=False)
    client = FakeClient([vector_response(1)])

    embed.embed(["hello"], client=client)

    assert client.calls[0]["json"]["model"] == "embedding-3"


def test_embed_retries_once_then_succeeds(monkeypatch):
    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    client = FakeClient(
        [FakeResponse({"error": "boom"}, status_code=500), vector_response(1)]
    )

    vectors = embed.embed(["hello"], client=client)

    assert len(vectors) == 1
    assert len(client.calls) == 2


def test_embed_raises_after_two_failures(monkeypatch):
    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    client = FakeClient(
        [
            FakeResponse({"error": "boom"}, status_code=500),
            FakeResponse({"error": "still boom"}, status_code=500),
        ]
    )

    with pytest.raises(embed.EmbedError):
        embed.embed(["hello"], client=client)
    assert len(client.calls) == 2


def test_embed_retries_network_exception(monkeypatch):
    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    client = FakeClient([RuntimeError("timeout"), vector_response(1)])

    vectors = embed.embed(["hello"], client=client)

    assert len(vectors) == 1
    assert len(client.calls) == 2


def test_embed_orders_vectors_by_index(monkeypatch):
    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    payload = {
        "data": [
            {"index": 1, "embedding": [2.0, 2.0]},
            {"index": 0, "embedding": [1.0, 1.0]},
        ]
    }
    client = FakeClient([FakeResponse(payload)])

    vectors = embed.embed(["a", "b"], client=client)

    assert vectors == [[1.0, 1.0], [2.0, 2.0]]


def test_embed_rejects_short_response(monkeypatch):
    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    client = FakeClient([vector_response(1), vector_response(1)])

    with pytest.raises(embed.EmbedError):
        embed.embed(["a", "b"], client=client)


def test_ollama_response_shape_is_parsed(monkeypatch):
    monkeypatch.setenv("CN_EMBED_PROVIDER", "ollama")
    monkeypatch.setenv("OLLAMA_URL", "http://ollama.test:11434/")
    client = FakeClient([ollama_response([1.0, 0.0], [0.0, 2.0])])

    vectors = embed.embed(["a", "b"], client=client)

    assert vectors == [[1.0, 0.0], [0.0, 2.0]]
    call = client.calls[0]
    assert call["url"] == "http://ollama.test:11434/api/embed"
    assert call["json"] == {"model": "nomic-embed-text", "input": ["a", "b"]}
    assert call["headers"] is None


def test_ollama_uses_cn_embed_model(monkeypatch):
    monkeypatch.setenv("CN_EMBED_PROVIDER", "ollama")
    monkeypatch.setenv("CN_EMBED_MODEL", "mxbai-embed-large")
    client = FakeClient([ollama_response([1.0])])

    embed.embed(["a"], client=client)

    assert client.calls[0]["json"]["model"] == "mxbai-embed-large"


def test_ollama_batches_at_32(monkeypatch):
    monkeypatch.setenv("CN_EMBED_PROVIDER", "ollama")
    client = FakeClient(
        [ollama_response(*[[float(i)] for i in range(32)]), ollama_response([32.0])]
    )

    vectors = embed.embed([f"text {index}" for index in range(33)], client=client)

    assert len(vectors) == 33
    assert len(client.calls) == 2
    assert len(client.calls[0]["json"]["input"]) == 32
    assert len(client.calls[1]["json"]["input"]) == 1


def test_auto_prefers_ollama(monkeypatch):
    monkeypatch.setenv("CN_EMBED_PROVIDER", "auto")
    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    client = FakeClient([ollama_response([1.0])])

    vectors = embed.embed(["a"], client=client)

    assert vectors == [[1.0]]
    assert len(client.calls) == 1
    assert client.calls[0]["url"].endswith("/api/embed")


def test_ollama_down_falls_back_to_zai(monkeypatch):
    monkeypatch.setenv("CN_EMBED_PROVIDER", "auto")
    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    client = FakeClient(
        [RuntimeError("refused"), RuntimeError("refused"), vector_response(1)]
    )

    vectors = embed.embed(["a"], client=client)

    assert vectors == [[0.0, 0.0, 0.0, 0.0]]
    assert len(client.calls) == 3
    assert client.calls[0]["url"].endswith("/api/embed")
    assert client.calls[2]["url"].endswith("/embeddings")
    assert client.calls[2]["headers"]["Authorization"] == "Bearer test-key"


def test_zai_1211_is_not_retried(monkeypatch):
    monkeypatch.setenv("CN_EMBED_PROVIDER", "zai")
    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    payload = {"error": {"code": "1211", "message": "Unknown Model"}}
    client = FakeClient([FakeResponse(payload, status_code=400)])

    with pytest.raises(embed.EmbedError, match="1211"):
        embed.embed(["a"], client=client)
    assert len(client.calls) == 1


def test_all_providers_down_raises(monkeypatch):
    monkeypatch.setenv("CN_EMBED_PROVIDER", "auto")
    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    client = FakeClient(
        [
            RuntimeError("ollama refused"),
            RuntimeError("ollama refused"),
            FakeResponse({"error": "boom"}, status_code=500),
            FakeResponse({"error": "still boom"}, status_code=500),
        ]
    )

    with pytest.raises(embed.EmbedError, match="ollama.*zai"):
        embed.embed(["a"], client=client)
    assert len(client.calls) == 4


def test_logs_selected_provider_once(monkeypatch, caplog):
    monkeypatch.setenv("CN_EMBED_PROVIDER", "auto")
    caplog.set_level(logging.INFO, logger="embed")
    client = FakeClient([ollama_response([1.0])])

    embed.embed(["a"], client=client)

    messages = [record.message for record in caplog.records if record.name == "embed"]
    assert sum("embedding provider" in message for message in messages) == 1


def test_blob_roundtrip_float32():
    vector = [0.5, -1.25, 3.0, 0.0]
    restored = embed.from_blob(embed.to_blob(vector))
    assert restored is not None
    assert len(restored) == len(vector)
    for expected, actual in zip(vector, restored):
        assert math.isclose(expected, actual, rel_tol=1e-6)
    assert embed.from_blob(None) is None
