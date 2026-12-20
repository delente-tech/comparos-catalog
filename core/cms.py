"""Read-only client for the NestJS CMS (comparos-services api-gateway).

Only the model search is used here (Phase 3). Endpoint paths live in
categories/<cat>/config.yaml under `cms:`; the base URL comes from API_BASE_URL.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import List, Optional

import httpx

from core.config import settings

log = logging.getLogger(__name__)


class CmsNotConfigured(Exception):
    pass


class CmsError(Exception):
    pass


@dataclass(frozen=True)
class CmsModel:
    id: str
    name: str
    slug: str
    brand_name: str
    brand_slug: str
    old_slugs: List[str] = field(default_factory=list)
    also_known_as: str = ""
    is_upcoming: bool = False
    status: str = ""
    launched_at: Optional[str] = None

    @property
    def upcoming(self) -> bool:
        return self.is_upcoming or self.status == "upcoming"

    @classmethod
    def from_api(cls, d: dict) -> "CmsModel":
        brand = d.get("brand") or {}
        if not isinstance(brand, dict):
            brand = {}
        aka = (((d.get("specs") or {}).get("general") or {}).get("alsoKnownAs") or {})
        if isinstance(aka, dict):
            aka = aka.get("value")
        if isinstance(aka, (list, tuple)):          # real CMS data: a list of names
            aka = ", ".join(str(x) for x in aka if x not in (None, ""))
        aka = "" if aka is None else str(aka)
        return cls(
            id=str(d.get("_id", "")),
            name=d.get("name") or "",
            slug=d.get("slug") or "",
            brand_name=brand.get("name") or d.get("brandName") or "",
            brand_slug=brand.get("slug") or d.get("brandSlug") or "",
            old_slugs=list(d.get("oldSlug") or []),
            also_known_as=aka or "",
            # the CMS form saves "isUpcoming"; the schema defines "isUpcomming": accept either
            is_upcoming=bool(d.get("isUpcoming") or d.get("isUpcomming")),
            status=d.get("status") or "",
            launched_at=d.get("launchedAt"),
        )


class CmsClient:
    def __init__(
        self,
        paths: dict,
        *,
        base_url: Optional[str] = None,
        timeout: float = settings.http_timeout_seconds,
        delay: float = 0.3,
        retries: int = 2,
        transport: Optional[httpx.BaseTransport] = None,
        sleep=time.sleep,
    ) -> None:
        base = (base_url if base_url is not None else settings.api_base_url).rstrip("/")
        if not base:
            raise CmsNotConfigured("API_BASE_URL is not set")
        self.paths = paths
        self.delay = delay
        self.retries = retries
        self._sleep = sleep
        self.calls = 0
        self.client = httpx.Client(
            base_url=base + "/", timeout=timeout, transport=transport,
            headers={"User-Agent": settings.http_user_agent, "Accept": "application/json"},
        )

    def close(self) -> None:
        self.client.close()

    def __enter__(self) -> "CmsClient":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _get(self, path: str, params: dict) -> dict:
        last: Optional[Exception] = None
        for attempt in range(self.retries + 1):
            if self.calls and self.delay:
                self._sleep(self.delay)
            self.calls += 1
            t0 = time.monotonic()
            try:
                r = self.client.get(path.lstrip("/"), params=params)
            except httpx.TransportError as e:
                last = e
                log.warning("CMS GET %s: %s (attempt %d)", path, type(e).__name__, attempt + 1)
            else:
                log.debug("CMS GET %s %s -> %d (%.1fs)", path, params or "", r.status_code,
                          time.monotonic() - t0)
                if r.status_code < 400:
                    return r.json()
                log.warning("CMS GET %s -> HTTP %d: %s", path, r.status_code, r.text[:200])
                last = CmsError(f"GET {path} -> HTTP {r.status_code}: {r.text[:200]}")
                if r.status_code < 500 and r.status_code != 429:
                    raise last
            if attempt < self.retries:
                self._sleep(2 ** attempt)
        raise CmsError(f"GET {path} failed: {last}")

    def _page(self, search: str, page: int, limit: int):
        body = self._get(self.paths["search_models"],
                         {"search": search, "page": page, "limit": min(limit, 100)})
        data = body.get("data") or {}
        rows = data.get("data") if isinstance(data, dict) else data
        if rows is None and isinstance(data, dict):
            rows = data.get("results")
        more = bool(data.get("hasNextPage")) if isinstance(data, dict) else False
        return [CmsModel.from_api(r) for r in rows or []], more

    def search_models(self, search: str, *, limit: int = 50) -> List[CmsModel]:
        """Every word of `search` must appear in model name, slug or brand name/slug."""
        return self._page(search, 1, limit)[0]

    def search_all(self, search: str, *, max_pages: int = 20) -> List[CmsModel]:
        """All pages of a search (100 per page), e.g. a whole brand's catalog."""
        out: List[CmsModel] = []
        for page in range(1, max_pages + 1):
            rows, more = self._page(search, page, 100)
            out.extend(rows)
            if not more:
                break
        return out
