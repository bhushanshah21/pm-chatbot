"""Embeddings for chunks and questions.

    embedder = embedder_from_env()          # or FakeEmbedder()
    vectors, usage = embedder.embed(["text", ...])

Three embedders, all returning 1536 numbers per text (pm.chunks is
vector(1536)):

  * AzureOpenAIEmbedder: the design's choice, text-embedding-3-small
    deployed in your own Azure subscription. Needs the endpoint, the
    deployment name and a key (AZURE_OPENAI_ENDPOINT,
    AZURE_OPENAI_EMBEDDING_DEPLOYMENT, AZURE_OPENAI_API_KEY).
  * OpenAIEmbedder: the same model through api.openai.com
    (OPENAI_API_KEY), for trying it before an Azure deployment exists.
  * FakeEmbedder: deterministic and free, for tests and CI. It hashes words
    and word pairs into the 1536 slots, so texts that share words land close
    together. It has no idea that "notice" and "inform" mean the same thing,
    so a score with it measures the pipeline and keyword overlap, not the
    real model.

The real embedders call the REST API with the standard library (no new
dependency), send up to 64 texts a request, and retry rate limits and
server errors with exponential backoff and jitter, honouring Retry-After,
up to 5 attempts. Anything else (a bad key, a bad request) fails at once.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import random
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Callable, Protocol

DIMENSIONS = 1536
MODEL = "text-embedding-3-small"
# US dollars per million input tokens for text-embedding-3-small, from
# OpenAI's model page in December 2026. Check current Azure pricing.
PRICE_PER_MILLION_TOKENS = 0.02
BATCH_SIZE = 64
MAX_ATTEMPTS = 5
TIMEOUT_S = 60


class EmbeddingError(RuntimeError):
    pass


@dataclass
class Usage:
    tokens: int = 0
    requests: int = 0
    retries: int = 0

    @property
    def cost_usd(self) -> float:
        return self.tokens * PRICE_PER_MILLION_TOKENS / 1_000_000


class Embedder(Protocol):
    model: str          # stored in pm.chunks.embedding_model; queries must match it

    def embed(self, texts: list[str]) -> tuple[list[list[float]], Usage]: ...


# -- the free one, for tests -----------------------------------------------------

_STOPWORDS = frozenset("""a an and any are as at be by for from has have in is it its of on or shall
the this that to was were will with which who what when how does do did my our i we us""".split())


def _words(text: str) -> list[str]:
    out = []
    for w in re.findall(r"[a-z0-9]+", text.lower()):
        if w in _STOPWORDS:
            continue
        if len(w) > 4 and w.endswith("s") and not w.endswith("ss"):
            w = w[:-1]
        out.append(w)
    return out


def _slot(feature: str) -> tuple[int, float]:
    h = hashlib.blake2b(feature.encode(), digest_size=8).digest()
    n = int.from_bytes(h, "big")
    return n % DIMENSIONS, (1.0 if (n >> 63) & 1 else -1.0)


@dataclass
class FakeEmbedder:
    """Feature hashing of words (weight 1) and word pairs (weight 0.5)."""
    model: str = "fake-hashed-words/1"
    calls: int = 0

    def vector(self, text: str) -> list[float]:
        v = [0.0] * DIMENSIONS
        words = _words(text)
        for w in words:
            i, s = _slot("w:" + w)
            v[i] += s
        for a, b in zip(words, words[1:]):
            i, s = _slot(f"p:{a} {b}")
            v[i] += 0.5 * s
        norm = math.sqrt(sum(x * x for x in v))
        if norm == 0:
            v[0], norm = 1.0, 1.0
        return [x / norm for x in v]

    def embed(self, texts: list[str]) -> tuple[list[list[float]], Usage]:
        self.calls += 1
        return [self.vector(t) for t in texts], Usage(tokens=0, requests=0)


# -- the real ones ---------------------------------------------------------------

Transport = Callable[[urllib.request.Request], tuple[int, dict, bytes]]


def _urllib_transport(req: urllib.request.Request) -> tuple[int, dict, bytes]:
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers or {}), exc.read()


@dataclass
class _RestEmbedder:
    url: str
    headers: dict
    model: str = MODEL
    send_model: bool = False                 # OpenAI wants the model in the body
    transport: Transport = _urllib_transport
    sleep: Callable[[float], None] = time.sleep
    batch_size: int = BATCH_SIZE
    usage: Usage = field(default_factory=Usage)

    def _post(self, texts: list[str], usage: Usage) -> list[list[float]]:
        body = {"input": texts, "dimensions": DIMENSIONS}
        if self.send_model:
            body["model"] = self.model
        data = json.dumps(body).encode()
        for attempt in range(1, MAX_ATTEMPTS + 1):
            req = urllib.request.Request(self.url, data=data, method="POST",
                                         headers={"Content-Type": "application/json", **self.headers})
            try:
                status, headers, raw = self.transport(req)
            except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
                status, headers, raw = 0, {}, str(exc).encode()
            usage.requests += 1
            if status == 200:
                out = json.loads(raw)
                rows = sorted(out["data"], key=lambda r: r["index"])
                if len(rows) != len(texts) or any(len(r["embedding"]) != DIMENSIONS for r in rows):
                    raise EmbeddingError("the embedding service returned the wrong number or size of vectors")
                usage.tokens += int(out.get("usage", {}).get("prompt_tokens", 0))
                return [r["embedding"] for r in rows]
            if status not in (0, 408, 429) and status < 500:
                raise EmbeddingError(f"embedding request failed with HTTP {status}: {raw[:300]!r}")
            if attempt == MAX_ATTEMPTS:
                raise EmbeddingError(f"embedding request still failing after {MAX_ATTEMPTS} attempts "
                                     f"(last: HTTP {status})")
            usage.retries += 1
            self.sleep(_backoff(attempt, headers))
        raise AssertionError("unreachable")

    def embed(self, texts: list[str]) -> tuple[list[list[float]], Usage]:
        usage = Usage()
        out: list[list[float]] = []
        for i in range(0, len(texts), self.batch_size):
            out.extend(self._post(texts[i:i + self.batch_size], usage))
        self.usage.tokens += usage.tokens
        self.usage.requests += usage.requests
        self.usage.retries += usage.retries
        return out, usage


def _backoff(attempt: int, headers: dict) -> float:
    lower = {k.lower(): v for k, v in (headers or {}).items()}
    for key in ("retry-after-ms", "retry-after"):
        if key in lower:
            try:
                value = float(lower[key])
                return min(60.0, value / 1000 if key.endswith("ms") else value)
            except ValueError:
                pass
    return min(30.0, 2 ** (attempt - 1)) * (0.5 + random.random())


def AzureOpenAIEmbedder(endpoint: str, deployment: str, api_key: str,
                        api_version: str = "2024-10-21", **kw) -> _RestEmbedder:
    url = (f"{endpoint.rstrip('/')}/openai/deployments/{deployment}/embeddings"
           f"?api-version={api_version}")
    return _RestEmbedder(url=url, headers={"api-key": api_key}, **kw)


def OpenAIEmbedder(api_key: str, base_url: str = "https://api.openai.com/v1", **kw) -> _RestEmbedder:
    return _RestEmbedder(url=f"{base_url.rstrip('/')}/embeddings",
                         headers={"Authorization": f"Bearer {api_key}"}, send_model=True, **kw)


def embedder_from_env(kind: str = "auto") -> Embedder:
    """fake, azure, openai, or auto (Azure if configured, else OpenAI if
    configured, else an error: a real index is never built with the fake
    one by accident)."""
    if kind == "fake":
        return FakeEmbedder()
    env = os.environ
    azure = all(env.get(k) for k in ("AZURE_OPENAI_ENDPOINT", "AZURE_OPENAI_EMBEDDING_DEPLOYMENT",
                                     "AZURE_OPENAI_API_KEY"))
    if kind == "azure" or (kind == "auto" and azure):
        if not azure:
            raise EmbeddingError("set AZURE_OPENAI_ENDPOINT, AZURE_OPENAI_EMBEDDING_DEPLOYMENT "
                                 "and AZURE_OPENAI_API_KEY")
        return AzureOpenAIEmbedder(env["AZURE_OPENAI_ENDPOINT"], env["AZURE_OPENAI_EMBEDDING_DEPLOYMENT"],
                                   env["AZURE_OPENAI_API_KEY"])
    if kind == "openai" or (kind == "auto" and env.get("OPENAI_API_KEY")):
        if not env.get("OPENAI_API_KEY"):
            raise EmbeddingError("set OPENAI_API_KEY")
        return OpenAIEmbedder(env["OPENAI_API_KEY"])
    raise EmbeddingError("no embedding service configured: set the Azure OpenAI variables or "
                         "OPENAI_API_KEY, or pass --embedder fake for a free test index")


def vector_literal(v: list[float]) -> str:
    """pgvector's text form, for a %s::vector parameter."""
    return "[" + ",".join(f"{x:.7g}" for x in v) + "]"
