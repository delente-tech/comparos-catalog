"""Official brand pages: find a product's spec page and extract raw specs, images, price.

Driven by categories/<cat>/brand_sites.yaml, one entry per brand:

    oppo:
      find:
        sitemap: https://www.oppo.com/in/sitemap.xml        # optional
        url_pattern: '^https://www\\.oppo\\.com/in/smartphones/[^/]+/(?P<slug>[^/]+)/specs/$'
        url_template: https://www.vivo.com/in/products/param/{slug}   # optional fallback:
                                                            # tried with slugs built from the name
      verify_name: {selector: "div.product-nav-bar", attr: data-name}  # optional page check
      spec:                                    # CSS selectors on the spec page
        section: div.param-detail-item
        section_title: .item-left-heading
        row: div.item-right-list
        label: p.key
        value: p.value
      pages:                                   # extra pages, derived from the spec URL
        overview: {replace: ["specs/", ""]}    #   ...by string replace
        gallery: {template: "https://.../picture/{slug}"}  # ...or from the slug
      images:                                  # first source that yields images wins per entry
        - {page: overview, meta: "og:image"}
        - {page: gallery, selector: 'img[src*="Picture_library"]', attr: src}
      price:
        - {page: overview, regex: '₹\\s?([\\d,]+)'}

Only static HTML is read. Brands whose pages need JavaScript get no entry for now.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from core.fetcher import FetchError
from core.normalize import normalize_model

MIN_ROWS = 20   # fewer spec rows than this -> page is not a real spec sheet

_BLOCK = ("p", "li", "div", "tr", "h1", "h2", "h3", "h4", "h5", "h6")


class NotFound(Exception):
    pass


def name_key(text: str, brand: str = "") -> str:
    """Compact comparison key for names and URL slugs: 'Find X10 Pro Max' / 'find-x10-pro-max'
    -> 'findx10promax'; trailing 5G/4G dropped ('t1pro5g' -> 't1pro')."""
    n = normalize_model(text.replace("-", " ").replace("_", " "), brand)
    k = re.sub(r"\s+", "", re.sub(r"\bplus\b", "+", n))
    return re.sub(r"[45]g$", "", k)


def slug_candidates(model_name: str, brand: str) -> List[str]:
    words = normalize_model(model_name, brand).split()
    if not words:
        return []
    dashed, joined = "-".join(words), "".join(words)
    out = [dashed, joined, dashed + "-5g", joined + "5g"]
    return list(dict.fromkeys(out))


def clean_text(el) -> str:
    """Text with block elements and <br> as line breaks, inline tags joined, spaces tidied."""
    if el is None:
        return ""
    el = BeautifulSoup(str(el), "html.parser")
    # Nested tables (91mobiles' per-lens camera table): header row + one line per row,
    # "Primary: MP: 50 MP; Lens Features: Wide Angle; Aperture: f/1.68".
    for table in el.find_all("table")[::-1]:
        grid = [[re.sub(r"\s+", " ", c.get_text(" ", strip=True)) for c in tr.find_all(["th", "td"])]
                for tr in table.find_all("tr")]
        grid = [r for r in grid if any(r)]
        lines = []
        if grid:
            head, prev = grid[0], ""
            for r in grid[1:]:
                first = r[0] or prev          # blank first cell continues the line above
                prev = first
                if len(head) == 2:            # two columns: "5G bands: FDD N1 / N2"
                    lines.append(f"{first}: {r[1]}" if len(r) > 1 and r[1] else first)
                    continue
                pairs = [f"{h}: {v}" for h, v in zip(head[1:], r[1:]) if v]
                lines.append(f"{first}: " + "; ".join(pairs) if pairs else first)
        table.replace_with("\n" + "\n".join(lines) + "\n")
    for br in el.find_all("br"):
        br.replace_with("\n")
    for b in el.find_all(_BLOCK):
        b.insert(0, "\n")
        b.append("\n")
    lines = [re.sub(r"[ \t\xa0]+", " ", ln).strip() for ln in el.get_text("").split("\n")]
    return "\n".join(ln for ln in lines if ln)


@dataclass
class RawProduct:
    spec_url: str
    sections: List[dict] = field(default_factory=list)   # [{title, rows: [{label, value}]}]
    images: List[str] = field(default_factory=list)
    price: Optional[int] = None
    page_name: Optional[str] = None
    missing: List[str] = field(default_factory=list)

    @property
    def row_count(self) -> int:
        return sum(len(s["rows"]) for s in self.sections)

    def to_json(self, source: str) -> dict:
        return {
            "source": source,
            "spec_url": self.spec_url,
            "page_name": self.page_name,
            "fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "row_count": self.row_count,
            "sections": self.sections,
            "images": self.images,
            "launch_price": self.price,
            "missing": self.missing,
        }


def parse_specs(html: str, spec_cfg: dict) -> List[dict]:
    soup = BeautifulSoup(html, "html.parser")
    # <sup> holds footnote markers ("Design³"); drop them.
    for t in soup(["script", "style", "noscript", "template", "sup"]):
        t.decompose()
    sections = []
    for sec in soup.select(spec_cfg["section"]):
        title = clean_text(sec.select_one(spec_cfg["section_title"])).replace("\n", " ")
        rows, notes = [], []
        drop = [re.compile(d, re.I) for d in spec_cfg.get("drop_lines") or []]
        pending = None   # a label-only row ("Resolution") labels the value-only row after it
        for row in sec.select(spec_cfg["row"]):
            label = clean_text(row.select_one(spec_cfg["label"])).replace("\n", " ")
            value = clean_text(row.select_one(spec_cfg["value"]))
            if drop:   # UI text such as "Expand" / "View Details"
                value = "\n".join(ln for ln in value.split("\n") if not any(d.search(ln) for d in drop))
            if not value:
                pending = label or None
                continue
            if value.startswith("*"):        # disclaimer row, not a spec
                notes.append(value)
                continue
            if not label and not pending and rows:
                # value-only row with no label: detail of the row above (91mobiles band tables)
                rows[-1]["value"] += "\n" + value
                continue
            rows.append({"label": label or pending or title, "value": value})
            pending = None
        if rows:
            sections.append({"title": title, "rows": rows, **({"notes": notes} if notes else {})})
    return sections


def _page_name(html: str, cfg: Optional[dict]) -> Optional[str]:
    if not cfg:
        return None
    if cfg.get("ld_json"):
        v = ld_get(ld_product(html), cfg["ld_json"])
        return str(v).strip() or None if v else None
    el = BeautifulSoup(html, "html.parser").select_one(cfg["selector"])
    if el is None:
        return None
    return (el.get(cfg["attr"]) if cfg.get("attr") else el.get_text(" ", strip=True)) or None


def ld_product(html: str) -> dict:
    """First schema.org Product object in the page's JSON-LD, or {}."""
    import json
    for tag in BeautifulSoup(html, "html.parser").select('script[type="application/ld+json"]'):
        try:
            data = json.loads(tag.string or "")
        except ValueError:
            continue
        stack = data if isinstance(data, list) else [data]
        while stack:
            o = stack.pop(0)
            if isinstance(o, dict):
                if o.get("@type") == "Product":
                    return o
                stack.extend(o.get("@graph") or [])
    return {}


def ld_get(obj, path: str):
    for part in path.split("."):
        if not isinstance(obj, dict):
            return None
        obj = obj.get(part)
    return obj


class BrandSite:
    def __init__(self, brand: str, cfg: dict, get_text: Callable[[str], str]) -> None:
        self.brand = brand
        self.cfg = cfg
        self.get_text = get_text
        self._sitemap: Optional[Dict[str, str]] = None   # name_key -> url

    # -- finding the spec page ----------------------------------------------
    def _sitemap_urls(self) -> List[str]:
        url = self.cfg["find"].get("sitemap")
        if not url:
            return []
        xml = self.get_text(url)
        locs = re.findall(r"<loc>\s*([^<]+?)\s*</loc>", xml)
        if "<sitemapindex" in xml[:2000]:
            child_re = re.compile(self.cfg["find"].get("child_sitemap_pattern", "."))
            out = []
            for child in [c for c in locs if child_re.search(c)][:5]:
                out += re.findall(r"<loc>\s*([^<]+?)\s*</loc>", self.get_text(child))
            return out
        return locs

    def sitemap_index(self) -> Dict[str, str]:
        if self._sitemap is None:
            pat = re.compile(self.cfg["find"]["url_pattern"])
            idx: Dict[str, str] = {}
            for u in self._sitemap_urls():
                m = pat.search(u)
                if m:
                    idx.setdefault(name_key(m.group("slug"), self.brand), u)
            self._sitemap = idx
        return self._sitemap

    def find(self, model_name: str):
        """Returns (spec_url, html, slug). Raises NotFound."""
        want = name_key(model_name, self.brand)
        url = self.sitemap_index().get(want)
        if url:
            html = self.get_text(url)
            slug = re.compile(self.cfg["find"]["url_pattern"]).search(url).group("slug")
            return url, html, slug
        tmpl = self.cfg["find"].get("url_template")
        if tmpl:
            for slug in slug_candidates(model_name, self.brand):
                url = tmpl.format(slug=slug)
                try:
                    html = self.get_text(url)
                except FetchError:
                    continue
                name = _page_name(html, self.cfg.get("verify_name"))
                if self.cfg.get("verify_name") and (not name or name_key(name, self.brand) != want):
                    continue   # soft 404 or a different phone
                return url, html, slug
        raise NotFound(f"no spec page for {model_name!r} on {self.brand} site")

    # -- extraction ------------------------------------------------------------
    def _extra_page_url(self, name: str, spec_url: str, slug: str) -> Optional[str]:
        p = (self.cfg.get("pages") or {}).get(name)
        if not p:
            return None
        if "template" in p:
            return p["template"].format(slug=slug)
        old, new = p["replace"]
        return spec_url.replace(old, new)

    def fetch(self, model_name: str, url: Optional[str] = None) -> RawProduct:
        """`url`: the product page is already known (e.g. the 91mobiles link saved at discovery)."""
        if url:
            html = self.get_text(url)
            m = re.search(self.cfg["find"].get("url_pattern", "$^"), url)
            spec_url, slug = url, (m.group("slug") if m else "")
        else:
            spec_url, html, slug = self.find(model_name)
        raw = RawProduct(spec_url, page_name=_page_name(html, self.cfg.get("page_name") or self.cfg.get("verify_name")))
        raw.sections = parse_specs(html, self.cfg["spec"])

        pages: Dict[str, Optional[str]] = {"spec": html}
        want = name_key(model_name, self.brand)

        def page(name: str) -> Optional[str]:
            if name not in pages:
                url = self._extra_page_url(name, spec_url, slug)
                try:
                    pages[name] = self.get_text(url) if url else None
                except FetchError:
                    pages[name] = None
                strip = ((self.cfg.get("pages") or {}).get(name) or {}).get("verify_title")
                if pages[name] and strip:
                    # Brand sites sometimes link a page of a different phone
                    # (vivo's picture/v80 shows the V80 Lite). Reject it.
                    t = BeautifulSoup(pages[name], "html.parser").title
                    title = re.sub(strip, "", t.get_text(" ", strip=True) if t else "", flags=re.I)
                    if name_key(title, self.brand) != want:
                        raw.missing.append(f"{name} page shows {title!r}")
                        pages[name] = None
            return pages[name]

        for src in self.cfg.get("images") or []:
            h = page(src.get("page", "spec"))
            if not h:
                continue
            soup = BeautifulSoup(h, "html.parser")
            if src.get("ld_json"):
                v = ld_get(ld_product(h), src["ld_json"])
                found = v if isinstance(v, list) else [v]
                found = [x.get("url") if isinstance(x, dict) else x for x in found]
            elif src.get("meta"):
                found = [m.get("content") for m in soup.select(f'meta[property="{src["meta"]}"]')]
            elif src.get("regex"):
                found = list(dict.fromkeys(re.findall(src["regex"], h)))
            else:
                attr = src.get("attr", "src")
                found = [i.get(attr) or i.get("data-src") for i in soup.select(src["selector"])]
            base = self._extra_page_url(src.get("page", "spec"), spec_url, slug) or spec_url
            for u in found:
                if u:
                    u = urljoin(base, u)
                    if u not in raw.images:
                        raw.images.append(u)

        for src in self.cfg.get("price") or []:
            h = page(src.get("page", "spec"))
            if src.get("ld_json"):
                v = ld_get(ld_product(h or ""), src["ld_json"])
                if v not in (None, "", 0, "0"):
                    raw.price = int(float(str(v).replace(",", "")))
                    break
                continue
            m = re.search(src["regex"], h or "")
            if m:
                raw.price = int(m.group(1).replace(",", ""))
                break

        if raw.row_count < MIN_ROWS:
            raw.missing.append(f"specs ({raw.row_count} rows)")
        if not raw.images:
            raw.missing.append("images")
        if raw.price is None:
            raw.missing.append("launch_price")
        return raw
