"""Embedders, with no network: the fake one, and the REST client against a
stand-in transport (batching, retries, errors)."""

import json
import math

import pytest

from pm_advisor.search.embed import (
    DIMENSIONS, MAX_ATTEMPTS, AzureOpenAIEmbedder, EmbeddingError, FakeEmbedder, OpenAIEmbedder,
    embedder_from_env, vector_literal,
)


def cosine(a, b):
    return sum(x * y for x, y in zip(a, b))


def test_fake_embedder_is_deterministic_and_normalised():
    e = FakeEmbedder()
    (a, b, c), usage = e.embed(["Notice of claim within 7 days", "Notice of claim within 7 days",
                                "Structural steel escalation"])
    assert len(a) == DIMENSIONS and a == b and usage.tokens == 0
    assert math.isclose(sum(x * x for x in a), 1.0, rel_tol=1e-9)
    assert cosine(a, e.vector("written notice of any claim")) > cosine(a, c)
    assert e.vector("") != [0.0] * DIMENSIONS


class FakeTransport:
    """Answers in turn from a script of (status, headers, body or None)."""

    def __init__(self, script):
        self.script = list(script)
        self.requests = []

    def __call__(self, req):
        body = json.loads(req.data)
        self.requests.append((req.full_url, dict(req.header_items()), body))
        status, headers, payload = self.script.pop(0)
        if payload is None:
            payload = {"data": [{"index": i, "embedding": [0.001 * i] * DIMENSIONS}
                                for i in range(len(body["input"]))][::-1],
                       "usage": {"prompt_tokens": 7 * len(body["input"])}}
        return status, headers, json.dumps(payload).encode()


def test_azure_request_shape_batching_and_usage():
    t = FakeTransport([(200, {}, None)] * 3)
    e = AzureOpenAIEmbedder("https://example-aoai.openai.azure.com/", "embed-small", "k3y", transport=t,
                            batch_size=2, sleep=lambda s: None)
    vectors, usage = e.embed(["a", "b", "c", "d", "e"])
    assert len(vectors) == 5 and vectors[1] == [0.001] * DIMENSIONS     # put back in index order
    assert usage.tokens == 35 and usage.requests == 3 and usage.retries == 0
    url, headers, body = t.requests[0]
    assert url == ("https://example-aoai.openai.azure.com/openai/deployments/embed-small/embeddings"
                   "?api-version=2024-10-21")
    assert headers["Api-key"] == "k3y" and body == {"input": ["a", "b"], "dimensions": DIMENSIONS}
    assert e.model == "text-embedding-3-small"


def test_openai_sends_the_model():
    t = FakeTransport([(200, {}, None)])
    e = OpenAIEmbedder("sk-test", transport=t)
    e.embed(["x"])
    url, headers, body = t.requests[0]
    assert url == "https://api.openai.com/v1/embeddings" and headers["Authorization"] == "Bearer sk-test"
    assert body["model"] == "text-embedding-3-small"


def test_rate_limits_and_server_errors_are_retried_with_retry_after():
    waits = []
    t = FakeTransport([(429, {"Retry-After": "3"}, {"error": "slow down"}),
                       (503, {}, {"error": "busy"}), (200, {}, None)])
    e = AzureOpenAIEmbedder("https://x.openai.azure.com", "d", "k", transport=t, sleep=waits.append)
    vectors, usage = e.embed(["one"])
    assert len(vectors) == 1 and usage.retries == 2 and usage.requests == 3
    assert waits[0] == 3.0 and 0.5 <= waits[1] <= 3.0


def test_gives_up_after_five_attempts():
    t = FakeTransport([(500, {}, {"error": "down"})] * MAX_ATTEMPTS)
    e = AzureOpenAIEmbedder("https://x.openai.azure.com", "d", "k", transport=t, sleep=lambda s: None)
    with pytest.raises(EmbeddingError, match="after 5 attempts"):
        e.embed(["one"])
    assert len(t.requests) == MAX_ATTEMPTS


def test_a_bad_request_is_not_retried():
    t = FakeTransport([(401, {}, {"error": "bad key"})])
    e = AzureOpenAIEmbedder("https://x.openai.azure.com", "d", "k", transport=t, sleep=lambda s: None)
    with pytest.raises(EmbeddingError, match="HTTP 401"):
        e.embed(["one"])
    assert len(t.requests) == 1


def test_wrong_vector_size_is_refused():
    t = FakeTransport([(200, {}, {"data": [{"index": 0, "embedding": [0.0] * 3}], "usage": {}})])
    e = AzureOpenAIEmbedder("https://x.openai.azure.com", "d", "k", transport=t)
    with pytest.raises(EmbeddingError, match="wrong number or size"):
        e.embed(["one"])


def test_no_real_index_with_the_fake_embedder_by_accident(monkeypatch):
    for k in ("AZURE_OPENAI_ENDPOINT", "AZURE_OPENAI_EMBEDDING_DEPLOYMENT", "AZURE_OPENAI_API_KEY",
              "OPENAI_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    with pytest.raises(EmbeddingError, match="no embedding service configured"):
        embedder_from_env("auto")
    assert isinstance(embedder_from_env("fake"), FakeEmbedder)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-x")
    assert embedder_from_env("auto").url.endswith("/embeddings")


def test_vector_literal():
    assert vector_literal([0.5, -0.25, 1e-9]) == "[0.5,-0.25,1e-09]"
