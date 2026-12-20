"""Official colour names for a phone, from its Smartprix page (owner decision 2026-12-15).

Smartprix lists every phone in one sitemap (sitemaps/in/mobiles.xml) and shows the colours
in its "Full Specifications" table. That table is in the page HTML (the modal only shows
it), so one plain request per phone is enough:

    div.sm-fullspecs table tr:  <td>Colors</td><td>Black, Silver, Orange</td>

Phones are matched by name with the pipeline's normalizer (RAM/storage and "5G" ignored,
"4G" kept), so "OnePlus 16" finds .../oneplus-16-ppd1gxjpt2qh. The sitemap is read once
per run. A phone not in the sitemap yet simply has no colours; it is tried again next run.
"""
from __future__ import annotations

import re
from typing import Dict, List, Optional, Tuple

from bs4 import BeautifulSoup

from core.fetcher import FetchError
from core.normalize import normalize_brand, normalize_model

SITEMAP = "https://www.smartprix.com/sitemaps/in/mobiles.xml"
_ID = re.compile(r"-ppd[a-z0-9]+/?$", re.I)          # Smartprix product id at the end
_LABELS = {"colors", "colours", "color", "colour"}


def split_colours(text: str) -> List[str]:
    text = re.sub(r"(?i)^\s*pantone\s*:\s*", "", text or "")       # "Pantone: Coal Smoke, ..."
    parts = re.split(r"\s*(?:,|/|;|\||\band\b|&)\s*", text)
    out: List[str] = []
    for p in (x.strip(" .") for x in parts):
        if p and p.lower() not in {c.lower() for c in out}:
            out.append(p)
    return out


def parse_colours(html: str) -> List[str]:
    """Colour names from a Smartprix product page ([] when the row is missing)."""
    soup = BeautifulSoup(html, "html.parser")
    for tr in soup.select("div.sm-fullspecs tr"):
        cells = tr.find_all(["td", "th"])
        if len(cells) >= 2 and cells[0].get_text(" ", strip=True).lower() in _LABELS:
            return split_colours(cells[1].get_text(" ", strip=True))
    return []


def slug_words(url: str) -> str:
    slug = _ID.sub("", url.rstrip("/").rsplit("/", 1)[-1])
    return slug.replace("-", " ")


class SmartprixColours:
    def __init__(self, fetcher, *, sitemap_url: str = SITEMAP) -> None:
        self.fetcher, self.sitemap_url = fetcher, sitemap_url
        self._urls: Optional[List[str]] = None
        self._by_brand: Dict[str, Dict[str, str]] = {}

    def _all_urls(self) -> List[str]:
        if self._urls is None:
            xml = self.fetcher.get_text(self.sitemap_url)
            self._urls = re.findall(r"<loc>\s*([^<]+?)\s*</loc>", xml)
        return self._urls

    def _index(self, brand: str) -> Dict[str, str]:
        """normalized model -> page URL, for pages whose slug mentions the brand.
        Shorter slugs first, so the base page wins over a RAM/storage variant."""
        b = normalize_brand(brand)
        if b not in self._by_brand:
            token = b.replace(" ", "-")
            idx: Dict[str, str] = {}
            urls = [u for u in self._all_urls() if f"/{token}-" in u or f"-{token}-" in u]
            for u in sorted(urls, key=len):
                words = slug_words(u)
                keys = {normalize_model(words, b)}
                first, _, rest = words.partition(" ")
                if rest and first != token:              # "xiaomi poco f8" under brand poco
                    keys.add(normalize_model(rest, b))
                for k in keys:
                    idx.setdefault(k, u)
            self._by_brand[b] = idx
        return self._by_brand[b]

    def find_page(self, brand: str, model_name: str) -> Optional[str]:
        return self._index(brand).get(normalize_model(model_name, brand))

    def lookup(self, brand: str, model_name: str) -> Tuple[List[str], Optional[str]]:
        """(colours, page URL). ([], None) when the phone isn't on Smartprix (yet)."""
        url = self.find_page(brand, model_name)
        if not url:
            return [], None
        try:
            return parse_colours(self.fetcher.get_text(url)), url
        except FetchError:
            return [], url
