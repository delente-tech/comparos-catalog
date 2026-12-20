"""Provider-flexible AI (OpenAI SDK against any OpenAI-compatible endpoint).

Providers, tried in order (fallback when one fails or is rate-limited):
    AI_BASE_URL   / AI_MODEL   / AI_API_KEY        primary  (e.g. Gemini free tier)
    AI_2_BASE_URL / AI_2_MODEL / AI_2_API_KEY      fallback (e.g. ChatGPT)
    AI_3_...                                       ...
"""
from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass
from typing import List, Optional, Tuple
from urllib.parse import urlsplit

import httpx
from openai import APIConnectionError, APIStatusError, APITimeoutError, OpenAI

from core import config  # noqa: F401  (loads .env)


class AIUnavailable(Exception):
    """No provider configured, or every provider failed."""


@dataclass(frozen=True)
class Provider:
    base_url: str
    model: str
    api_key: str

    @property
    def label(self) -> str:
        return f"{self.model}@{urlsplit(self.base_url).netloc}"


def providers_from_env() -> List[Provider]:
    out = []
    for prefix in ["AI_"] + [f"AI_{i}_" for i in range(2, 6)]:
        base, model, key = (os.getenv(prefix + n, "").strip() for n in ("BASE_URL", "MODEL", "API_KEY"))
        if base and model and key:
            out.append(Provider(base, model, key))
    return out


def parse_json(text: str) -> dict:
    t = (text or "").strip()
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t)
    try:
        data = json.loads(t)
    except ValueError:
        m = re.search(r"\{.*\}", t, re.S)
        if not m:
            raise
        data = json.loads(m.group(0))
    if not isinstance(data, dict):
        raise ValueError("AI reply is not a JSON object")
    return data


from imagevision import _tokens, report_usage  # noqa: E402  (shared usage hook)


class AIClient:
    def __init__(self, providers: Optional[List[Provider]] = None, *, timeout: float = 90,
                 retries: int = 2, delay: float = float(os.getenv("AI_DELAY_SECONDS", "4")),
                 http_client: Optional[httpx.Client] = None, sleep=time.sleep) -> None:
        self.providers = providers if providers is not None else providers_from_env()
        if not self.providers:
            raise AIUnavailable("no AI provider configured (set AI_BASE_URL, AI_MODEL, AI_API_KEY)")
        self.timeout, self.retries, self.delay = timeout, retries, delay
        self._http, self._sleep = http_client, sleep
        self._clients = {}
        self._last = 0.0

    def _client(self, p: Provider) -> OpenAI:
        if p not in self._clients:
            self._clients[p] = OpenAI(base_url=p.base_url, api_key=p.api_key, timeout=self.timeout,
                                      max_retries=0, http_client=self._http)
        return self._clients[p]

    def complete_json(self, system: str, user: str) -> Tuple[dict, str]:
        """JSON object from the first provider that answers. Returns (data, provider label)."""
        errors = []
        for p in self.providers:
            for attempt in range(self.retries + 1):
                wait = self.delay - (time.monotonic() - self._last)
                if wait > 0:
                    self._sleep(wait)          # stay under free-tier requests-per-minute
                self._last = time.monotonic()
                t0 = time.monotonic()
                base = {"kind": "text", "provider": p.label, "model": p.model,
                        "purpose": "spec cleaning", "images": 0}
                secs = lambda: round(time.monotonic() - t0, 1)
                try:
                    r = self._client(p).chat.completions.create(
                        model=p.model, temperature=0,
                        response_format={"type": "json_object"},
                        messages=[{"role": "system", "content": system},
                                  {"role": "user", "content": user}])
                    out = parse_json(r.choices[0].message.content or "")
                    tin, tout = _tokens(r)
                    report_usage(**base, ok=True, input_tokens=tin, output_tokens=tout, seconds=secs())
                    return out, p.label
                except APIStatusError as e:
                    errors.append(f"{p.label}: HTTP {e.status_code}")
                    report_usage(**base, ok=False, status=e.status_code, error=str(e)[:300], seconds=secs())
                    if e.status_code not in (429, 500, 502, 503, 504):
                        break                  # auth / bad request: next provider
                except (APIConnectionError, APITimeoutError) as e:
                    errors.append(f"{p.label}: {type(e).__name__}")
                    report_usage(**base, ok=False, error=type(e).__name__, seconds=secs())
                except (ValueError, IndexError) as e:
                    errors.append(f"{p.label}: bad JSON ({e})")
                    report_usage(**base, ok=False, error=f"bad JSON ({e})"[:300], seconds=secs())
                if attempt < self.retries:
                    self._sleep(min(30, 5 * 2 ** attempt))
        raise AIUnavailable("all AI providers failed: " + "; ".join(errors[-4:]))


def explain_ai_error(text: str) -> str:
    """Plain-words reason for an AI failure, for run alerts and the dashboard."""
    t = str(text or "")
    low = t.lower()
    if "429" in t or "quota" in low or "rate limit" in low or "ratelimit" in low:
        if "per day" in low or "perday" in low or "daily" in low:
            return ("AI daily free limit used up (Gemini free tier); it resets tomorrow, "
                    "or turn on billing in Google AI Studio")
        return "AI is rate-limited right now (too many requests per minute); the next run retries"
    if "api key" in low or "api_key" in low or "401" in t or "403" in t or "not configured" in low:
        return "AI key missing or not accepted: check AI_API_KEY in .env"
    if "timeout" in low or "timed out" in low:
        return "AI took too long to answer; the next run retries"
    return "AI error: " + t[:160]
