"""imagecheck: is a product image OK to use?

    from imagecheck import ImageChecker, ImageInput
    results = ImageChecker().check("OPPO Reno 11", [ImageInput("1", data), ...])
    for r in results: print(r.key, r.ok, r.reasons)

1. Local checks, no AI: the file opens, is not a duplicate of an earlier
   image in the same call (exact bytes or near-identical picture). A size limit is
   optional (min_long_side / min_short_side) and off by default.
2. One AI vision call per batch: watermark / foreign logo or text, is it the product,
   how many products, studio render or photo, how sure.

An image is OK only when every check passes and the AI is sure enough. When the AI gives
no answer for an image, that image is not OK. The checker never uploads anything.
"""
from __future__ import annotations

import hashlib
import io
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence

from PIL import Image

from imagevision import VisionClient

__all__ = ["ImageChecker", "ImageInput", "CheckResult", "dhash", "hamming"]


@dataclass(frozen=True)
class ImageInput:
    key: str          # caller's id for the image (position, URL, row id ...)
    data: bytes


@dataclass
class CheckResult:
    key: str
    ok: bool
    reasons: List[str] = field(default_factory=list)
    sha256: str = ""
    width: int = 0
    height: int = 0
    kind: str = "unknown"          # render | photo | unknown
    product_count: int = 0
    watermark: bool = False
    confidence: float = 0.0
    duplicate_of: Optional[str] = None

    def to_dict(self) -> dict:
        return dict(self.__dict__)


def dhash(img: Image.Image, size: int = 8) -> int:
    """64-bit difference hash: near-identical pictures give near-identical hashes."""
    g = img.convert("L").resize((size + 1, size), Image.LANCZOS)
    px = list(g.getdata())
    bits = 0
    for row in range(size):
        for col in range(size):
            left, right = px[row * (size + 1) + col], px[row * (size + 1) + col + 1]
            bits = (bits << 1) | (1 if left > right else 0)
    return bits


def hamming(a: int, b: int) -> int:
    return bin(a ^ b).count("1")


SYSTEM = """You check product images for an Indian product-comparison website.
For each image decide, strictly from what is visible:
- is_product: true if the image shows the named product itself (not a box, charger,
  accessory, camera sample photo, screenshot, chart, banner or a different product).
- product_count: how many units of the product are visible (1 for a single phone, even if
  front and back views of it are shown side by side; 2+ for several colours or units).
- watermark: true if the image carries ANY watermark, website logo, website name, URL or
  overlaid text that is not printed on the product itself. The product's own brand logo
  and text on its screen or body do NOT count.
- watermark_text: what the watermark says, if readable, else "".
- kind: "render" (studio/press render on a plain background) or "photo" (real photograph,
  hands-on, lifestyle).
- other_issue: short note if the image is blurry, cropped, a collage of unrelated items,
  or otherwise unusable; else "".
- confidence: 0..1, how sure you are about the whole answer for this image.
Reply with JSON only:
{"images": [{"index": 0, "is_product": true, "product_count": 1, "watermark": false,
  "watermark_text": "", "kind": "render", "other_issue": "", "confidence": 0.95}]}
Include one entry per image, using the image numbers given."""


class ImageChecker:
    def __init__(self, vision=None, *, min_long_side: int = 0, min_short_side: int = 0,
                 min_confidence: float = 0.7,
                 allow_photos: bool = True, allow_groups: bool = True, batch_size: int = 8,
                 near_duplicate_bits: int = 4) -> None:
        self._vision = vision
        self.min_long_side, self.min_short_side = min_long_side, min_short_side
        self.min_confidence = min_confidence
        self.allow_photos = allow_photos
        self.allow_groups = allow_groups
        self.batch_size = max(1, batch_size)
        self.near_duplicate_bits = near_duplicate_bits
        self.provider: Optional[str] = None

    @property
    def vision(self):
        if self._vision is None:
            self._vision = VisionClient()       # raises VisionUnavailable if not configured
        return self._vision

    # -- local checks ---------------------------------------------------------
    def _local(self, images: Sequence[ImageInput]) -> List[CheckResult]:
        out: List[CheckResult] = []
        seen_sha: Dict[str, str] = {}
        seen_hash: List[tuple] = []
        for im in images:
            r = CheckResult(key=im.key, ok=True, sha256=hashlib.sha256(im.data).hexdigest())
            try:
                pic = Image.open(io.BytesIO(im.data))
                pic.load()
            except Exception:
                r.ok, r.reasons = False, ["not a readable image"]
                out.append(r)
                continue
            r.width, r.height = pic.size
            if (self.min_long_side or self.min_short_side) and \
                    (max(pic.size) < self.min_long_side or min(pic.size) < self.min_short_side):
                r.ok = False
                r.reasons.append(f"too small ({r.width}x{r.height}; need longest side "
                                 f"{self.min_long_side}px and shortest {self.min_short_side}px)")
            if r.sha256 in seen_sha:
                r.ok, r.duplicate_of = False, seen_sha[r.sha256]
                r.reasons.append(f"same file as image {r.duplicate_of}")
            else:
                h = dhash(pic)
                near = next((k for k, hh in seen_hash
                             if hamming(h, hh) <= self.near_duplicate_bits), None)
                if near is not None:
                    r.ok, r.duplicate_of = False, near
                    r.reasons.append(f"near-duplicate of image {near}")
                elif r.ok:
                    seen_hash.append((im.key, h))
                seen_sha[r.sha256] = im.key
            out.append(r)
        return out

    # -- AI check ---------------------------------------------------------------
    def _apply(self, r: CheckResult, a: Optional[dict]) -> None:
        if not isinstance(a, dict):
            r.ok = False
            r.reasons.append("AI gave no answer for this image")
            return
        try:
            r.confidence = float(a.get("confidence") or 0)
        except (TypeError, ValueError):
            r.confidence = 0.0
        try:
            r.product_count = int(a.get("product_count") or 0)
        except (TypeError, ValueError):
            r.product_count = 0
        r.kind = a.get("kind") if a.get("kind") in ("render", "photo") else "unknown"
        r.watermark = bool(a.get("watermark"))
        if r.watermark:
            text = str(a.get("watermark_text") or "").strip()
            r.reasons.append("watermark" + (f": {text}" if text else ""))
        if not a.get("is_product"):
            r.reasons.append("not the product")
        if r.product_count > 1 and not self.allow_groups:
            r.reasons.append(f"group shot ({r.product_count} units)")
        if r.kind != "render" and not self.allow_photos:
            r.reasons.append(f"not a studio render ({r.kind})")
        issue = str(a.get("other_issue") or "").strip()
        if issue:
            r.reasons.append(issue)
        if r.confidence < self.min_confidence:
            r.reasons.append(f"AI not sure enough ({r.confidence:.2f})")
        if r.reasons:
            r.ok = False

    def check(self, product: str, images: Sequence[ImageInput]) -> List[CheckResult]:
        results = self._local(images)
        by_key = {im.key: im for im in images}
        todo = [r for r in results if r.ok]
        for start in range(0, len(todo), self.batch_size):
            batch = todo[start:start + self.batch_size]
            from imagevision import usage_purpose
            with usage_purpose("image check"):
                data, self.provider = self.vision.ask_json(
                    SYSTEM, f'Product: "{product}". {len(batch)} image(s) follow.',
                    [by_key[r.key].data for r in batch])
            answers = {}
            for a in data.get("images") or []:
                if isinstance(a, dict):
                    try:
                        answers[int(a.get("index"))] = a
                    except (TypeError, ValueError):
                        continue
            for i, r in enumerate(batch):
                self._apply(r, answers.get(i))
        return results
