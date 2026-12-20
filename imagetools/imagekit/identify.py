"""Colour, view and hex code of each product image, from one AI vision call per batch."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

from imagevision import VisionClient

VIEWS = ("angle", "front", "back", "side", "group", "other")
_HEX = re.compile(r"^#?([0-9a-fA-F]{6})$")


def norm_hex(value) -> Optional[str]:
    m = _HEX.match(str(value or "").strip())
    return f"#{m.group(1).lower()}" if m else None


@dataclass
class Identified:
    key: str
    colour: Optional[str]          # a name from the colour list (or a suggested name)
    view: str                      # one of VIEWS
    hexacode: Optional[str]        # "#rrggbb" of the product's body in this image
    confidence: float = 0.0


@dataclass
class Colour:
    name: str
    hexacode: Optional[str]
    suggested: bool                # True = name proposed by the AI, not from a trusted list


@dataclass
class Identification:
    images: List[Identified] = field(default_factory=list)
    colours: List[Colour] = field(default_factory=list)
    flags: List[str] = field(default_factory=list)
    provider: Optional[str] = None

    def get(self, key: str) -> Optional[Identified]:
        return next((i for i in self.images if i.key == key), None)


SYSTEM = """You label product images for an Indian product-comparison website.
For each image give:
- colour: the product colour shown. If a colour list is given, use EXACTLY one name from it,
  or "" if none fits or several colours are shown. With no list, give a short shop-style
  name (e.g. "Peach", "Midnight Black").
- view: "angle" (front and back together, or a 3/4 hero shot), "front", "back", "side",
  "group" (several units / colours), or "other".
- hexacode: "#rrggbb" of the product's back/body colour in this image ("" if unclear).
- confidence: 0..1.
Also list every colour of the product you can see across all images, with one hexacode each.
Reply with JSON only:
{"images": [{"index": 0, "colour": "Peach", "view": "angle", "hexacode": "#e8a98f",
  "confidence": 0.9}],
 "colours": [{"name": "Peach", "hexacode": "#e8a98f"}]}"""


class Identifier:
    def __init__(self, vision=None, *, batch_size: int = 10) -> None:
        self._vision = vision
        self.batch_size = max(1, batch_size)

    @property
    def vision(self):
        if self._vision is None:
            self._vision = VisionClient()
        return self._vision

    def identify(self, product: str, images: Sequence[Tuple[str, bytes]],
                 colours: Optional[Sequence[str]] = None) -> Identification:
        trusted = [c.strip() for c in (colours or []) if c and c.strip()]
        lookup = {c.lower(): c for c in trusted}
        result = Identification()
        known: Dict[str, Optional[str]] = {c: None for c in trusted}   # name -> hex
        images = list(images)
        for start in range(0, len(images), self.batch_size):
            batch = images[start:start + self.batch_size]
            names = trusted or list(known)
            text = f'Product: "{product}". {len(batch)} image(s) follow.'
            if names:
                text += " Colour list: " + ", ".join(f'"{n}"' for n in names) + "."
            from imagevision import usage_purpose
            with usage_purpose("colour matching"):
                data, result.provider = self.vision.ask_json(SYSTEM, text, [d for _, d in batch])

            for c in data.get("colours") or []:
                if not isinstance(c, dict):
                    continue
                name = str(c.get("name") or "").strip()
                if not name:
                    continue
                if trusted:
                    name = lookup.get(name.lower())
                    if not name:
                        continue
                if known.get(name) is None:
                    known[name] = norm_hex(c.get("hexacode"))

            answers = {}
            for a in data.get("images") or []:
                if isinstance(a, dict):
                    try:
                        answers[int(a.get("index"))] = a
                    except (TypeError, ValueError):
                        continue
            for i, (key, _) in enumerate(batch):
                a = answers.get(i)
                if a is None:
                    result.images.append(Identified(key, None, "other", None))
                    result.flags.append(f"image {key}: AI gave no answer")
                    continue
                view = a.get("view") if a.get("view") in VIEWS else "other"
                colour = str(a.get("colour") or "").strip() or None
                if colour and trusted:
                    match = lookup.get(colour.lower())
                    if not match:
                        result.flags.append(f"image {key}: colour '{colour}' is not in the list")
                    colour = match
                if view == "group":
                    colour = None
                hexacode = norm_hex(a.get("hexacode"))
                if colour and colour not in known:
                    known[colour] = hexacode
                elif colour and known.get(colour) is None:
                    known[colour] = hexacode
                try:
                    conf = float(a.get("confidence") or 0)
                except (TypeError, ValueError):
                    conf = 0.0
                result.images.append(Identified(key, colour, view, hexacode, conf))

        result.colours = [Colour(n, h, suggested=not trusted) for n, h in known.items()]
        used = {i.colour for i in result.images if i.colour}
        for c in result.colours:
            if c.name not in used:
                result.flags.append(f"no image for colour '{c.name}'")
            if c.hexacode is None:
                result.flags.append(f"no hex code for colour '{c.name}'")
        return result
