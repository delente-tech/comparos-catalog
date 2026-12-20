"""Discovery from an XML sitemap of product pages (e.g. 91mobiles' mobilelist_forgoogle.xml).

The product URL is the identity; brand and a readable name come from its slug:
    https://www.91mobiles.com/lava-bold-n4-pro-4g-price-in-india  ->  Lava, "Lava Bold N4 Pro 4G"
The proper name is taken from the product page later, at raw fetch.

Source config (sources.yaml):
    type: sitemap
    url: https://.../mobilelist_forgoogle.xml
    launch_status: launched
    url_pattern: '^https://www\\.91mobiles\\.com/(?P<slug>[^/?#]+)-price-in-india$'
    exclude_slug: '(^|-)(pad|tab|tablet)(-|$)'     # optional, tablets etc.
    slug_prefixes: {ai-plus: AI+}                 # optional, brand spellings URLs can't hold
    min_results: 300                              # fewer -> alert (layout change / blocked)
"""
from __future__ import annotations

import re
from typing import List, Tuple
from xml.etree import ElementTree

from sources.listing_page import BrandResolver, Listing

_NS = re.compile(r"^\{[^}]*\}")
# Tokens kept upper-case ("FE", "GT", "XL", "5G") or with a fixed spelling.
_FIXED = {"ai+": "AI+", "iphone": "iPhone", "ipad": "iPad", "iqoo": "iQOO", "oneplus": "OnePlus", "poco": "POCO",
          "hmd": "HMD", "cmf": "CMF", "rog": "ROG", "realme": "realme", "itel": "itel", "vivo": "vivo",
          "oppo": "OPPO", "zte": "ZTE", "tcl": "TCL", "lg": "LG", "htc": "HTC"}


def locs(xml_text: str) -> List[str]:
    """<loc> values of a sitemap (namespace-agnostic). Falls back to a regex on bad XML."""
    try:
        root = ElementTree.fromstring(xml_text.encode() if isinstance(xml_text, str) else xml_text)
        return [el.text.strip() for el in root.iter() if _NS.sub("", el.tag) == "loc" and el.text]
    except ElementTree.ParseError:
        return [m.strip() for m in re.findall(r"<loc>\s*(.*?)\s*</loc>", xml_text, re.S)]


def title_from_slug(slug: str) -> str:
    out = []
    for w in slug.split("-"):
        lw = w.lower()
        if lw in _FIXED:
            out.append(_FIXED[lw])
        elif (re.fullmatch(r"\d+[a-z]", lw) or (len(lw) <= 2 and lw.isalpha())
              or re.fullmatch(r"[a-z]\d+[a-z]?", lw)):
            out.append(lw.upper())          # 5G, 12R, FE, GT, A18, X500, N4
        else:
            out.append(lw[:1].upper() + lw[1:])
    return " ".join(out)


def parse(xml_text: str, src: dict, resolver: BrandResolver) -> Tuple[List[Listing], List[str]]:
    pattern = re.compile(src["url_pattern"])
    exclude = re.compile(src["exclude_slug"], re.I) if src.get("exclude_slug") else None
    listings, warnings, unknown, excluded = [], [], [], 0
    seen = set()
    for url in locs(xml_text):
        m = pattern.match(url)
        if not m or url in seen:
            continue
        seen.add(url)
        slug = m.group("slug")
        for a, b in (src.get("slug_prefixes") or {}).items():     # e.g. ai-plus -> AI+
            if slug == a or slug.startswith(a + "-"):
                slug = b + slug[len(a):]
                break
        if exclude and exclude.search(slug):
            excluded += 1
            continue
        name = title_from_slug(slug)
        brand = resolver.resolve(name)
        if not brand:
            unknown.append(slug)
            continue
        listings.append(Listing(brand=brand, model_name=name,
                                launch_status=src.get("launch_status"), source_url=url))
    if unknown:
        warnings.append(f"{len(unknown)} with unknown brand (add to brands.yaml): " + ", ".join(unknown[:15])
                        + (" ..." if len(unknown) > 15 else ""))
    if excluded:
        warnings.append(f"{excluded} excluded by exclude_slug (tablets etc.)")
    return listings, warnings
