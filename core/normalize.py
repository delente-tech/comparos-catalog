"""Name normalization used for the product_ingest unique key and DB matching.

Rules (from the plan, amended 2026-12-14):
  - lowercase
  - drop 5G, RAM/storage variants, colours and anything in brackets
  - KEEP "4G": brands sell 4G and 5G versions as different phones (Redmi Note 17 4G is
    upcoming while the 5G has launched), so "X 4G" and "X" / "X 5G" are different products.
    5G is the default and is dropped, because sources disagree on writing it
    ("OPPO F35 Pro" on a list page, "oppo-f35-pro-5g" in its URL).
  - KEEP variant words: Pro, Plus, +, Ultra, Lite, Max, Mini, FE
"""
from __future__ import annotations

import re

COLOURS = {
    "black", "white", "blue", "green", "red", "purple", "violet", "pink", "gold",
    "silver", "grey", "gray", "yellow", "orange", "titanium", "graphite", "midnight",
    "starlight", "cream", "lavender", "mint", "bronze", "teal", "cyan", "beige",
    "phantom", "cosmic", "aurora", "ocean", "forest", "sky", "space", "jade", "coral",
}

_BRACKETS = re.compile(r"[\(\[\{].*?[\)\]\}]")
_MEMORY = re.compile(r"\b\d+\s*(?:gb|tb)(?:\s*(?:ram|rom|storage))?\b(?:\s*[/+]\s*\d+\s*(?:gb|tb))?")
_NETWORK = re.compile(r"\b[45]g\b")      # any network word (bracket detection)
_DROP_NETWORK = re.compile(r"\b5g\b")     # the one that is dropped from names
_PLUS = re.compile(r"\s*\+")
_NON_ALNUM = re.compile(r"[^a-z0-9+ ]+")
_SPACES = re.compile(r"\s+")


def _bracket(m: "re.Match[str]") -> str:
    """Drop bracket groups holding variant info; keep ones that are part of the
    model name, e.g. "Nothing Phone (3)" -> "phone 3"."""
    inner = m.group(0)[1:-1]
    words = set(re.findall(r"[a-z]+", inner))
    if "," in inner or "/" in inner or _MEMORY.search(inner) or _NETWORK.search(inner) \
            or words & COLOURS:
        return " 4g " if re.search(r"\b4g\b", inner) else " "     # "(4G, 6GB)" keeps 4g
    return f" {inner} "


def normalize_brand(brand: str) -> str:
    return _SPACES.sub(" ", brand.strip().lower())


def normalize_model(name: str, brand: str = "") -> str:
    s = name.lower()
    s = _BRACKETS.sub(_bracket, s)
    b = normalize_brand(brand) if brand else ""
    if b and s.strip().startswith(b + " "):
        s = s.strip()[len(b):]
    s = _MEMORY.sub(" ", s)
    s = _DROP_NETWORK.sub(" ", s)
    s = _PLUS.sub("+", s)            # "Note 13 Pro +" -> "note 13 pro+"
    s = _NON_ALNUM.sub(" ", s)
    words = s.split()
    # Only strip colours at the END: "Phantom" is also a Tecno model name.
    while len(words) > 1 and words[-1] in COLOURS:
        words.pop()
    return " ".join(words).strip()
