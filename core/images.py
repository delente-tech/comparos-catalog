"""Product images in the pipeline (Phase 7): download -> imagecheck -> imagekit -> gallery.

The category decides where images come from (for mobiles: the 91mobiles image URLs already
saved in clean_data["images"]) and how the ids are attached to its CMS model. This module
does the shared part and keeps one product_images row per image:

    prepare()   add rows for the source URLs (capped), download each to a temp folder
    check()     imagecheck: ok / rejected (watermark, not the product, too small, duplicate)
    identify()  imagekit: colour, view, hex, file name and alt text; picks the main image
    upload()    upload the main image only, or all ok images; store hex on the gallery image
    cms_fields() angleImage / otherImages / colors from the uploaded rows

Temp files live in IMAGE_TMP_DIR/<category>/<product id>/ and are deleted once uploaded
or rejected; cleanup_tmp() removes anything older than a week.
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

from imagecheck import ImageChecker, ImageInput
from imagekit import ImageKit, pick_per_colour
from imagekit.kit import ProcessedImage

from core import db

log = logging.getLogger(__name__)
from core.config import ROOT
from core.fetcher import FetchError

DEFAULT_TMP = ROOT / "data" / "images"


def tmp_root() -> Path:
    return Path(os.getenv("IMAGE_TMP_DIR", "").strip() or DEFAULT_TMP)


def colours_from_specs(clean: dict) -> List[str]:
    """Colour names editors / sources put in specs.general.colours ("Red, Black and Blue")."""
    v = (((clean or {}).get("specs") or {}).get("general") or {}).get("colours") or {}
    text = v.get("value") if isinstance(v, dict) else v
    parts = re.split(r"\s*(?:,|/|;|\band\b|&)\s*", str(text or ""))
    return [p.strip() for p in parts if p and p.strip()]


@dataclass
class ImageStep:
    downloaded: int = 0
    checked: int = 0
    ok: int = 0
    rejected: int = 0
    identified: int = 0
    uploaded: int = 0
    reused: int = 0
    failed: int = 0
    errors: List[str] = field(default_factory=list)


class ProductImages:
    def __init__(self, category: str, cfg: Optional[dict] = None, *, fetcher=None,
                 checker: Optional[ImageChecker] = None, kit: Optional[ImageKit] = None,
                 engine=None, tmp_dir: Optional[Path] = None) -> None:
        cfg = cfg or {}
        self.category = category
        self.max_images = int(cfg.get("max_per_product", 12))
        self.fill_colors = bool(cfg.get("fill_colors", True))
        # colour/view/hex identification by AI; off = images are only checked (watermark etc.),
        # named after the product, and the editor picks the main image and colours
        # True: always; False: never; "when_listed": only when the product has a colour list
        # (specs.general.colours or the colour source), so the AI picks from official names
        ic = cfg.get("identify_colours", True)
        self.identify_colours = ic if ic == "when_listed" else bool(ic)
        self.colour_lookup = None       # callable(row) -> (colours, source_url); set by caller
        # where image URLs come from: a gallery page + CSS selector, else clean_data["images"]
        self.source = cfg.get("source") or {}
        self.fetcher, self.checker, self.kit, self.engine = fetcher, checker, kit, engine
        self.tmp = Path(tmp_dir) if tmp_dir else tmp_root()

    def _dir(self, product_id: int) -> Path:
        return self.tmp / self.category / str(product_id)

    def rows(self, product_id: int):
        return db.list_images(product_id, engine=self.engine)

    @staticmethod
    def _drop_file(path: Optional[str]) -> None:
        if path:
            try:
                os.remove(path)
            except FileNotFoundError:
                pass

    # -- 1. download ------------------------------------------------------------------
    def source_urls(self, row) -> List[str]:
        """Image URLs for a product. With `source.gallery_url` the gallery page is read once
        (only while the product has no image rows yet); otherwise clean_data["images"]."""
        if not self.source.get("gallery_url"):
            return list(((row["clean_data"] or {}).get("images") or []))[: self.max_images]
        if self.rows(row["id"]):
            return []
        from urllib.parse import urljoin
        from bs4 import BeautifulSoup
        page = (row["source_url"] or (row["clean_data"] or {}).get("source_url") or "").split("?")[0]
        if not page:
            return []
        url = self.source["gallery_url"].format(source_url=page)
        soup = BeautifulSoup(self.fetcher.get_text(url), "html.parser")
        out: List[str] = []
        for img in soup.select(self.source.get("selector", "img")):
            u = img.get("data-src") or img.get("data-original") or img.get("src") or ""
            u = urljoin(url, u.strip()).split("?")[0] if u.strip() else ""
            if u.startswith("http") and u not in out:
                out.append(u)
        return out[: self.max_images]

    def prepare(self, row, step: ImageStep) -> None:
        try:
            urls = self.source_urls(row)
        except FetchError as e:
            step.errors.append(f"gallery page: {e}")
            urls = []
        log.info("images: %s: %d image links on the gallery page", row["model_name"], len(urls))
        db.sync_images(row["id"], urls, engine=self.engine)
        folder = self._dir(row["id"])
        for im in self.rows(row["id"]):
            if im["upload_status"] == db.UP_UPLOADED or im["check_status"] == db.IMG_REJECTED:
                continue
            if im["local_path"] and os.path.exists(im["local_path"]):
                continue
            try:
                data = self.fetcher.get_bytes(im["source_url"])
            except FetchError as e:
                log.warning("images: %s: download failed: %s", row["model_name"], e)
                step.errors.append(f"download {im['source_url']}: {e}")
                db.update_image(im["id"], error=str(e)[:500], engine=self.engine)
                continue
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / f"{im['position']}.img"
            path.write_bytes(data)
            db.update_image(im["id"], local_path=str(path), error=None, engine=self.engine)
            step.downloaded += 1

    def _local(self, product_id: int, *, check_status: Optional[str] = None):
        out = []
        for im in self.rows(product_id):
            if check_status and im["check_status"] != check_status:
                continue
            if im["upload_status"] == db.UP_UPLOADED:
                continue
            if im["local_path"] and os.path.exists(im["local_path"]):
                out.append(im)
        return out

    # -- 2. check ---------------------------------------------------------------------
    def check(self, row, step: ImageStep) -> None:
        todo = self._local(row["id"], check_status=db.IMG_PENDING)
        if not todo:
            return
        inputs = [ImageInput(str(im["position"]), Path(im["local_path"]).read_bytes()) for im in todo]
        log.info("images: %s: checking %d images (size, duplicates, watermark)",
                 row["model_name"], len(inputs))
        results = {r.key: r for r in self.checker.check(row["model_name"], inputs)}
        for im in todo:
            r = results[str(im["position"])]
            status = db.IMG_OK if r.ok else db.IMG_REJECTED
            db.update_image(im["id"], check_status=status, check_reason="; ".join(r.reasons) or None,
                            sha256=r.sha256, width=r.width or None, height=r.height or None,
                            kind=r.kind, engine=self.engine)
            step.checked += 1
            if r.ok:
                step.ok += 1
            else:
                step.rejected += 1
                log.info("images: %s: image #%s rejected: %s", row["model_name"], im["position"],
                         "; ".join(r.reasons) or "?")
                self._drop_file(im["local_path"])
                db.update_image(im["id"], local_path=None, engine=self.engine)

    # -- 3. identify ------------------------------------------------------------------
    def identify(self, row, step: ImageStep) -> None:
        if not self.identify_colours:
            return self.name_only(row, step)
        todo = [im for im in self._local(row["id"], check_status=db.IMG_OK)
                if not im["view"] and not im["filename"]]
        if not todo:
            return
        colours = self.colours_for(row, step) or None
        if self.identify_colours == "when_listed" and not colours:
            return self.name_only(row, step)
        pairs = [(str(im["id"]), Path(im["local_path"]).read_bytes()) for im in todo]
        data = dict(pairs)
        log.info("images: %s: matching %d images to colours %s", row["model_name"], len(pairs),
                 ", ".join(colours or []) or "(none listed)")
        result = self.kit.identify(row["model_name"], pairs, colours)
        has_main = any(im["role"] == "main" for im in self.rows(row["id"]))
        suggested = {c.name: c.suggested for c in result.colours}
        colour_hex = {c.name: c.hexacode for c in result.colours}
        for im in todo:
            p = result.get(str(im["id"]))
            role = "main" if (not has_main and p.key == result.main) else "other"
            # numbered by source position, so names stay unique across runs
            filename, alt = self.kit.names(row["model_name"], p.colour, p.view, im["position"],
                                           data[p.key])
            db.update_image(im["id"], colour=p.colour, view=p.view,
                            hexacode=colour_hex.get(p.colour) or p.hexacode,
                            colour_suggested=int(suggested.get(p.colour, True)) if p.colour else None,
                            filename=filename, alt=alt, role=role, engine=self.engine)
            step.identified += 1

    def colours_for(self, row, step: ImageStep) -> List[str]:
        """Colour list for a product: specs.general.colours, else the colour source. A list
        found by the source is saved into the specs (with where it came from)."""
        colours = colours_from_specs(row["clean_data"])
        if colours or not self.colour_lookup:
            return colours
        try:
            colours, url = self.colour_lookup(row)
        except FetchError as e:
            step.errors.append(f"colour source: {e}")
            return []
        if colours:
            clean = dict(row["clean_data"] or {})
            specs = dict(clean.get("specs") or {})
            general = dict(specs.get("general") or {})
            general["colours"] = {"value": ", ".join(colours), "unit": ""}
            specs["general"] = general
            clean["specs"], clean["colour_source"] = specs, url
            db.set_status(row["id"], row["status"], clean_data=clean,
                          error_message=row["error_message"], engine=self.engine)
        return colours

    def name_only(self, row, step: ImageStep) -> None:
        """No AI labelling: file name and alt text from the product name; the first usable
        image (by position on the source page) is the main image until an editor changes it."""
        rows = self.rows(row["id"])
        has_main = any(im["role"] == "main" for im in rows)
        for im in self._local(row["id"], check_status=db.IMG_OK):
            if im["filename"]:
                continue
            data = Path(im["local_path"]).read_bytes()
            filename, alt = self.kit.names(row["model_name"], None, None, im["position"], data)
            role = "other"
            if not has_main:
                role, has_main = "main", True
            db.update_image(im["id"], filename=filename, alt=alt, role=role, engine=self.engine)
            step.identified += 1

    # -- 4. upload --------------------------------------------------------------------
    def upload(self, row, step: ImageStep, *, which: str = "main") -> None:
        if which == "none":
            return
        for im in self._local(row["id"], check_status=db.IMG_OK):
            if not im["filename"] or (which == "main" and im["role"] != "main"):
                continue
            try:
                done = self.kit.upload_image(Path(im["local_path"]).read_bytes(), im["filename"],
                                             im["alt"], colour=im["colour"], view=im["view"],
                                             hexacode=im["hexacode"])
            except Exception as e:          # gallery errors: keep the file, retry next run
                log.warning("images: %s: upload of %s failed: %s", row["model_name"], im["filename"], e)
                step.failed += 1
                step.errors.append(f"upload {im['filename']}: {e}")
                db.update_image(im["id"], upload_status=db.UP_FAILED, error=str(e)[:500],
                                engine=self.engine)
                continue
            db.update_image(im["id"], gallery_id=done.gallery_id, gallery_url=done.url,
                            upload_status=db.UP_UPLOADED, error=None, local_path=None,
                            engine=self.engine)
            self._drop_file(im["local_path"])
            log.info("images: %s: uploaded %s (%s)%s", row["model_name"], im["filename"],
                     im["role"] or "other", " - already in gallery, reused" if done.reused else "")
            step.uploaded += 1
            step.reused += done.reused

    def process(self, row, step: ImageStep, *, which: str = "main") -> None:
        self.prepare(row, step)
        self.check(row, step)
        self.identify(row, step)
        self.upload(row, step, which=which)
        try:
            next(self._dir(row["id"]).iterdir())
        except (StopIteration, FileNotFoundError):
            shutil.rmtree(self._dir(row["id"]), ignore_errors=True)

    # -- 5. what to send to the CMS -----------------------------------------------------
    def main_id(self, product_id: int) -> Optional[str]:
        return next((im["gallery_id"] for im in self.rows(product_id)
                     if im["role"] == "main" and im["upload_status"] == db.UP_UPLOADED), None)

    def pending(self, product_id: int) -> int:
        """ok images not uploaded yet (stage 2 work left)."""
        return sum(1 for im in self.rows(product_id)
                   if im["check_status"] == db.IMG_OK and im["upload_status"] != db.UP_UPLOADED)

    def cms_fields(self, product_id: int) -> tuple:
        """({angleImage, otherImages, colors}, flags). colors stays [] when it isn't safe."""
        up = [im for im in self.rows(product_id)
              if im["check_status"] == db.IMG_OK and im["upload_status"] == db.UP_UPLOADED]
        flags: List[str] = []
        main = next((im for im in up if im["role"] == "main"), None)
        fields: Dict[str, object] = {
            "otherImages": [im["gallery_id"] for im in up if im is not main],
            "colors": [],
        }
        if main:
            fields["angleImage"] = main["gallery_id"]
        if not self.fill_colors or self.identify_colours is False:
            return fields, flags
        coloured = [im for im in up if im["colour"]]
        if not coloured:
            if up:
                flags.append("no colour identified")
            return fields, flags
        missing_hex = sorted({im["colour"] for im in coloured if not im["hexacode"]})
        if missing_hex:
            flags.append("check colours: no hex code for " + ", ".join(missing_hex))
            return fields, flags
        procs = [ProcessedImage(str(im["id"]), im["sha256"] or "", im["colour"], im["view"],
                                im["hexacode"]) for im in coloured]
        by_id = {str(im["id"]): im for im in coloured}
        best = pick_per_colour(procs)
        for colour in dict.fromkeys(im["colour"] for im in coloured):   # first-seen order
            key = best.get(colour)
            if key is None:
                flags.append(f"check colours: no single-phone image for {colour}")
                return {**fields, "colors": []}, flags
            im = by_id[key]
            fields["colors"].append({"title": colour, "hexacode": im["hexacode"],
                                     "image": im["gallery_id"]})
        if any(im["colour_suggested"] for im in coloured):
            flags.append("colour names suggested by AI")
        return fields, flags


def cleanup_tmp(category: str, *, days: int = 7, root: Optional[Path] = None) -> int:
    """Delete temp image folders older than `days`. Returns folders removed."""
    base = (root or tmp_root()) / category
    if not base.exists():
        return 0
    cutoff, removed = time.time() - days * 86400, 0
    for d in base.iterdir():
        if d.is_dir() and d.stat().st_mtime < cutoff:
            shutil.rmtree(d, ignore_errors=True)
            removed += 1
    return removed
