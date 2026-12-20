"""Push products to the CMS as drafts (Phase 7). Never publishes.

Publish rule (config.yaml `publish:`, decided by the owner):
    create -> isPublished: false, always sent
    update -> isPublished never sent (keeps the editor's choice)
    never  -> isPublished: true; check_publish_rule() refuses any such payload

Payload details and backend gotchas: categories/mobile/cms_api.md.
"""
from __future__ import annotations

import copy
import logging
import re
import time
from datetime import date
from typing import Dict, Iterable, List, Optional

from core.cms import CmsClient, CmsError, CmsNotConfigured
from core.config import settings

log = logging.getLogger(__name__)


class PublishRuleViolation(Exception):
    """A payload breaks the never-publish rule. Nothing is sent."""


def check_publish_rule(payload: dict, mode: str) -> None:
    """mode: "create" or "update". Raises PublishRuleViolation; never fixes the payload."""
    if "isPublished" in payload and payload["isPublished"] is not False:
        raise PublishRuleViolation(f"{mode} payload has isPublished={payload['isPublished']!r}")
    if mode == "create" and payload.get("isPublished") is not False:
        raise PublishRuleViolation("create payload must send isPublished: false")
    if mode == "update" and "isPublished" in payload:
        raise PublishRuleViolation("update payload must not send isPublished")


# --- writes --------------------------------------------------------------------------
class CmsWriter(CmsClient):
    """CmsClient plus authenticated writes (create / update model)."""

    def __init__(self, paths: dict, *, token: Optional[str] = None, **kw) -> None:
        super().__init__(paths, **kw)
        token = token if token is not None else settings.api_token
        if not token:
            raise CmsNotConfigured("API_TOKEN is not set")
        self.client.headers["Authorization"] = f"Bearer {token}"

    def _write(self, method: str, path: str, payload: dict) -> dict:
        if self.calls and self.delay:
            self._sleep(self.delay)
        self.calls += 1
        t0 = time.monotonic()
        try:
            r = self.client.request(method, path.lstrip("/"), json=payload)
        except Exception as e:                       # never retried: it may have been saved
            log.error("CMS %s %s failed: %s", method, path, e)
            raise CmsError(f"{method} {path}: {e}") from e
        log.info("CMS %s %s -> %d (%.1fs)", method, path, r.status_code, time.monotonic() - t0)
        if r.status_code >= 400:
            log.error("CMS %s %s -> HTTP %d: %s", method, path, r.status_code, r.text[:300])
            raise CmsError(f"{method} {path} -> HTTP {r.status_code}: {r.text[:300]}")
        try:
            return r.json()
        except ValueError:
            raise CmsError(f"{method} {path}: response is not JSON")

    def brands(self) -> List[dict]:
        body = self._get(self.paths["list_brands"], {})
        data = body.get("data") if isinstance(body, dict) else body
        if isinstance(data, dict):
            data = data.get("data") or data.get("results") or []
        return [b for b in (data or []) if isinstance(b, dict)]

    def create_model(self, payload: dict) -> str:
        check_publish_rule(payload, "create")
        body = self._write("POST", self.paths["create_model"], payload)
        data = body.get("data") if isinstance(body, dict) else None
        model_id = (data or {}).get("_id") if isinstance(data, dict) else None
        if not model_id:
            raise CmsError(f"create returned no model id: {str(body)[:300]}")
        return str(model_id)

    def get_model(self, model_id: str) -> dict:
        body = self._get(self.paths["get_model"].format(id=model_id), {})
        data = body.get("data") if isinstance(body, dict) else None
        return data if isinstance(data, dict) else {}

    def update_model(self, model_id: str, payload: dict) -> None:
        """PUT update-mobileModel with only the fields that change. The backend was fixed
        (2026-12-17, live on UAT) to touch brand / angleImage / otherImages only when sent.
        For an old backend, config `cms.send_current_refs_on_update: true` reads the model
        first and sends those three back unchanged (the old route crashed or wrote random ids
        on a partial payload)."""
        check_publish_rule(payload, "update")
        if self.paths.get("send_current_refs_on_update"):
            payload = with_current_refs(payload, self.get_model(model_id), model_id)
            check_publish_rule(payload, "update")
        self._write("PUT", self.paths["update_model"].format(id=model_id), payload)


# --- brand ids -----------------------------------------------------------------------
def _key(text: str) -> str:
    return re.sub(r"[^a-z0-9+]", "", (text or "").lower())


class BrandIndex:
    """Our brand name -> CMS brand _id. A sub-brand at the start of the model name wins
    ("Xiaomi Redmi Note 17" -> CMS brand "Redmi" if the CMS has it, else "Xiaomi")."""

    def __init__(self, cms_brands: Iterable[dict], aliases: Optional[Dict[str, List[str]]] = None):
        self.ids: Dict[str, str] = {}
        self.names: Dict[str, str] = {}           # CMS brand id -> CMS brand name
        for b in cms_brands:
            bid = str(b.get("_id") or b.get("id") or "")
            if not bid:
                continue
            self.names.setdefault(bid, str(b.get("name") or ""))
            for k in (b.get("name"), b.get("slug")):
                if k:
                    self.ids.setdefault(_key(k), bid)
        self.aliases = {_key(c): [_key(a) for a in (al or [])] for c, al in (aliases or {}).items()}

    def lookup(self, brand: str, model_name: str = "") -> Optional[str]:
        words = (model_name or "").split()
        if len(words) > 1 and _key(words[0]) == _key(brand):
            sub = _key(words[1])
            if sub in self.ids and sub in self.aliases.get(_key(brand), []):
                return self.ids[sub]
        for k in [_key(brand)] + self.aliases.get(_key(brand), []):
            if k in self.ids:
                return self.ids[k]
        return None


# --- payloads ------------------------------------------------------------------------
def model_only_name(full_name: str, brands: Iterable[str]) -> str:
    """CMS `name` holds the model only, not brand + model (owner rule).
    Leading brand words are removed: our brand and the CMS brand it was filed under.
      "OnePlus 16"                       -> "16"
      "Apple iPhone 18 Pro Max"          -> "iPhone 18 Pro Max"
      "Xiaomi Redmi Note 17" under Redmi -> "Note 17"
      "Xiaomi Redmi Note 17" under Xiaomi-> "Redmi Note 17"
    The full name is kept if nothing would be left."""
    name = (full_name or "").strip()
    cands = sorted({_key(b) for b in brands if b and _key(b)}, key=len, reverse=True)
    changed = True
    while changed:
        changed = False
        words = name.split()
        for n in range(len(words) - 1, 0, -1):          # longest leading run first
            if _key(" ".join(words[:n])) in cands:
                rest = " ".join(words[n:]).strip()
                if rest:
                    name, changed = rest, True
                break
    return name or (full_name or "").strip()



def slugify(text: str) -> str:
    text = (text or "").lower().replace("+", " plus ")
    return re.sub(r"[^a-z0-9]+", "-", text).strip("-")


def model_slug(row, brand_name: str = "") -> str:
    """Slug from the model-only name, like editors do: "18 Pro" -> "18-pro" (owner, 2026-12-16)."""
    return slugify(model_only_name(row["model_name"], [row["brand"], brand_name]))


KEYPAD_MAX_SCREEN = 4.0     # inches; same split as rules.yaml feature_phone_max_screen


def phone_type(clean: dict) -> str:
    """'Smart Phone' / 'Keypad phone', the values editors use in the CMS."""
    disp = (((clean or {}).get("specs") or {}).get("display") or {}).get("screenSize") or {}
    try:
        size = float(disp.get("value"))
    except (TypeError, ValueError):
        return "Smart Phone"
    return "Keypad phone" if size < KEYPAD_MAX_SCREEN else "Smart Phone"


def operating_system(clean: dict) -> str:
    """keySpecs.operatingSystem, e.g. 'Android v17' (the format editors use for oS)."""
    ks = (((clean or {}).get("specs") or {}).get("keySpecs") or {}).get("operatingSystem") or {}
    return str(ks.get("value") or "").strip()


def build_specs(clean: dict, mirror: Optional[Dict[str, str]] = None) -> dict:
    """clean_data specs, plus copies under old key names the public site still reads.
    mirror: {"rearCamera.shootingModes": "rearCamera.rearCameraShootingModes", ...}"""
    specs = copy.deepcopy((clean or {}).get("specs") or {})
    for target, source in (mirror or {}).items():
        s_sec, s_key = source.split(".", 1)
        t_sec, t_key = target.split(".", 1)
        val = (specs.get(s_sec) or {}).get(s_key)
        if val is not None and t_key not in (specs.get(t_sec) or {}):
            specs.setdefault(t_sec, {})[t_key] = copy.deepcopy(val)
    return specs


def _launched_at(d) -> Optional[str]:
    if isinstance(d, date):
        return f"{d.isoformat()}T00:00:00.000Z"
    return None


def _price(clean: dict) -> int:
    try:
        p = int(float((clean or {}).get("launch_price") or 0))
    except (TypeError, ValueError):
        p = 0
    return max(p, 0)


def _upcoming(row) -> bool:
    return row["launch_status"] in ("upcoming", "rumored")


def create_payload(row, *, brand_id: str, slug: str, images: dict,
                   mirror: Optional[Dict[str, str]] = None, brand_name: str = "") -> dict:
    clean = row["clean_data"] or {}
    upcoming = _upcoming(row)
    price = _price(clean)
    payload = {
        "name": model_only_name(row["model_name"], [row["brand"], brand_name]),
        "slug": slug,
        "brand": brand_id,
        "angleImage": images.get("angleImage"),
        "otherImages": list(images.get("otherImages") or []),
        "minPrice": price,
        "maxPrice": price,
        "specs": build_specs(clean, mirror),
        "phoneType": phone_type(clean),
        "isUpcoming": upcoming,            # what the public site queries
        "isUpcomming": upcoming,           # what the schema defines
        "status": "upcoming" if upcoming else "active",
        # always sent, even empty: the backend crashes without them (cms_api.md gotcha 1)
        "colors": list(images.get("colors") or []),
        "exterior": [],
        "interior": [],
        "isPublished": False,
    }
    os_name = operating_system(clean)
    if os_name:
        payload["oS"] = os_name
    launched = _launched_at(row["launch_date"])
    if launched:
        payload["launchedAt"] = launched
    check_publish_rule(payload, "create")
    return payload


def update_payload(row) -> dict:
    """needs_update: launch facts only (upcoming -> launched). Specs/images stay the editor's."""
    upcoming = _upcoming(row)
    payload = {"isUpcoming": upcoming, "isUpcomming": upcoming,
               "status": "upcoming" if upcoming else "active"}
    launched = _launched_at(row["launch_date"])
    if launched:
        payload["launchedAt"] = launched
    check_publish_rule(payload, "update")
    return payload


def _ref(value) -> Optional[str]:
    value = value.get("_id") if isinstance(value, dict) else value
    return str(value) if value else None


def with_current_refs(payload: dict, current: dict, model_id: str = "") -> dict:
    """payload + the model's current brand / angleImage / otherImages ids where it lacks them."""
    out = dict(payload)
    if not out.get("brand"):
        out["brand"] = _ref((current or {}).get("brand"))
    if not out.get("angleImage"):
        out["angleImage"] = _ref((current or {}).get("angleImage"))
    if "otherImages" not in out:
        out["otherImages"] = _ids((current or {}).get("otherImages"))
    missing = [k for k in ("brand", "angleImage") if not out.get(k)]
    if missing:
        raise CmsError(f"model {model_id} has no {' / '.join(missing)} in the CMS; not updating "
                       "(the update route would replace it with a random id)")
    return out


def _ids(values) -> List[str]:
    out = []
    for v in values or []:
        v = v.get("_id") if isinstance(v, dict) else v
        if v:
            out.append(str(v))
    return out


def image_update_payload(images: dict, current: Optional[dict] = None) -> dict:
    """Stage 2: the rest of the images and the colours, without undoing editor work.

    current = the model as the CMS has it now:
      - otherImages: the editor's images are kept, ours are added after them
      - colors: only sent when the model has none yet
      - angleImage: only sent when the model has none yet
    """
    current = current or {}
    have = _ids(current.get("otherImages"))
    payload: dict = {"otherImages": have + [i for i in images.get("otherImages") or []
                                            if i not in have]}
    if not current.get("colors") and images.get("colors"):
        payload["colors"] = list(images["colors"])
    if not current.get("angleImage") and images.get("angleImage"):
        payload["angleImage"] = images["angleImage"]
    check_publish_rule(payload, "update")
    return payload
