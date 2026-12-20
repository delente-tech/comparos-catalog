"""Phase 3: does a discovered product already exist in the CMS?

Match order (plan): exact brand + model -> alsoKnownAs alias -> fuzzy.

  exact   same brand, and the model names agree once normalized and compacted
          ("Reno17" == "Reno 17", "Pro Plus" == "Pro+"), comparing CMS name, slug and old slugs
  alias   same brand, one of the CMS product's alsoKnownAs names agrees
  fuzzy   same brand, very similar name but not provably the same -> needs_review

Outcomes:
  exists        matched; nothing changed
  needs_update  matched, CMS says upcoming, source says launched
  new           no match
  needs_review  close but uncertain (fuzzy hit with the same model number, or 4G vs 5G conflict)
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Iterable, List, Optional, Set

from core import db
from core.cms import CmsClient, CmsModel
from core.normalize import normalize_brand, normalize_model
from sources.listing_page import BrandResolver

# Words that make a different phone, not a spelling variant: "X500 Pro" != "X500 Pro Max".
VARIANT_WORDS = {"pro", "max", "plus", "+", "ultra", "lite", "mini", "fe", "neo", "prime",
                 "power", "play", "fold", "flip", "edge"}
FUZZY_THRESHOLD = 0.85
_NET = re.compile(r"\b([45])g\b", re.I)


@dataclass
class MatchResult:
    outcome: str                      # db.EXISTS | db.NEEDS_UPDATE | db.NEW | db.NEEDS_REVIEW
    method: Optional[str] = None      # exact | alias | fuzzy
    cms: Optional[CmsModel] = None
    candidates: List[CmsModel] = field(default_factory=list)
    reason: str = ""


def compact(norm: str) -> str:
    """Spacing- and plus-insensitive key: 'reno 17 pro plus' -> 'reno17pro+'."""
    s = re.sub(r"\bplus\b", "+", norm)
    return re.sub(r"\s+", "", s)


def _keys(name: str, brands: Iterable[str]) -> Set[str]:
    """Compact keys for a name with each candidate brand prefix stripped (and none)."""
    out = set()
    for b in [*brands, ""]:
        n = normalize_model(name, b)
        if n:
            out.add(compact(n))
    return out


def _slug_name(slug: str) -> str:
    s = re.sub(r"-price-in-india$", "", slug or "")
    return s.replace("-", " ").replace("_", " ")


def _network(name: str) -> Optional[str]:
    m = _NET.search(name or "")
    return m.group(1) if m else None


def _same_but_network(a: str, b: str) -> bool:
    """Normalised names equal except one ends in a 4g token ('redmi note 17 4g' vs 'redmi note 17')."""
    strip = lambda x: compact(re.sub(r"\b4g\b", " ", x))
    return a != b and strip(a) == strip(b)


def model_codes(norm: str) -> List[str]:
    """The model-number part of a name: each number plus letters stuck to it, ignoring
    spaces and 4G/5G. 'reno 17 5g' -> ['17'], 'galaxy a08' -> ['08'], 'x500 pro' -> ['500pro'],
    'spark 50s' -> ['50s'], 'find x10 e' -> ['10e'].
    A single series letter stuck to the number counts too (owner rule): 'x500 pro' vs
    'y500 pro', 'galaxy m08' vs 'galaxy f08' are different phones -> '@x', '@m' added."""
    base = _NET.sub(" ", norm or "")
    codes = re.findall(r"\d+[a-z+]*", compact(base))
    series = ["@" + t[0] for t in base.split() if re.fullmatch(r"[a-z]\d+[a-z+]*", t)]
    return codes + series


def _different_model(a: str, b: str) -> bool:
    """Different model numbers = different phones: Reno17 vs Reno7, A18 vs A08, X500 vs X50
    (owner rule, 2026-12-15). Only names with the SAME model number can be in doubt."""
    return model_codes(a) != model_codes(b)


def _tokens(norm: str) -> List[str]:
    return re.sub(r"\bplus\b", "+", norm).replace("+", " + ").split()


def _variant_diff(a: str, b: str) -> bool:
    """True when the names differ by a variant word (Pro vs Pro Max), i.e. different phones."""
    ta, tb = set(_tokens(a)), set(_tokens(b))
    diff = ta ^ tb
    return bool(diff) and diff <= VARIANT_WORDS


class Matcher:
    def __init__(self, client: CmsClient, resolver: BrandResolver) -> None:
        self.client = client
        self.resolver = resolver
        self._catalog: dict = {}

    # -- brand -------------------------------------------------------------
    def _canon_brand(self, brand: str) -> str:
        return normalize_brand(self.resolver.resolve(brand) or brand)

    def _same_brand(self, our_brand: str, cms: CmsModel) -> bool:
        ours = self._canon_brand(our_brand)
        for b in (cms.brand_name, cms.brand_slug.replace("-", " ")):
            if b and self._canon_brand(b) == ours:
                return True
        return False

    # -- candidate search ----------------------------------------------------
    def brand_catalog(self, brand: str) -> List[CmsModel]:
        """Every CMS model of this brand (any of its spellings / sub-brands), fetched once
        per run. Needed because CMS search does not look inside alsoKnownAs, and the fuzzy
        step needs look-alikes the word search can't return."""
        key = self._canon_brand(brand)
        if key not in self._catalog:
            seen, out = set(), []
            for term in self.resolver.names_for(brand):
                if len(term) < 3:          # "mi" would match half the catalog
                    continue
                for m in self.client.search_all(term):
                    if m.id not in seen and self._same_brand(brand, m):
                        seen.add(m.id)
                        out.append(m)
            self._catalog[key] = out
        return self._catalog[key]

    def _search(self, brand: str, model_name: str, norm: str) -> List[CmsModel]:
        """Cheap word searches first (the model words, then letters/digits split:
        "reno17" -> "reno 17"); if neither finds an exact match, fall back to the brand's
        whole catalog for the alias and fuzzy steps."""
        queries = [norm]
        split = re.sub(r"(?<=[a-z])(?=\d)|(?<=\d)(?=[a-z]{2,})", " ", norm)
        if split != norm:
            queries.append(split)
        seen, out = set(), []

        def add(models):
            for m in models:
                if m.id not in seen:
                    seen.add(m.id)
                    out.append(m)

        for q in queries:
            add(self.client.search_models(q))
            if self._exact_hits(brand, model_name, out)[0]:
                return out
        add(self.brand_catalog(brand))
        return out

    def _exact_hits(self, brand: str, model_name: str, cands: List[CmsModel]):
        brands = [brand, self._canon_brand(brand)]
        ours = _keys(model_name, brands)
        exact, alias = [], []
        for c in cands:
            if not self._same_brand(brand, c):
                continue
            cb = [c.brand_name, c.brand_slug.replace("-", " "), *brands]
            theirs = _keys(c.name, cb)
            for s in [c.slug, *c.old_slugs]:
                theirs |= _keys(_slug_name(s), cb)
            if ours & theirs:
                exact.append(c)
                continue
            for aka in re.split(r"[,/;|]", c.also_known_as or ""):
                if aka.strip() and ours & _keys(aka, cb):
                    alias.append(c)
                    break
        return exact, alias

    # -- public --------------------------------------------------------------
    def match(self, brand: str, model_name: str, launch_status: Optional[str]) -> MatchResult:
        norm = normalize_model(model_name, brand)
        cands = self._search(brand, model_name, norm)
        exact, alias = self._exact_hits(brand, model_name, cands)

        for method, hits in (("exact", exact), ("alias", alias)):
            if not hits:
                continue
            if len(hits) > 1:
                # "X 5G" matches CMS "X 5G" and plain "X" (5G is ignored in names): take the one
                # whose 4G/5G word agrees with ours. Still several -> it is on the site anyway:
                # exists, never a new draft (owner, 2026-12-15).
                same_net = [h for h in hits if _network(h.name) == _network(model_name)]
                if len(same_net) == 1:
                    hits = same_net
                else:
                    return MatchResult(db.EXISTS, method, hits[0], hits,
                                       reason=f"{len(hits)} CMS products match by {method}: "
                                              + ", ".join(f"{h.name} ({h.id})" for h in hits[:4]))
            cms = hits[0]
            ours_net, their_net = _network(model_name), _network(cms.name)
            if ours_net and their_net and ours_net != their_net:
                return MatchResult(db.NEEDS_REVIEW, method, cms, hits,
                                   reason=f"{ours_net}G vs {their_net}G: maybe a different phone")
            if launch_status == "launched" and cms.upcoming:
                return MatchResult(db.NEEDS_UPDATE, method, cms,
                                   reason="CMS has it as upcoming; source says launched")
            return MatchResult(db.EXISTS, method, cms)

        close = []
        for c in cands:
            if not self._same_brand(brand, c):
                continue
            theirs = normalize_model(c.name, c.brand_name) or normalize_model(c.name)
            if _variant_diff(norm, theirs) or _different_model(norm, theirs):
                continue
            ours_net, their_net = _network(model_name), _network(c.name)
            if ours_net and their_net and ours_net != their_net:
                continue            # "X 4G" vs "X 5G": different phones (decided 2026-12-14)
            if _same_but_network(norm, theirs):
                # "X 4G" vs plain "X" (either side): same phone (owner, 2026-12-15), like "X" vs "X 5G"
                if launch_status == "launched" and c.upcoming:
                    return MatchResult(db.NEEDS_UPDATE, "network", c, [c],
                                       reason="CMS has it as upcoming; source says launched")
                return MatchResult(db.EXISTS, "network", c, [c],
                                   reason=f"{model_name} = CMS {c.name!r} (4G written on one side only)")
            score = SequenceMatcher(None, compact(norm), compact(theirs)).ratio()
            if score >= FUZZY_THRESHOLD:
                close.append((score, c))
        if close:
            close.sort(key=lambda x: -x[0])
            names = ", ".join(f"{c.name} ({s:.2f})" for s, c in close[:3])
            return MatchResult(db.NEEDS_REVIEW, "fuzzy", close[0][1], [c for _, c in close],
                               reason=f"similar CMS products: {names}")
        return MatchResult(db.NEW)
