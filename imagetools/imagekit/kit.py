"""ImageKit: identify product images, name them, upload them to a gallery, store the hex code.

It returns plain results (gallery id, colour, view, hex per image, a suggested main image
and the best image per colour). It never touches product records: the caller decides how
to use the ids (e.g. a mobile module builds angleImage / otherImages / colors from them).
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

from imagekit.identify import Colour, Identification, Identifier
from imagekit.store import UploadStore

DEFAULT_ALT = "{product} - {colour} ({view})"
DEFAULT_FILE = "{product}-{colour}-{view}-{n}"

MAIN_ORDER = ("angle", "front", "back", "side")        # suggested main image
COLOUR_ORDER = ("back", "angle", "front", "side")      # best image per colour


def slugify(text: str) -> str:
    text = (text or "").lower().replace("+", " plus ")
    return re.sub(r"[^a-z0-9]+", "-", text).strip("-")


def _fill(template: str, **values) -> str:
    """Format a template, then drop separators left around empty values."""
    out = template.format(**{k: (v if v is not None else "") for k, v in values.items()})
    out = re.sub(r"\(\s*\)", "", out)                  # "( )" from an empty view
    out = re.sub(r"\s+-\s+(?=\(|$)", " ", out)         # " - " before nothing / "("
    out = re.sub(r"-{2,}", "-", out)
    return re.sub(r"\s{2,}", " ", out).strip(" -")


def _ext(data: bytes) -> str:
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    return ".jpg"


@dataclass
class ProcessedImage:
    key: str
    sha256: str
    colour: Optional[str]
    view: str
    hexacode: Optional[str]
    filename: str = ""
    alt: str = ""
    gallery_id: Optional[str] = None
    url: str = ""
    reused: bool = False               # True = found in the store, not uploaded again

    def to_dict(self) -> dict:
        return dict(self.__dict__)


@dataclass
class KitResult:
    images: List[ProcessedImage] = field(default_factory=list)
    colours: List[Colour] = field(default_factory=list)
    main: Optional[str] = None                          # key of the suggested main image
    best_per_colour: Dict[str, str] = field(default_factory=dict)   # colour -> image key
    flags: List[str] = field(default_factory=list)
    provider: Optional[str] = None

    def get(self, key: str) -> Optional[ProcessedImage]:
        return next((i for i in self.images if i.key == key), None)


def pick_main(images: Sequence[ProcessedImage], colours: Sequence[str] = ()) -> Optional[str]:
    """Angle shot, else front, else back, else side; first colour of the list wins ties."""
    rank = {c: i for i, c in enumerate(colours)}

    def score(im: ProcessedImage):
        return (MAIN_ORDER.index(im.view), rank.get(im.colour or "", len(rank)))

    cands = [im for im in images if im.view in MAIN_ORDER]
    return min(cands, key=score).key if cands else None


def pick_per_colour(images: Sequence[ProcessedImage]) -> Dict[str, str]:
    best: Dict[str, ProcessedImage] = {}
    for im in images:
        if not im.colour or im.view not in COLOUR_ORDER:
            continue
        cur = best.get(im.colour)
        if cur is None or COLOUR_ORDER.index(im.view) < COLOUR_ORDER.index(cur.view):
            best[im.colour] = im
    return {c: im.key for c, im in best.items()}


class ImageKit:
    def __init__(self, gallery=None, store: Optional[UploadStore] = None,
                 identifier: Optional[Identifier] = None, *, alt_template: str = DEFAULT_ALT,
                 file_template: str = DEFAULT_FILE, annotate: bool = True) -> None:
        self.gallery = gallery
        self.store = store
        self.identifier = identifier or Identifier()
        self.alt_template, self.file_template = alt_template, file_template
        self.annotate = annotate

    # -- naming -----------------------------------------------------------------
    def names(self, product: str, colour: Optional[str], view: Optional[str], n: int,
              data: bytes) -> Tuple[str, str]:
        view_label = view if view in MAIN_ORDER else ""
        alt = _fill(self.alt_template, product=product, colour=colour, view=view_label, n=n)
        stem = _fill(self.file_template, product=slugify(product), colour=slugify(colour or ""),
                     view=view_label, n=n)
        return slugify(stem) + _ext(data), alt

    # -- steps ------------------------------------------------------------------
    def identify(self, product: str, images: Sequence[Tuple[str, bytes]],
                 colours: Optional[Sequence[str]] = None) -> KitResult:
        """AI labels only; nothing is uploaded."""
        ident: Identification = self.identifier.identify(product, images, colours)
        result = KitResult(colours=ident.colours, flags=list(ident.flags), provider=ident.provider)
        for n, (key, data) in enumerate(images, start=1):
            i = ident.get(key)
            colour, view, hexacode = (i.colour, i.view, i.hexacode) if i else (None, "other", None)
            filename, alt = self.names(product, colour, view, n, data)
            result.images.append(ProcessedImage(key, hashlib.sha256(data).hexdigest(), colour,
                                                view, hexacode, filename, alt))
        order = [c.name for c in ident.colours]
        result.main = pick_main(result.images, order)
        result.best_per_colour = pick_per_colour(result.images)
        return result

    def upload_image(self, data: bytes, filename: str, alt: str, *, colour: Optional[str] = None,
                     view: Optional[str] = None, hexacode: Optional[str] = None,
                     caption: str = "") -> ProcessedImage:
        """Upload one file (or reuse its earlier upload) and store colour/view/hex on it."""
        if self.gallery is None:
            raise RuntimeError("ImageKit has no gallery to upload to")
        sha = hashlib.sha256(data).hexdigest()
        im = ProcessedImage(key=sha, sha256=sha, colour=colour, view=view or "other",
                            hexacode=hexacode, filename=filename, alt=alt)
        gkey = getattr(self.gallery, "key", "gallery")
        stored = self.store.get(gkey, sha) if self.store else None
        if stored:
            im.gallery_id, im.url, im.reused = stored.gallery_id, stored.url, True
        else:
            g = self.gallery.upload(data, filename, alt, caption)
            im.gallery_id, im.url = g.id, g.url
            if self.store:
                self.store.put(gkey, sha, g.id, g.url, filename, alt)
        fields = {k: v for k, v in (("hexacode", hexacode), ("colorName", colour),
                                    ("view", view if view in MAIN_ORDER else None)) if v}
        if self.annotate and fields and (not stored or stored.annotations != fields):
            self.gallery.annotate(im.gallery_id, fields)
            if self.store:
                self.store.set_annotations(gkey, sha, fields)
        return im

    def upload(self, result: KitResult, images: Dict[str, bytes],
               keys: Optional[Sequence[str]] = None) -> KitResult:
        """Upload the given keys of an identified result (all when keys is None)."""
        wanted = set(keys) if keys is not None else None
        for im in result.images:
            if (wanted is not None and im.key not in wanted) or im.gallery_id:
                continue
            done = self.upload_image(images[im.key], im.filename, im.alt, colour=im.colour,
                                     view=im.view, hexacode=im.hexacode)
            im.gallery_id, im.url, im.reused = done.gallery_id, done.url, done.reused
        return result

    def process(self, product: str, images: Sequence[Tuple[str, bytes]],
                colours: Optional[Sequence[str]] = None, upload: str = "all") -> KitResult:
        """identify + upload. upload: "all", "main" (suggested main image only) or "none"."""
        result = self.identify(product, images, colours)
        if upload == "none":
            return result
        keys = None if upload == "all" else ([result.main] if result.main else [])
        return self.upload(result, dict(images), keys)
