"""Where images are uploaded. Any object with upload() and annotate() works.

CmsGallery talks to the compares.in CMS (comparos-services api-gateway):
    POST admin/images/create-image          multipart: file, fileName, alternativeText, caption
    PUT  admin/images/update-image/{id}     JSON, saved as-is on the image (schema strict:false)
Responses are wrapped as {success, message, data: <image>}; the image id is data._id.
"""
from __future__ import annotations

import logging
import mimetypes
import os
import time
from dataclasses import dataclass
from typing import Optional

import httpx

log = logging.getLogger(__name__)

try:                                    # Python 3.8+: typing.Protocol
    from typing import Protocol
except ImportError:                     # pragma: no cover
    Protocol = object                   # type: ignore


@dataclass(frozen=True)
class GalleryImage:
    id: str
    url: str = ""


class GalleryError(Exception):
    pass


class GalleryNotConfigured(GalleryError):
    pass


class Gallery(Protocol):
    key: str                            # identifies the gallery (e.g. its base URL)

    def upload(self, data: bytes, filename: str, alt: str, caption: str = "") -> GalleryImage: ...

    def annotate(self, image_id: str, fields: dict) -> None: ...


def _first_env(*names: str) -> str:
    for n in names:
        v = os.getenv(n, "").strip()
        if v:
            return v
    return ""


class CmsGallery:
    def __init__(self, base_url: Optional[str] = None, token: Optional[str] = None, *,
                 upload_path: str = "admin/images/create-image",
                 update_path: str = "admin/images/update-image/{id}",
                 user_agent: Optional[str] = None, timeout: float = 60, retries: int = 2,
                 delay: float = 0.5, transport: Optional[httpx.BaseTransport] = None,
                 sleep=time.sleep) -> None:
        base = (base_url or _first_env("IMAGEKIT_GALLERY_URL", "API_BASE_URL")).rstrip("/")
        token = token or _first_env("IMAGEKIT_GALLERY_TOKEN", "API_TOKEN")
        if not base:
            raise GalleryNotConfigured("gallery URL not set (IMAGEKIT_GALLERY_URL or API_BASE_URL)")
        if not token:
            raise GalleryNotConfigured("gallery token not set (IMAGEKIT_GALLERY_TOKEN or API_TOKEN)")
        self.key = base
        self.upload_path, self.update_path = upload_path, update_path
        self.retries, self.delay, self._sleep = retries, delay, sleep
        self.calls = 0
        ua = user_agent or _first_env("HTTP_USER_AGENT") or "ComparesImagekit/0.1"
        self.client = httpx.Client(
            base_url=base + "/", timeout=timeout, transport=transport,
            headers={"Authorization": f"Bearer {token}", "User-Agent": ua,
                     "Accept": "application/json"})

    def close(self) -> None:
        self.client.close()

    def _send(self, method: str, path: str, **kw) -> dict:
        last: Optional[Exception] = None
        for attempt in range(self.retries + 1):
            if self.calls and self.delay:
                self._sleep(self.delay)
            self.calls += 1
            t0 = time.monotonic()
            try:
                r = self.client.request(method, path, **kw)
            except (httpx.ConnectError, httpx.ConnectTimeout) as e:
                last = e                        # request never reached the server: safe to retry
                log.warning("gallery %s %s: %s (attempt %d)", method, path, type(e).__name__, attempt + 1)
            else:
                log.info("gallery %s %s -> %d (%.1fs)", method, path, r.status_code, time.monotonic() - t0)
                if r.status_code < 400:
                    try:
                        return r.json()
                    except ValueError:
                        raise GalleryError(f"{method} {path}: response is not JSON")
                last = GalleryError(f"{method} {path} -> HTTP {r.status_code}: {r.text[:200]}")
                log.error("gallery %s %s -> HTTP %d: %s", method, path, r.status_code, r.text[:200])
                if r.status_code not in (429, 503):
                    raise last                  # don't retry: it may have been saved already
            if attempt < self.retries:
                self._sleep(2 ** attempt)
        raise GalleryError(f"{method} {path} failed: {last}")

    @staticmethod
    def _image(body: dict) -> dict:
        data = body.get("data") if isinstance(body, dict) else None
        return data if isinstance(data, dict) else (body if isinstance(body, dict) else {})

    def upload(self, data: bytes, filename: str, alt: str, caption: str = "") -> GalleryImage:
        mime = mimetypes.guess_type(filename)[0] or "image/jpeg"
        body = self._send("POST", self.upload_path,
                          files={"file": (filename, data, mime)},
                          data={"fileName": filename, "alternativeText": alt, "caption": caption})
        img = self._image(body)
        image_id = img.get("_id") or img.get("id") or img.get("imageId")
        if not image_id:
            msg = body.get("message") if isinstance(body, dict) else ""
            raise GalleryError(f"upload returned no image id ({msg or 'no message'})")
        return GalleryImage(str(image_id), str(img.get("url") or ""))

    def annotate(self, image_id: str, fields: dict) -> None:
        self._send("PUT", self.update_path.format(id=image_id), json=fields)
