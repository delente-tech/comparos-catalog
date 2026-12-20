"""Phase 6: validate cleaned products against categories/<cat>/rules.yaml + keys.yaml.

    errors   -> needs_review (an editor must look before the product is pushed)
    warnings -> stays clean; shown to editors
"""
from __future__ import annotations

import math
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Callable, List, Optional
from urllib.parse import urlsplit

from core.cleaner import SIZE_UNITS, KeySchema
from core.pipeline import load_yaml

ERROR, WARNING = "error", "warning"


@dataclass
class Issue:
    severity: str
    code: str          # type | range | required | images | price | consistency | text
    field: str         # section.key, or images / price
    message: str


@dataclass
class Validation:
    issues: List[Issue] = field(default_factory=list)
    images_checked: int = 0

    @property
    def errors(self) -> List[Issue]:
        return [i for i in self.issues if i.severity == ERROR]

    @property
    def warnings(self) -> List[Issue]:
        return [i for i in self.issues if i.severity == WARNING]

    @property
    def ok(self) -> bool:
        return not self.errors

    def add(self, severity, code, fld, message):
        self.issues.append(Issue(severity, code, fld, message))

    def to_json(self) -> dict:
        return {"ok": self.ok, "errors": len(self.errors), "warnings": len(self.warnings),
                "issues": [asdict(i) for i in self.issues], "images_checked": self.images_checked,
                "checked_at": datetime.now(timezone.utc).isoformat()}

    def summary(self) -> str:
        """One line for error_message, errors first."""
        msgs = [f"{i.field}: {i.message}" for i in self.errors + self.warnings]
        return "; ".join(msgs[:6]) + (f" (+{len(msgs) - 6} more)" if len(msgs) > 6 else "")


def _num(v) -> Optional[float]:
    try:
        f = float(v)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _fmt(x: float) -> str:
    return f"{x:g}"


class Validator:
    def __init__(self, category: str, rules: Optional[dict] = None,
                 schema: Optional[KeySchema] = None,
                 check_url: Optional[Callable[[str], int]] = None) -> None:
        self.rules = rules if rules is not None else (load_yaml(category, "rules.yaml") or {})
        self.schema = schema or KeySchema.load(category)
        self.check_url = check_url            # None = skip the reachability check

    def validate(self, clean_data: dict, *, upcoming: bool = False, name: str = "") -> Validation:
        v = Validation()
        specs = clean_data.get("specs") or {}
        get = lambda sk: ((specs.get(sk.split(".")[0]) or {}).get(sk.split(".")[1]) or {}).get("value")
        R = self.rules

        # 1. types + units, against keys.yaml
        tx = R.get("text") or {}
        placeholder = re.compile(tx["placeholder"], re.I) if tx.get("placeholder") else None
        for section, keys in specs.items():
            for key, entry in keys.items():
                f = f"{section}.{key}"
                meta = self.schema.meta(section, key)
                if meta is None:
                    v.add(ERROR, "type", f, "not a CMS key")
                    continue
                if meta.get("fill") is False:
                    v.add(ERROR, "type", f, "editor-only key must not be filled")
                    continue
                if not isinstance(entry, dict) or "value" not in entry:
                    v.add(ERROR, "type", f, "not in {value, unit} form")
                    continue
                raw_val = entry.get("value")
                val = "" if raw_val is None else str(raw_val).strip()
                if not val:
                    v.add(ERROR, "type", f, "empty value")
                elif meta["type"] == "number":
                    if _num(val) is None:
                        v.add(ERROR, "type", f, f"{val!r} is not a number")
                    want, got = meta.get("unit") or "", entry.get("unit") or ""
                    if got != want and not (want in SIZE_UNITS and got in SIZE_UNITS):
                        v.add(ERROR, "type", f, f"unit {entry.get('unit')!r}, expected {meta.get('unit')!r}")
                else:
                    if placeholder and placeholder.match(val):
                        v.add(WARNING, "text", f, f"placeholder value {val!r}")
                    if len(val) > int(tx.get("max_length", 1500)):
                        v.add(WARNING, "text", f, f"very long text ({len(val)} chars)")

        # 2. ranges
        sec_key = lambda f: ((specs.get(f.split(".")[0]) or {}).get(f.split(".")[1]) or {})
        for f, rng in (R.get("ranges") or {}).items():
            x = _num(get(f))
            if x is None:
                continue
            shown_unit = sec_key(f).get("unit") or ""
            if shown_unit in SIZE_UNITS:              # RAM / storage: compare in GB
                x_gb = x * SIZE_UNITS[shown_unit]
            else:
                x_gb = None
            lo, hi = rng.get("min"), rng.get("max")
            y = x if x_gb is None else x_gb
            if (lo is not None and y < lo) or (hi is not None and y > hi):
                unit = shown_unit or (self.schema.meta(*f.split(".")) or {}).get("unit", "")
                lim_unit = " GB" if x_gb is not None else ""
                v.add(rng.get("severity", ERROR), "range", f,
                      f"{_fmt(x)} {unit} outside {_fmt(lo)}–{_fmt(hi)}{lim_unit}".replace("  ", " "))

        # 3. required
        req_sev = (R.get("required_upcoming_severity", WARNING) if upcoming
                   else R.get("required_severity", ERROR))
        size = _num(get("display.screenSize"))
        feature_phone = size is not None and size < float(R.get("feature_phone_max_screen", 0) or 0)
        required = list(R.get("required") or [])
        if not feature_phone:
            required += list(R.get("required_smartphone") or [])
        if req_sev in ("off", "none", None, False):
            required = []                      # editors verify every draft: no "missing" notes
        for f in required:
            if not get(f):
                v.add(req_sev, "required", f, "missing")

        # 4. consistency
        for a, b in R.get("same_value") or []:
            xa, xb = _num(get(a)), _num(get(b))
            if xa is not None and xb is not None and abs(xa - xb) > 1e-6:
                v.add(ERROR, "consistency", a, f"{_fmt(xa)} differs from {b} ({_fmt(xb)})")
        h, w = _num(get("design.height")), _num(get("design.width"))
        if h and w and h < w and not re.search(r"fold|flip", name, re.I):
            v.add(WARNING, "consistency", "design.height", f"height {_fmt(h)} < width {_fmt(w)} (swapped?)")
        tol = R.get("ppi_tolerance")
        res = re.search(r"(\d{3,4})\s*[x×]\s*(\d{3,4})", get("display.screenResolution") or "")
        size, ppi = _num(get("display.screenSize")), _num(get("display.pixelDensity"))
        if tol and res and size and ppi:
            calc = math.hypot(int(res.group(1)), int(res.group(2))) / size
            if abs(calc - ppi) / calc > tol:
                v.add(WARNING, "consistency", "display.pixelDensity",
                      f"{_fmt(ppi)} ppi, but {res.group(0)} at {_fmt(size)}\" is {calc:.0f} ppi")

        # 5. price
        pr = R.get("price") or {}
        price = _num(clean_data.get("launch_price"))
        if price is None or price == 0:
            if not upcoming and pr.get("missing_launched") not in (None, False, "off", "none"):
                v.add(pr["missing_launched"], "price", "price", "launch price missing")
        elif price < pr.get("min", 0) or price > pr.get("max", float("inf")):
            v.add(ERROR, "price", "price", f"₹{price:,.0f} outside ₹{pr.get('min', 0):,}–₹{pr.get('max'):,}")

        # 6. images
        im = R.get("images") or {}
        images = [u for u in clean_data.get("images") or [] if isinstance(u, str)]
        schemes = im.get("allowed_schemes") or ["https"]
        bad = [u for u in images if urlsplit(u).scheme not in schemes or not urlsplit(u).netloc]
        for u in bad:
            v.add(ERROR, "images", "images", f"not an {'/'.join(schemes)} URL: {u[:80]}")
        good = [u for u in images if u not in bad]
        if len(good) < im.get("min_count", 1):
            v.add(WARNING if upcoming else ERROR, "images", "images",
                  f"{len(good)} usable image(s), need {im.get('min_count', 1)}")
        n = int(im.get("check_reachable", 0))
        if self.check_url and n:
            for u in good[:n]:
                code = self.check_url(u)
                v.images_checked += 1
                if not (200 <= code < 300):
                    v.add(ERROR, "images", "images",
                          f"image not reachable (HTTP {code or 'network error'}): {u[:80]}")
        return v
