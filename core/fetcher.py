"""Polite HTTP fetching.

- Identifies itself with a clear User-Agent (HTTP_USER_AGENT); never pretends to be a browser.
- Obeys robots.txt.
- Waits HTTP_DELAY_SECONDS between requests to the same host.
- Retries timeouts, 429 and 5xx with backoff (honouring Retry-After).
- Detects bot challenges / blocks (e.g. Cloudflare "Just a moment...") and raises
  SourceBlocked instead of retrying, so the run can alert rather than hammer the site.
"""
from __future__ import annotations

import logging
import time
from typing import Dict, Optional
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

import httpx

from core.config import settings

log = logging.getLogger(__name__)


class FetchError(Exception):
    pass


class SourceBlocked(FetchError):
    """The site refused us (bot challenge, 401/403) or robots.txt disallows the URL."""


_CHALLENGE_MARKERS = (
    "just a moment...", "cf-chl", "challenges.cloudflare.com",
    "attention required! | cloudflare", "captcha", "access denied",
)


def looks_blocked(status: int, body: str) -> bool:
    if status in (401, 403):
        return True
    if status in (429, 503):
        head = body[:5000].lower()
        return any(m in head for m in _CHALLENGE_MARKERS)
    return False


class Fetcher:
    def __init__(
        self,
        *,
        user_agent: str = settings.http_user_agent,
        delay: float = settings.http_delay_seconds,
        timeout: float = settings.http_timeout_seconds,
        retries: int = 3,
        respect_robots: bool = True,
        transport: Optional[httpx.BaseTransport] = None,
        sleep=time.sleep,
    ) -> None:
        self.user_agent = user_agent
        self.delay = delay
        self.retries = retries
        self.respect_robots = respect_robots
        self._sleep = sleep
        self._last: Dict[str, float] = {}
        self._robots: Dict[str, Optional[RobotFileParser]] = {}
        self.client = httpx.Client(
            headers={"User-Agent": user_agent, "Accept-Language": "en-IN,en;q=0.8"},
            timeout=timeout, follow_redirects=True, transport=transport,
        )

    def close(self) -> None:
        self.client.close()

    def __enter__(self) -> "Fetcher":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # -- internals ----------------------------------------------------------
    def _wait_turn(self, host: str) -> None:
        last = self._last.get(host)
        if last is not None:
            gap = self.delay - (time.monotonic() - last)
            if gap > 0:
                self._sleep(gap)
        self._last[host] = time.monotonic()

    def _allowed(self, url: str) -> bool:
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        if origin not in self._robots:
            rp: Optional[RobotFileParser] = RobotFileParser()
            self._wait_turn(parts.netloc)
            try:
                r = self.client.get(origin + "/robots.txt")
                if r.status_code >= 400:
                    rp = None  # no robots.txt -> everything allowed
                else:
                    rp.parse(r.text.splitlines())
            except httpx.HTTPError:
                rp = None
            log.debug("robots.txt for %s: %s", origin, "loaded" if rp else "none (all allowed)")
            self._robots[origin] = rp
        rp = self._robots[origin]
        return rp is None or rp.can_fetch(self.user_agent, url)

    # -- public -------------------------------------------------------------
    def check_url(self, url: str) -> int:
        """HTTP status of `url` without downloading the body (HEAD; GET-stream if HEAD is
        refused). Same robots.txt and per-host delay rules as get_text. 0 = network error."""
        if self.respect_robots and not self._allowed(url):
            log.warning("robots.txt does not allow %s; skipped", url)
            raise SourceBlocked(f"robots.txt disallows {url}")
        self._wait_turn(urlsplit(url).netloc)
        try:
            r = self.client.head(url)
            if r.status_code in (403, 405, 501):
                with self.client.stream("GET", url) as g:
                    log.debug("check %s -> %d", url, g.status_code)
                    return g.status_code
            log.debug("check %s -> %d", url, r.status_code)
            return r.status_code
        except httpx.TransportError as e:
            log.debug("check %s -> network error (%s)", url, type(e).__name__)
            return 0

    def get_text(self, url: str) -> str:
        if self.respect_robots and not self._allowed(url):
            log.warning("robots.txt does not allow %s; skipped", url)
            raise SourceBlocked(f"robots.txt disallows {url}")
        host = urlsplit(url).netloc
        last_err: Optional[Exception] = None
        for attempt in range(self.retries + 1):
            self._wait_turn(host)
            t0 = time.monotonic()
            try:
                r = self.client.get(url)
            except httpx.TransportError as e:
                last_err = e
                log.warning("GET %s: %s (attempt %d)", url, type(e).__name__, attempt + 1)
            else:
                log.info("GET %s -> %d (%.1fs, %d KB)", url, r.status_code,
                         time.monotonic() - t0, len(r.content) // 1024)
                if looks_blocked(r.status_code, r.text):
                    raise SourceBlocked(f"{url} -> HTTP {r.status_code} (bot challenge or access denied)")
                if r.status_code < 400:
                    return r.text
                if r.status_code != 429 and r.status_code < 500:
                    raise FetchError(f"{url} -> HTTP {r.status_code}")
                last_err = FetchError(f"{url} -> HTTP {r.status_code}")
                ra = r.headers.get("Retry-After", "")
                if ra.isdigit():
                    self._sleep(min(int(ra), 120))
            if attempt < self.retries:
                log.warning("retrying %s in %.0fs (%s)", url, self.delay * (2 ** attempt), last_err)
                self._sleep(self.delay * (2 ** attempt))
        raise FetchError(f"giving up on {url}: {last_err}")

    def get_bytes(self, url: str, *, max_bytes: int = 15_000_000) -> bytes:
        """Download a file (e.g. an image) with the same robots.txt, delay and retry rules."""
        if self.respect_robots and not self._allowed(url):
            log.warning("robots.txt does not allow %s; skipped", url)
            raise SourceBlocked(f"robots.txt disallows {url}")
        host = urlsplit(url).netloc
        last_err: Optional[Exception] = None
        for attempt in range(self.retries + 1):
            self._wait_turn(host)
            t0 = time.monotonic()
            try:
                r = self.client.get(url)
            except httpx.TransportError as e:
                last_err = e
                log.warning("GET %s: %s (attempt %d)", url, type(e).__name__, attempt + 1)
            else:
                log.info("GET %s -> %d (%.1fs, %d KB)", url, r.status_code,
                         time.monotonic() - t0, len(r.content) // 1024)
                if r.status_code in (401, 403):
                    raise SourceBlocked(f"{url} -> HTTP {r.status_code}")
                if r.status_code < 400:
                    if len(r.content) > max_bytes:
                        raise FetchError(f"{url}: file larger than {max_bytes} bytes")
                    return r.content
                if r.status_code != 429 and r.status_code < 500:
                    raise FetchError(f"{url} -> HTTP {r.status_code}")
                last_err = FetchError(f"{url} -> HTTP {r.status_code}")
            if attempt < self.retries:
                log.warning("retrying %s in %.0fs (%s)", url, self.delay * (2 ** attempt), last_err)
                self._sleep(self.delay * (2 ** attempt))
        raise FetchError(f"giving up on {url}: {last_err}")
