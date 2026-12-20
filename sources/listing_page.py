"""Generic, config-driven parser for "list of products" pages.

A source entry in categories/<cat>/sources.yaml looks like:

    - name: some_upcoming_list
      type: listing_page
      url: https://example.com/upcoming-phones
      launch_status: upcoming          # default for every item on this page
      selectors:                       # CSS selectors (BeautifulSoup .select)
        item: "div.product-card"       # one element per product (required)
        name: "h3 a"                   # product name inside item (required)
        brand: ".brand"                # optional; else inferred from name via brands.yaml
        launch_date: ".launch-date"    # optional; free text, parsed leniently
        link: "h3 a"                   # optional; href, made absolute
        status: ".badge"               # optional; text mapped through status_map
      status_map: {"coming soon": upcoming, "launched": launched}

Only brand, model name, launch status, launch date and link are extracted.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from typing import Dict, List, Optional
from urllib.parse import urljoin

from bs4 import BeautifulSoup


@dataclass(frozen=True)
class Listing:
    brand: str
    model_name: str
    launch_status: Optional[str] = None
    launch_date: Optional[date] = None
    source_url: Optional[str] = None


class BrandResolver:
    """Maps a product name to its brand using brands.yaml:

        brands:
          Samsung: [samsung]
          Xiaomi:  [xiaomi, redmi, mi]     # sub-brand prefixes
          OnePlus: [oneplus, one plus]
    """

    def __init__(self, brands: Dict[str, List[str]]) -> None:
        pairs = []
        for canonical, prefixes in brands.items():
            for p in [canonical, *(prefixes or [])]:
                pairs.append((p.lower(), canonical))
        # longest prefix first so "one plus" wins over "one"
        self._pairs = sorted(set(pairs), key=lambda x: -len(x[0]))

    def names_for(self, brand: str) -> List[str]:
        """Canonical name + prefixes for a brand (any spelling of it), e.g. xiaomi -> [xiaomi, redmi, mi]."""
        canon = (self.resolve(brand) or brand).lower()
        return sorted({p for p, c in self._pairs if c.lower() == canon} | {canon}, key=len, reverse=True)

    def resolve(self, name: str) -> Optional[str]:
        n = re.sub(r"\s+", " ", name.strip().lower())
        for prefix, canonical in self._pairs:
            if n == prefix or n.startswith(prefix + " "):
                return canonical
        return None


_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
_DMY = re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)?[\s\-/]+([a-z]{3,9})\.?,?[\s\-/]+(\d{4})\b")
_MDY = re.compile(r"\b([a-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})\b")
_MY = re.compile(r"\b([a-z]{3,9})\.?,?\s+(\d{4})\b")
_ISO = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")


def parse_launch_date(text: Optional[str]) -> Optional[date]:
    """Lenient: '20 Dec 2026', 'December 20, 2026', '2026-12-20', 'Dec 2026'
    (month-only -> 1st of month). Returns None if nothing recognisable."""
    if not text:
        return None
    t = text.lower()
    try:
        m = _ISO.search(t)
        if m:
            return date(int(m[1]), int(m[2]), int(m[3]))
        m = _DMY.search(t)
        if m and m[2][:3] in _MONTHS:
            return date(int(m[3]), _MONTHS[m[2][:3]], int(m[1]))
        m = _MDY.search(t)
        if m and m[1][:3] in _MONTHS:
            return date(int(m[3]), _MONTHS[m[1][:3]], int(m[2]))
        m = _MY.search(t)
        if m and m[1][:3] in _MONTHS:
            return date(int(m[2]), _MONTHS[m[1][:3]], 1)
    except ValueError:
        return None
    return None


def _text(el) -> str:
    return re.sub(r"\s+", " ", el.get_text(" ", strip=True)) if el is not None else ""


def parse(html: str, source: dict, resolver: BrandResolver, base_url: Optional[str] = None
          ) -> tuple[List[Listing], List[str]]:
    """Returns (listings, warnings). Items whose brand can't be resolved are skipped
    with a warning so unknown brands surface instead of being guessed."""
    sel = source["selectors"]
    base = base_url or source["url"]
    default_status = source.get("launch_status")
    status_map = {k.lower(): v for k, v in (source.get("status_map") or {}).items()}
    soup = BeautifulSoup(html, "html.parser")

    out: List[Listing] = []
    warnings: List[str] = []
    seen = set()
    for item in soup.select(sel["item"]):
        name = _text(item.select_one(sel["name"]))
        if not name:
            continue
        brand = _text(item.select_one(sel["brand"])) if sel.get("brand") else ""
        brand = (resolver.resolve(brand) or brand) if brand else resolver.resolve(name)
        if not brand:
            warnings.append(f"unknown brand for {name!r}; add it to brands.yaml")
            continue

        status = default_status
        if sel.get("status"):
            raw = _text(item.select_one(sel["status"])).lower()
            status = next((v for k, v in status_map.items() if k in raw), status)

        link = None
        if sel.get("link"):
            a = item.select_one(sel["link"])
            if a is not None and a.get("href"):
                link = urljoin(base, a["href"])

        d = parse_launch_date(_text(item.select_one(sel["launch_date"]))) \
            if sel.get("launch_date") else None

        key = (brand.lower(), name.lower())
        if key in seen:
            continue
        seen.add(key)
        out.append(Listing(brand=brand, model_name=name, launch_status=status,
                           launch_date=d, source_url=link))
    return out, warnings
