"""Where extraction output comes from: the Claude API, or recorded responses.

    ClaudeExtractor   calls the Claude API (needs ANTHROPIC_API_KEY or another
                      credential the SDK finds). With cache_dir, each response
                      is saved under a hash of the exact request, and an
                      identical request later is answered from disk at no
                      cost. CI keeps that folder between runs.
    FixtureExtractor  answers from recorded outputs keyed by the file's
                      SHA-256 (testdata/extraction-fixtures/). Tests and CI
                      runs without the API key use it, so the whole pipeline
                      runs offline and deterministically.

Both return an ExtractionResponse with the raw JSON the model produced (kept
per run in ingest_runs.output), the model that produced it and token usage.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from pm_advisor.extract.prompts import PROMPT_VERSION, SYSTEM_PROMPT, user_message
from pm_advisor.extract.schemas import from_wire, output_schema

DEFAULT_MODEL = os.environ.get("PM_ADVISOR_EXTRACT_MODEL", "claude-opus-5-5")
DEFAULT_EFFORT = os.environ.get("PM_ADVISOR_EXTRACT_EFFORT", "high")
MAX_TOKENS = 32000
# Server-side retry on another model if the requested one declines a request
# for policy reasons (contract text should never trip this, but a refusal
# would otherwise stop the document). The model that answered is recorded.
FALLBACK_BETA = "server-side-fallback-2026-07-01"

# USD per million tokens (input, output), for the cost column of ingest_runs.
# From Anthropic's price list in December 2026; check current pricing.
PRICES = {
    "claude-opus-5-5": (4.00, 20.00),
    "claude-opus-5": (5.00, 25.00),
    "claude-opus-4-8": (5.00, 25.00),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-haiku-5-5": (0.10, 0.50),
}


class ExtractionError(Exception):
    """The model gave no usable answer (refusal, cut off, not JSON). Data
    problems like this go to review; they are not retried."""


@dataclass
class ExtractionResponse:
    output: dict
    model: str
    prompt_version: str
    source: str                         # live, cache, fixture
    usage: dict = field(default_factory=dict)
    stop_reason: str | None = None
    request_hash: str | None = None
    elapsed_s: float | None = None

    @property
    def cost_usd(self) -> float | None:
        price = PRICES.get(self.model)
        if not price or self.source != "live":
            return None
        return round((self.usage.get("input_tokens", 0) * price[0]
                      + self.usage.get("output_tokens", 0) * price[1]) / 1e6, 4)

    def to_json(self) -> dict:
        return {"model": self.model, "prompt_version": self.prompt_version, "source": self.source,
                "usage": self.usage, "stop_reason": self.stop_reason,
                "request_hash": self.request_hash, "output": self.output}


class Extractor(Protocol):
    model: str

    def extract(self, doc_type: str, pages: list[tuple[int, str]], sha256: str) -> ExtractionResponse: ...


def build_request(doc_type: str, pages: list[tuple[int, str]], model: str = DEFAULT_MODEL,
                  effort: str = DEFAULT_EFFORT) -> dict:
    """The exact Messages API request for one document."""
    return {
        "model": model,
        "max_tokens": MAX_TOKENS,
        "system": SYSTEM_PROMPT,
        "messages": [{"role": "user", "content": user_message(doc_type, pages)}],
        "output_config": {"effort": effort,
                          "format": {"type": "json_schema", "schema": output_schema(doc_type)}},
    }


def request_hash(request: dict) -> str:
    return hashlib.sha256(json.dumps(request, sort_keys=True).encode()).hexdigest()


class ClaudeExtractor:
    def __init__(self, model: str = DEFAULT_MODEL, effort: str = DEFAULT_EFFORT,
                 cache_dir: Path | None = None, client=None):
        self.model, self.effort = model, effort
        self.cache_dir = Path(cache_dir) if cache_dir else None
        if client is None:
            import anthropic   # only needed for live calls
            # Transient errors (rate limits, timeouts, 5xx) are retried by the
            # SDK with backoff; the design allows 5 attempts.
            client = anthropic.Anthropic(max_retries=5)
        self.client = client

    def extract(self, doc_type: str, pages: list[tuple[int, str]], sha256: str) -> ExtractionResponse:
        request = build_request(doc_type, pages, self.model, self.effort)
        key = request_hash(request)
        cached = self._cache_get(key)
        if cached is not None:
            return ExtractionResponse(cached["output"], cached["model"], PROMPT_VERSION, "cache",
                                      cached.get("usage", {}), cached.get("stop_reason"), key)
        started = time.monotonic()
        # Streaming keeps a long, high-effort request clear of HTTP timeouts;
        # the SDK assembles the final message.
        try:
            with self.client.beta.messages.stream(
                    **request, betas=[FALLBACK_BETA], fallbacks="default") as stream:
                message = stream.get_final_message()
        except Exception as exc:
            # A 400 (for example a schema the API won't compile) is the same for
            # every retry, so the document goes to review with the API's reason
            # instead of stopping the run. Other errors were already retried by
            # the SDK and stop the run.
            if getattr(exc, "status_code", None) == 400:
                raise ExtractionError(f"the API rejected the request: {getattr(exc, 'message', exc)}") from exc
            raise
        elapsed = time.monotonic() - started
        usage = {"input_tokens": message.usage.input_tokens, "output_tokens": message.usage.output_tokens}
        if message.stop_reason != "end_turn":
            detail = ""
            if message.stop_reason == "refusal" and getattr(message, "stop_details", None):
                detail = f" ({message.stop_details.category})"
            raise ExtractionError(f"model stopped with {message.stop_reason}{detail}")
        text = next((b.text for b in message.content if b.type == "text"), None)
        try:
            output = from_wire(doc_type, json.loads(text or ""))
        except json.JSONDecodeError as exc:
            raise ExtractionError(f"answer is not JSON: {exc}") from exc
        resp = ExtractionResponse(output, message.model, PROMPT_VERSION, "live", usage,
                                  message.stop_reason, key, round(elapsed, 1))
        self._cache_put(key, resp, sha256, doc_type)
        return resp

    def _cache_get(self, key: str) -> dict | None:
        if not self.cache_dir:
            return None
        path = self.cache_dir / f"{key}.json"
        return json.loads(path.read_text()) if path.exists() else None

    def _cache_put(self, key: str, resp: ExtractionResponse, sha256: str, doc_type: str) -> None:
        if not self.cache_dir:
            return
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        (self.cache_dir / f"{key}.json").write_text(json.dumps(
            {**resp.to_json(), "sha256": sha256, "doc_type": doc_type}, indent=1, sort_keys=True))


class FixtureExtractor:
    """Recorded outputs, one JSON file per document:
    {"sha256": ..., "doc_type": ..., "model": ..., "source": ..., "output": {...}}"""

    def __init__(self, fixture_dir: Path):
        self.fixture_dir = Path(fixture_dir)
        self.by_sha: dict[str, dict] = {}
        for path in sorted(self.fixture_dir.glob("*.json")):
            rec = json.loads(path.read_text())
            self.by_sha[rec["sha256"]] = rec
        self.model = "fixture"

    def extract(self, doc_type: str, pages: list[tuple[int, str]], sha256: str) -> ExtractionResponse:
        rec = self.by_sha.get(sha256)
        if rec is None:
            raise ExtractionError("no recorded response for this file")
        if rec["doc_type"] != doc_type:
            raise ExtractionError(f"recorded response is for a {rec['doc_type']}, not a {doc_type}")
        return ExtractionResponse(json.loads(json.dumps(rec["output"])), rec.get("model", "fixture"),
                                  rec.get("prompt_version", PROMPT_VERSION), "fixture")


class SampleExtractor:
    """A live run on a few documents: the files whose SHA-256 is in live_shas
    go to `live`, every other file is answered from `fallback` (recorded
    responses). The recorded answers fill the ledger, so a live change order
    is still checked against its contract and the change orders before it."""

    def __init__(self, live: Extractor, fallback: Extractor, live_shas: set[str]):
        self.live, self.fallback, self.live_shas = live, fallback, set(live_shas)
        self.model = live.model

    def extract(self, doc_type: str, pages: list[tuple[int, str]], sha256: str) -> ExtractionResponse:
        inner = self.live if sha256 in self.live_shas else self.fallback
        return inner.extract(doc_type, pages, sha256)


def read_sample_list(path: Path) -> list[str]:
    """Relative paths, one a line; blank lines and # comments are skipped."""
    out = []
    for line in Path(path).read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            out.append(line)
    return out
