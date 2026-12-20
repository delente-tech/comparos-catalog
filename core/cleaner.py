"""Phase 5, step 1: map raw source rows to CMS spec keys with rules (no AI).

Output (clean_data["specs"]) matches MobileModels.specs:
    {section: {key: {"value": str, "unit": str}}}
Number keys (keys.yaml type: number) get a bare number as value and their unit;
text keys keep the source text. Rows the rules can't place are returned as `unmapped`
for the AI step (core/ai_fill.py).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import yaml

CATEGORIES_DIR = Path(__file__).resolve().parent.parent / "categories"

# Unit spellings found in source text, per CMS unit.
UNIT_WORDS = {
    "inch": [r"inch(?:es)?", r'"', r"″"], "mAh": [r"mAh"], "GB": [r"GB"], "MB": [r"MB"], "TB": [r"TB"], "MP": [r"MP"],
    "Hz": [r"Hz"], "ppi": [r"ppi"], "nits": [r"nits?"], "g": [r"grams?", r"g\b"],
    "mm": [r"mm"], "percent": [r"%", r"percent"], "G": [r"G\b"], "hours": [r"hours?", r"hrs?"],
    "W": [r"W\b"],
}
_NUM = r"(\d{1,3}(?:,\d{3})+(?![\d.])|\d+(?:[.,]\d+)?)"   # "1,166,097" stays one number
SETUP = {1: "Single", 2: "Dual", 3: "Triple", 4: "Quad", 5: "Penta"}


def camel(label: str) -> str:
    """CMS toCamelCase after removeBracketsKeepContent: 'SIM Slot(s)' -> 'simSlotS'."""
    words = re.findall(r"[A-Za-z0-9]+", re.sub(r"[()]", " ", label))
    if not words:
        return ""
    return words[0].lower() + "".join(w[:1].upper() + w[1:].lower() for w in words[1:])


# GB keys (RAM, storage) may be written in MB or TB; the CMS has all three units.
SIZE_UNITS = {"MB": 1 / 1024, "GB": 1, "TB": 1024}


def parse_number(text: str, unit: Optional[str]) -> Optional[str]:
    """Number in `text` for `unit`: prefer one written with that unit ("16.74 cm (6.59")"
    with unit inch -> 6.59), else the first number. Returns a plain string, e.g. "6.59"."""
    if not text:
        return None
    if unit in ("hours", "minutes"):
        d = parse_duration(text, unit)
        if d is not None:
            return d
    if not unit:   # unit-less scores: "3.9M+" -> 3900000, "850K" -> 850000
        m = re.search(r"(\d+(?:\.\d+)?)\s*([MK])\b", text)
        if m:
            return _fmt(str(round(float(m.group(1)) * (1e6 if m.group(2) == "M" else 1e3))))
    for w in UNIT_WORDS.get(unit or "", []):
        m = re.search(_NUM + r"\s*" + w, text, re.I)
        if m:
            return _fmt(m.group(1))
    m = re.search(_NUM, text)
    return _fmt(m.group(1)) if m else None


def parse_duration(text: str, unit: str) -> Optional[str]:
    """"16h 09m" -> "16.15" (hours), "2h 23m 53s" -> "144" (minutes). None unless the text
    is written as h / m / s parts (plain "95 minutes" is left to the normal number rule)."""
    if not re.search(r"\d+\s*h\b|\d+\s*h\s*\d|\d+\s*m\s*\d+\s*s\b|\d+\s*m\b", text, re.I):
        return None
    part = lambda u: int((re.search(r"(\d+)\s*" + u + r"(?![a-z])", text, re.I) or [0, 0])[1])
    mins = part("h") * 60 + part("m") + part("s") / 60.0
    if not mins:
        return None
    n = round(mins / 60.0, 2) if unit == "hours" else round(mins)
    return _fmt(str(n))


def _fmt(n: str) -> str:
    n = n.replace(",", "") if re.fullmatch(r"\d{1,3}(,\d{3})+", n) else n.replace(",", ".")
    return n[:-2] if n.endswith(".0") else n


def as_number(v):
    """"6.78" -> 6.78, "2000" -> 2000, 12.0 -> 12; None if not a plain number."""
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        f = float(v)
    else:
        try:
            f = float(str(v).strip())
        except (TypeError, ValueError):
            return None
    return int(f) if f.is_integer() else f


def to_text(value: str) -> str:
    lines = [ln.strip() for ln in value.split("\n") if ln.strip()]
    return ("; " if any(":" in ln for ln in lines) else ", ").join(lines)


def parse_lenses(value: str) -> List[dict]:
    """'Primary: MP: 50 MP; Lens Features: Wide Angle; Aperture: f/1.68' (one line per lens)."""
    lenses = []
    for line in value.split("\n"):
        role, _, rest = line.partition(":")
        if not rest:
            continue
        fields = {}
        for part in rest.split(";"):
            k, _, v = part.partition(":")
            if v.strip():
                fields[k.strip().lower()] = v.strip()
            elif re.search(r"\d\s*MP\b", k, re.I) and "mp" not in fields:
                fields["mp"] = k.strip()          # "Primary: 13 MP" (single camera, no MP: field)
        lenses.append({"role": role.strip(), **fields})
    return lenses


@dataclass
class KeySchema:
    sections: dict

    @classmethod
    def load(cls, category: str) -> "KeySchema":
        return cls(yaml.safe_load((CATEGORIES_DIR / category / "keys.yaml").read_text())["sections"])

    def meta(self, section: str, key: str) -> Optional[dict]:
        return (self.sections.get(section) or {}).get("keys", {}).get(key)

    def find(self, section: str, name: str) -> Optional[str]:
        """Key in `section` whose name or alias equals `name` (case-insensitive)."""
        n = name.lower()
        for key, meta in (self.sections.get(section) or {}).get("keys", {}).items():
            if key.lower() == n or n in [a.lower() for a in meta.get("aliases") or []]:
                return key
        return None


@dataclass
class CleanResult:
    specs: Dict[str, Dict[str, dict]] = field(default_factory=dict)
    extras: List[dict] = field(default_factory=list)        # source rows with no CMS key
    unmapped: List[dict] = field(default_factory=list)      # rows left for the AI
    problems: List[str] = field(default_factory=list)

    def get(self, section: str, key: str) -> Optional[str]:
        return ((self.specs.get(section) or {}).get(key) or {}).get("value")

    def filled(self) -> int:
        return sum(len(v) for v in self.specs.values())


class RuleCleaner:
    def __init__(self, category: str, schema: Optional[KeySchema] = None,
                 label_map: Optional[dict] = None) -> None:
        self.schema = schema or KeySchema.load(category)
        if label_map is None:
            p = CATEGORIES_DIR / category / "label_map.yaml"
            label_map = yaml.safe_load(p.read_text()) if p.exists() else {}
        self.label_map = label_map
        doc = yaml.safe_load((CATEGORIES_DIR / category / "keys.yaml").read_text()) or {}
        self.units = [u for u in (doc.get("units") or {}) if u != "N/A"]

    # -- final types -----------------------------------------------------------
    def finalize(self, res: CleanResult) -> None:
        """Last step, after rules and AI: the shape the CMS stores.
        - number keys: value becomes a real number (6.78, 2000), not text
        - text keys written as "<number> <CMS unit>" ("2 nm", "64 bit", "50 MP"):
          the number goes in value and the unit in unit"""
        unit_re = "|".join(re.escape(u) for u in sorted(self.units, key=len, reverse=True))
        split = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*-?\s*(" + unit_re + r")\s*$") if unit_re else None
        for section, keys in res.specs.items():
            for key, entry in keys.items():
                meta = self.schema.meta(section, key) or {}
                val = entry.get("value")
                if meta.get("type") == "number":
                    n = as_number(val)
                    if n is not None:
                        entry["value"] = n
                elif isinstance(val, str) and split:
                    m = split.match(val)
                    if m:
                        entry["value"] = as_number(m.group(1))
                        entry["unit"] = m.group(2)

    # -- writing values --------------------------------------------------------
    def put(self, res: CleanResult, section: str, key: str, value: str, *, override=False) -> bool:
        meta = self.schema.meta(section, key)
        if meta is None or meta.get("fill") is False or not value or not str(value).strip():
            return False
        if not override and res.get(section, key):
            return False
        unit = meta.get("unit", "")
        if meta["type"] == "number" and unit in SIZE_UNITS:
            m = re.search(_NUM + r"\s*(MB|GB|TB)\b", str(value), re.I)
            if m:
                unit = m.group(2).upper()
        if meta["type"] == "number":
            num = parse_number(str(value), unit)
            if num is None:
                res.problems.append(f"{section}.{key}: no number in {value!r}")
                return False
            value = num
        else:
            value = to_text(str(value))
        res.specs.setdefault(section, {})[key] = {"value": value, "unit": unit if meta["type"] == "number" else ""}
        return True

    # -- main ------------------------------------------------------------------
    def clean(self, raw: dict) -> CleanResult:
        source = raw.get("source") or ""
        cfg = self.label_map.get(source) or {}
        sec_map = cfg.get("sections") or {}
        labels = cfg.get("labels") or {}
        extras = set(cfg.get("extras") or [])
        res = CleanResult()
        lens = {}

        for sec in raw.get("sections") or []:
            title = sec["title"]
            section = sec_map.get(title)
            for row in sec["rows"]:
                label, value = row["label"], row["value"]
                ref = f"{title}/{label}"
                if ref in extras:
                    res.extras.append({"section": title, "label": label, "value": value})
                    continue
                target = labels.get(ref)
                if target and target.startswith("@"):
                    lens[target] = value
                    continue
                if target:
                    s, k = target.split(".", 1)
                    self.put(res, s, k, value)
                    continue
                key, s = None, None
                if section:
                    c = camel(label)
                    prefix = {"frontCamera": "front", "rearCamera": "rearCamera"}.get(section)
                    for cand in ([camel(f"{prefix} {label}")] if prefix else []) + [c]:
                        key = self.schema.find(section, cand)
                        if key:
                            s = section
                            break
                    if not key:
                        key = self.schema.find("keySpecs", c)
                        s = "keySpecs" if key else None
                if key and self.put(res, s, key, value):
                    continue
                if key:          # mapped but value unusable (problem already noted)
                    continue
                res.unmapped.append({"section": title, "label": label, "value": value})

        self._lenses(res, lens.get("@rear_lenses"), rear=True)
        self._lenses(res, lens.get("@front_lenses"), rear=False)
        self._derive(res, raw)
        return res

    def _lenses(self, res: CleanResult, value: Optional[str], *, rear: bool) -> None:
        if not value:
            return
        lenses = parse_lenses(value)
        if not lenses:
            return
        if rear:
            self.put(res, "rearCamera", "rearCameraResolution", lenses[0].get("mp", ""))
            self.put(res, "rearCamera", "rearCameraSetup", SETUP.get(len(lenses), str(len(lenses))))
            if lenses[0].get("sensor name"):
                self.put(res, "rearCamera", "rearCameraSensor", lenses[0]["sensor name"])
            if len(lenses) > 1:
                self.put(res, "rearCamera", "cameraResolutionSecondary", lenses[1].get("mp", ""))
            if len(lenses) > 2:
                self.put(res, "rearCamera", "cameraResolutionTertiary", lenses[2].get("mp", ""))
            for l in lenses[1:]:
                feat = (l.get("lens features") or "").lower()
                desc = ", ".join(x for x in (l.get("mp"), l.get("aperture"), l.get("lens features")) if x)
                if "ultra" in feat and "wide" in feat:
                    self.put(res, "rearCamera", "ultraWideAngleCamera", desc)
                elif "tele" in feat or "periscope" in feat:
                    self.put(res, "rearCamera", "telephotoCamera", desc)
                    self.put(res, "rearCamera", "telephotoCameraResolution", l.get("mp", ""))
                elif "macro" in feat:
                    self.put(res, "rearCamera", "macroCamera", desc)
                elif "depth" in feat:
                    self.put(res, "rearCamera", "depthCamera", desc)
        else:
            self.put(res, "frontCamera", "frontCameraResolution", lenses[0].get("mp", ""))
            self.put(res, "frontCamera", "frontCameraSetup", SETUP.get(len(lenses), str(len(lenses))))
            if lenses[0].get("aperture"):
                self.put(res, "frontCamera", "frontCameraPhysicalAperture", lenses[0]["aperture"])

    def _derive(self, res: CleanResult, raw: dict) -> None:
        """keySpecs + keys that combine other values."""
        g = res.get
        self.put(res, "keySpecs", "battery", g("battery", "batteryCapacity") or "")
        self.put(res, "keySpecs", "display", g("display", "screenSize") or "")
        self.put(res, "keySpecs", "rearCamera", g("rearCamera", "rearCameraResolution") or "")
        self.put(res, "keySpecs", "frontCamera", g("frontCamera", "frontCameraResolution") or "")
        self.put(res, "keySpecs", "processor", g("performance", "chipset") or "")

        net = g("network", "networkSupport") or ""
        top = re.findall(r"(\d)G", net)
        if top:
            best = str(max(int(x) for x in top))
            self.put(res, "network", "sim1", best)
            if "dual" in (g("network", "simSlotS") or "").lower():
                self.put(res, "network", "sim2", best)

        words = (self.label_map.get("sensor_words") or {})
        other = (g("sensors", "sensors") or "").lower()
        for word, key in words.items():
            if word in other:
                self.put(res, "sensors", key, "Yes")
