"""Vision AI client shared by imagecheck and imagekit.

Talks to any OpenAI-compatible endpoint that accepts images (Gemini, ChatGPT ...).
Providers are read from the environment, tried in order, falling back when one fails:

    IMAGE_AI_BASE_URL / IMAGE_AI_MODEL / IMAGE_AI_API_KEY     image-specific (optional)
    IMAGE_AI_2_...                                             ...
    AI_BASE_URL / AI_MODEL / AI_API_KEY                        general AI settings (fallback)
    AI_2_...                                                   ...

Images are shrunk (longest side IMAGE_AI_MAX_SIDE, default 768 px) and re-encoded as JPEG
before sending, which keeps token use low.
"""
from __future__ import annotations

import base64
import io
import json
import logging
import os
import re
import time
from dataclasses import dataclass
from typing import List, Optional, Sequence, Tuple
from urllib.parse import urlsplit

import httpx
from openai import APIConnectionError, APIStatusError, APITimeoutError, OpenAI
from PIL import Image

__all__ = ["VisionClient", "VisionUnavailable", "Provider", "providers_from_env",
           "image_data_url", "parse_json"]


class VisionUnavailable(Exception):
    """No vision provider configured, or every provider failed."""


@dataclass(frozen=True)
class Provider:
    base_url: str
    model: str
    api_key: str

    @property
    def label(self) -> str:
        return f"{self.model}@{urlsplit(self.base_url).netloc}"


def providers_from_env(prefixes: Sequence[str] = ("IMAGE_AI_", "AI_")) -> List[Provider]:
    out: List[Provider] = []
    for base_prefix in prefixes:
        stem = base_prefix.rstrip("_")
        for prefix in [base_prefix] + [f"{stem}_{i}_" for i in range(2, 6)]:
            vals = [os.getenv(prefix + n, "").strip() for n in ("BASE_URL", "MODEL", "API_KEY")]
            if all(vals):
                p = Provider(*vals)
                if p not in out:
                    out.append(p)
    return out


def image_data_url(data: bytes, max_side: int = 768) -> str:
    """Shrink and re-encode an image as a JPEG data URL (transparent areas become white)."""
    img = Image.open(io.BytesIO(data))
    img.load()
    if img.mode in ("RGBA", "LA", "P"):
        img = img.convert("RGBA")
        bg = Image.new("RGB", img.size, (255, 255, 255))
        bg.paste(img, mask=img.split()[-1])
        img = bg
    elif img.mode != "RGB":
        img = img.convert("RGB")
    img.thumbnail((max_side, max_side))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=85)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def parse_json(text: str) -> dict:
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", (text or "").strip())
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


def _env_float(*names: str, default: float) -> float:
    for n in names:
        v = os.getenv(n, "").strip()
        if v:
            return float(v)
    return default


# --- usage reporting -------------------------------------------------------------------
# Every AI call (text or vision, success or failure) is reported to the listeners, so the
# caller can record AI use (e.g. a dashboard) without this package knowing about databases.
log = logging.getLogger(__name__)
_listeners: List = []
_purpose: List[str] = []


def add_usage_listener(fn):
    _listeners.append(fn)
    return fn


def remove_usage_listener(fn) -> None:
    if fn in _listeners:
        _listeners.remove(fn)


class usage_purpose:
    """with usage_purpose("image check"): ... -> calls inside are reported with that purpose."""

    def __init__(self, purpose: str) -> None:
        self.purpose = purpose

    def __enter__(self):
        _purpose.append(self.purpose)
        return self

    def __exit__(self, *exc):
        _purpose.pop()
        return False


def report_usage(**event) -> None:
    event.setdefault("purpose", _purpose[-1] if _purpose else "")
    what = f"AI {event.get('purpose') or event.get('kind') or 'call'} via {event.get('model')}"
    imgs = f", {event['images']} images" if event.get("images") else ""
    if event.get("ok"):
        log.info("%s: ok, %s in / %s out tokens, %ss%s", what, event.get("input_tokens"),
                 event.get("output_tokens"), event.get("seconds"), imgs)
    else:
        log.warning("%s: FAILED (%s), %ss%s", what,
                    f"HTTP {event['status']}" if event.get("status") else (event.get("error") or "")[:120],
                    event.get("seconds"), imgs)
    for fn in list(_listeners):
        try:
            fn(event)
        except Exception:          # recording must never break an AI call
            pass


def _tokens(r) -> Tuple[int, int]:
    u = getattr(r, "usage", None)
    return (int(getattr(u, "prompt_tokens", 0) or 0), int(getattr(u, "completion_tokens", 0) or 0))


class VisionClient:
    """ask_json(system, text, images) -> (dict, provider label)."""

    def __init__(self, providers: Optional[List[Provider]] = None, *, timeout: float = 180,
                 retries: int = 2, delay: Optional[float] = None, max_side: Optional[int] = None,
                 http_client: Optional[httpx.Client] = None, sleep=time.sleep) -> None:
        self.providers = providers if providers is not None else providers_from_env()
        if not self.providers:
            raise VisionUnavailable(
                "no vision AI configured (set IMAGE_AI_* or AI_BASE_URL, AI_MODEL, AI_API_KEY)")
        self.timeout, self.retries = timeout, retries
        self.delay = delay if delay is not None else _env_float(
            "IMAGE_AI_DELAY_SECONDS", "AI_DELAY_SECONDS", default=4)
        self.max_side = max_side or int(_env_float("IMAGE_AI_MAX_SIDE", default=768))
        self._http, self._sleep = http_client, sleep
        self._clients: dict = {}
        self._last = 0.0
        self.calls = 0

    def _client(self, p: Provider) -> OpenAI:
        if p not in self._clients:
            self._clients[p] = OpenAI(base_url=p.base_url, api_key=p.api_key, timeout=self.timeout,
                                      max_retries=0, http_client=self._http)
        return self._clients[p]

    def ask_json(self, system: str, text: str, images: Sequence[bytes]) -> Tuple[dict, str]:
        content: list = [{"type": "text", "text": text}]
        for i, data in enumerate(images):
            content.append({"type": "text", "text": f"Image {i}:"})
            content.append({"type": "image_url",
                            "image_url": {"url": image_data_url(data, self.max_side)}})
        messages = [{"role": "system", "content": system}, {"role": "user", "content": content}]
        errors: List[str] = []
        for p in self.providers:
            for attempt in range(self.retries + 1):
                wait = self.delay - (time.monotonic() - self._last)
                if wait > 0:
                    self._sleep(wait)
                self._last = time.monotonic()
                self.calls += 1
                t0 = time.monotonic()
                base = {"kind": "vision", "provider": p.label, "model": p.model, "images": len(images)}
                try:
                    r = self._client(p).chat.completions.create(
                        model=p.model, temperature=0, messages=messages,
                        response_format={"type": "json_object"})
                    tin, tout = _tokens(r)
                    out = parse_json(r.choices[0].message.content or "")
                    report_usage(**base, ok=True, input_tokens=tin, output_tokens=tout,
                                 seconds=round(time.monotonic() - t0, 1))
                    return out, p.label
                except APIStatusError as e:
                    errors.append(f"{p.label}: HTTP {e.status_code}")
                    report_usage(**base, ok=False, status=e.status_code, error=str(e)[:300],
                                 seconds=round(time.monotonic() - t0, 1))
                    if e.status_code not in (429, 500, 502, 503, 504):
                        break
                except (APIConnectionError, APITimeoutError) as e:
                    errors.append(f"{p.label}: {type(e).__name__}")
                    report_usage(**base, ok=False, error=type(e).__name__,
                                 seconds=round(time.monotonic() - t0, 1))
                except (ValueError, IndexError) as e:
                    errors.append(f"{p.label}: bad JSON ({e})")
                    report_usage(**base, ok=False, error=f"bad JSON ({e})"[:300],
                                 seconds=round(time.monotonic() - t0, 1))
                if attempt < self.retries:
                    self._sleep(min(30, 5 * 2 ** attempt))
        raise VisionUnavailable("all vision providers failed: " + "; ".join(errors[-4:]))
