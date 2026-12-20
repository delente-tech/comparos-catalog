"""Fakes for tests and dry runs: no AI calls, no uploads."""
from __future__ import annotations

from typing import Callable, List, Optional, Sequence, Tuple

from imagekit.gallery import GalleryImage


class FakeGallery:
    key = "fake-gallery"

    def __init__(self) -> None:
        self.uploads: List[dict] = []
        self.annotations: dict = {}

    def upload(self, data: bytes, filename: str, alt: str, caption: str = "") -> GalleryImage:
        image_id = f"img{len(self.uploads) + 1}"
        self.uploads.append({"id": image_id, "filename": filename, "alt": alt, "size": len(data)})
        return GalleryImage(image_id, f"https://gallery.test/{filename}")

    def annotate(self, image_id: str, fields: dict) -> None:
        self.annotations.setdefault(image_id, {}).update(fields)


class FakeVision:
    """responder(system, text, n_images) -> dict. Records every call."""

    def __init__(self, responder: Callable[[str, str, int], dict]) -> None:
        self.responder = responder
        self.calls: List[Tuple[str, int]] = []

    def ask_json(self, system: str, text: str, images: Sequence[bytes]) -> Tuple[dict, str]:
        self.calls.append((text, len(images)))
        return self.responder(system, text, len(images)), "fake-vision"
