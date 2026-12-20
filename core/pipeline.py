"""Runs pipeline stages for any category. Stages are added phase by phase."""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

import yaml

from core import db, progress
from core.normalize import normalize_model
from core.fetcher import Fetcher, FetchError, SourceBlocked
from sources import listing_page, sitemap

log = logging.getLogger(__name__)


def _note(report, msg: str) -> None:
    """Add a line to the stage report and show it in the terminal log."""
    report.details.append(msg)
    bad = any(w in msg for w in ("FAILED", "failed", "stays raw", "unavailable"))
    log.log(logging.WARNING if bad else logging.INFO, msg)
CATEGORIES_DIR = Path(__file__).resolve().parent.parent / "categories"


def load_yaml(category: str, name: str) -> dict:
    path = CATEGORIES_DIR / category / name
    if not path.exists():
        return {}
    return yaml.safe_load(path.read_text()) or {}


@dataclass
class SourceResult:
    name: str
    found: int = 0
    new: int = 0
    error: Optional[str] = None
    blocked: bool = False
    warnings: List[str] = field(default_factory=list)
    urls: Optional[set] = None      # sitemap sources: every product URL listed (for drop detection)


@dataclass
class DiscoveryReport:
    category: str
    sources: List[SourceResult] = field(default_factory=list)
    gone: List[str] = field(default_factory=list)   # tracked but no longer in the sitemaps
    merged: int = 0           # extra pages folded into an existing product (variants, overlaps)
    network_merged: int = 0   # products whose pages differ by 4G/5G (treated as one phone)
    network_split: int = 0    # plain + "-5g" page pairs: plain one kept as the 4G phone

    @property
    def alerts(self) -> List[str]:
        out = []
        for s in self.sources:
            if s.blocked:
                out.append(f"{s.name}: BLOCKED - {s.error}")
            elif s.error:
                out.append(f"{s.name}: FAILED - {s.error}")
            elif s.found == 0:
                out.append(f"{s.name}: 0 results (layout changed or blocked?)")
        return out


_PARSERS = {"listing_page": listing_page.parse, "sitemap": sitemap.parse}


def discover(category: str, *, fetcher: Optional[Fetcher] = None,
             engine=None, only: Optional[str] = None) -> DiscoveryReport:
    """Stage 1: fetch each source page once, extract listings, save as `discovered`."""
    srcs = load_yaml(category, "sources.yaml").get("sources") or []
    resolver = listing_page.BrandResolver(load_yaml(category, "brands.yaml").get("brands") or {})
    report = DiscoveryReport(category)
    own_fetcher = fetcher is None
    fetcher = fetcher or Fetcher()
    collected = []        # (SourceResult, source config, Listing), saved after all are read
    try:
        for src in srcs:
            if only and src["name"] != only:
                continue
            if src.get("enabled", True) is False:
                continue
            res = SourceResult(src["name"])
            report.sources.append(res)
            parser = _PARSERS.get(src.get("type", "listing_page"))
            if parser is None:
                res.error = f"unknown source type {src.get('type')!r}"
                continue
            log.info("discover: reading %s (%s)", src["name"], src["url"])
            try:
                html = fetcher.get_text(src["url"])
            except SourceBlocked as e:
                res.blocked, res.error = True, str(e)
                log.error("discover: %s is blocking us: %s", src["name"], e)
                continue
            except FetchError as e:
                res.error = str(e)
                log.error("discover: %s could not be read: %s", src["name"], e)
                continue
            listings, res.warnings = parser(html, src, resolver)
            res.found = len(listings)
            log.info("discover: %s: %d products found", src["name"], res.found)
            for w in res.warnings or []:
                log.warning("discover: %s: %s", src["name"], w)
            if src.get("min_results") and 0 < res.found < src["min_results"]:
                res.error = (f"only {res.found} products, expected at least {src['min_results']} "
                             "(layout change or partial block?)")
                log.warning("discover: %s: %s", src["name"], res.error)
            if src.get("type") == "sitemap" and not res.error:
                res.urls = {i.source_url for i in listings}
            collected.extend((res, src, item) for item in listings)

        # One row per product. A product can appear several times: in several sources (just
        # launched but still on the upcoming list) and, on 91mobiles, as variant pages
        # (`...-s26-fe` and `...-s26-fe-256gb`) that normalise to the same name. Group first,
        # then save ONE representative per product, so nothing flips between runs:
        #   launch status: launched wins over upcoming/rumored
        #   page/name: listing-page entry first (proper name + date), then the most-launched
        #              page, then the shortest URL (the base page, not a 256gb variant)
        from core.normalize import normalize_brand, normalize_model
        LAUNCH_RANK = {"launched": 3, "upcoming": 2, "rumored": 1}
        groups: Dict[tuple, list] = {}
        for res, src, it in collected:
            norm = normalize_model(it.model_name, it.brand)
            key = (normalize_brand(it.brand), norm) if norm else (it.source_url, it.model_name)
            groups.setdefault(key, []).append((res, src, it))
        # 4G and 5G versions are different phones (decided 2026-12-14). Names drop "5G" (it
        # is the default), but when 91mobiles has BOTH a plain page and a "-5g" page for one
        # name, the plain one is the 4G phone (Galaxy A07 vs Galaxy A07 5G): split it off.
        from dataclasses import replace as _replace
        split = 0
        for key in list(groups):
            members = groups[key]
            toks = {_network_token(m[2].source_url or "") for m in members}
            if None in toks and "5g" in toks:
                plain = [m for m in members if _network_token(m[2].source_url or "") is None]
                groups[key] = [m for m in members if m not in plain]
                for res, src, it in plain:
                    it4 = _replace(it, model_name=f"{it.model_name} 4G")
                    k4 = (normalize_brand(it.brand), normalize_model(it4.model_name, it.brand))
                    groups.setdefault(k4, []).append((res, src, it4))
                split += 1
        net_merged = 0
        for members in groups.values():
            members.sort(key=lambda t: (t[1].get("type") == "sitemap",
                                        -LAUNCH_RANK.get(t[2].launch_status, 0),
                                        len(t[2].source_url or ""), t[2].source_url or ""))
            res, src, rep = members[0]
            status = max((m[2].launch_status for m in members), key=lambda x: LAUNCH_RANK.get(x, 0))
            date = next((m[2].launch_date for m in members if m[2].launch_date), None)
            urls = {m[2].source_url for m in members if m[2].source_url}
            if len({_network_token(u) for u in urls}) > 1:     # e.g. "-4g" page and "-5g" page
                net_merged += 1
            try:
                _, created = db.upsert_discovered(
                    category=category, source=src["name"], brand=rep.brand, model_name=rep.model_name,
                    launch_status=status, launch_date=date, source_url=rep.source_url, engine=engine)
                res.new += int(created)
            except ValueError as e:
                res.warnings.append(f"{rep.model_name!r}: {e}")
        report.merged = sum(len({m[2].source_url for m in g}) - 1 for g in groups.values())
        report.network_merged = net_merged
        report.network_split = split
    finally:
        if own_fetcher:
            fetcher.close()
    report.gone = _gone_from_sitemaps(category, report, engine)
    return report


def _network_token(url: str) -> Optional[str]:
    """'4g' / '5g' if the product URL's slug names a network, else None."""
    m = re.search(r"(?:^|-)([45]g)(?:-|$)", url.rsplit("/", 1)[-1].replace("-price-in-india", ""))
    return m.group(1) if m else None


def _gone_from_sitemaps(category: str, report, engine) -> List[str]:
    """Launched products we track that no full sitemap lists any more (probably discontinued).
    Report only; nothing is changed. Needs every sitemap source to have succeeded."""
    sm = [s for s in report.sources if s.urls is not None]
    total = [s for s in (load_yaml(category, "sources.yaml").get("sources") or [])
             if s.get("type") == "sitemap" and s.get("enabled", True) is not False]
    if not sm or len(sm) != len(total):
        return []
    listed = set().union(*(s.urls for s in sm))
    pattern = re.compile(total[0]["url_pattern"])
    gone = []
    for status in db.STATUSES:
        for r in db.list_by_status(category, [status], engine=engine):
            u = r["source_url"] or ""
            if r["launch_status"] == "launched" and pattern.match(u) and u not in listed:
                gone.append(r["model_name"])
    return sorted(gone)


# --- Stage 2: DB check (Phase 3) -------------------------------------------
# Rows checked each run: new arrivals (`discovered`) and `new` ones (an editor may have added
# the product by hand since the last run). `exists` rows are not re-checked every run: when
# their launch status changes, db.upsert_discovered sends them back to `discovered`.
CHECK_STATUSES = (db.DISCOVERED, db.NEW)


@dataclass
class CheckReport:
    category: str
    counts: Dict[str, int] = field(default_factory=dict)
    reviews: List[str] = field(default_factory=list)
    error: Optional[str] = None
    api_calls: int = 0


def check(category: str, *, client=None, engine=None, limit: Optional[int] = None) -> CheckReport:
    from core.cms import CmsClient, CmsError, CmsNotConfigured
    from core.matcher import Matcher

    report = CheckReport(category)
    paths = (load_yaml(category, "config.yaml").get("cms") or {})
    own = client is None
    try:
        client = client or CmsClient(paths)
    except CmsNotConfigured as e:
        report.error = f"skipped: {e}"
        return report
    resolver = listing_page.BrandResolver(load_yaml(category, "brands.yaml").get("brands") or {})
    matcher = Matcher(client, resolver)
    try:
        rows = db.list_by_status(category, CHECK_STATUSES, engine=engine)
        # under a per-run cap: fresh finds first, listing-page finds before sitemap ones
        rows.sort(key=lambda r: (r["status"] != db.DISCOVERED, "sitemap" in (r["source"] or ""), r["id"]))
        for row in progress.track("check", rows[:limit] if limit else rows, name=lambda r: r["model_name"]):
            try:
                res = matcher.match(row["brand"], row["model_name"], row["launch_status"])
            except CmsError as e:
                report.error = f"CMS error, stopped: {e}"
                log.error("check: %s", report.error)
                break
            log.info("check: %s %s -> %s%s", row["brand"], row["model_name"], res.outcome,
                     f" ({res.reason})" if res.reason else
                     (f" (CMS {res.cms.id})" if res.cms else ""))
            fields = {"cms_product_id": res.cms.id if res.cms and res.outcome != db.NEEDS_REVIEW else None}
            if res.reason:
                fields["error_message"] = res.reason
            if res.outcome != row["status"] or fields["cms_product_id"] != row["cms_product_id"] \
                    or res.reason != (row["error_message"] or ""):
                db.set_status(row["id"], res.outcome, engine=engine, **fields)
            report.counts[res.outcome] = report.counts.get(res.outcome, 0) + 1
            if res.outcome == db.NEEDS_REVIEW:
                report.reviews.append(f"{row['model_name']}: {res.reason}")
    finally:
        report.api_calls = client.calls
        if own:
            client.close()
    return report


# --- Stage 3: raw spec fetch (Phase 4) -------------------------------------
# `new` rows, plus rows this stage failed before (error starts with "raw:"): a phone that
# had no brand page yet (upcoming) is retried every run until its page appears.
RAW_PREFIX = "raw: "


@dataclass
class RawReport:
    category: str
    counts: Dict[str, int] = field(default_factory=dict)
    details: List[str] = field(default_factory=list)


def fetch_raw(category: str, *, statuses=(db.NEW,), fetcher: Optional[Fetcher] = None,
              engine=None, limit: Optional[int] = None, brand: Optional[str] = None) -> RawReport:
    from sources.brand_page import BrandSite, NotFound

    sites_cfg = load_yaml(category, "brand_sites.yaml")
    report = RawReport(category)
    own = fetcher is None
    fetcher = fetcher or Fetcher()
    sites: Dict[str, BrandSite] = {}

    rows = db.list_by_status(category, statuses, engine=engine)
    rows += [r for r in db.list_by_status(category, [db.FAILED], engine=engine)
             if (r["error_message"] or "").startswith(RAW_PREFIX) and db.FAILED not in statuses]
    if brand:
        rows = [r for r in rows if r["brand"] in brand.lower().split(",")]
    # Per-run caps hit the least important rows: listing-page finds (newest phones) first,
    # then launched before upcoming, oldest first.
    rows.sort(key=lambda r: ("sitemap" in (r["source"] or ""), r["launch_status"] == "upcoming", r["id"]))
    if limit:
        rows = rows[:limit]

    def bump(k):
        report.counts[k] = report.counts.get(k, 0) + 1

    order = load_yaml(category, "config.yaml").get("spec_sources") or ["brand_site"]
    blocked_sources: set = set()   # a source that blocks us is not asked again this run

    def site_for(source: str, row) -> tuple:
        """(BrandSite, url) for this source and row, or (None, reason)."""
        if source == "brand_site":
            cfg = sites_cfg.get(row["brand"])
            if not cfg:
                return None, f"no brand site configured for {row['brand']}"
            key = row["brand"]
            url = None
        else:
            cfg = sites_cfg.get(source)
            if not cfg:
                return None, f"{source}: not configured"
            url = row["source_url"] or ""
            if not re.search(cfg["find"]["url_pattern"], url):
                return None, f"{source}: no {source} link for this product"
            key = source
        if key not in sites:
            sites[key] = BrandSite(key, cfg, fetcher.get_text)
        return sites[key], url

    try:
        for row in progress.track("raw", rows, name=lambda r: r["model_name"]):
            name = row["model_name"]
            reasons, kind, tried = [], "not_found", False
            for source in order:
                if source in blocked_sources:
                    reasons.append(f"{source}: blocked earlier this run")
                    kind = "blocked"
                    continue
                site, url = site_for(source, row)
                if site is None:
                    reasons.append(url)
                    continue
                tried = True
                log.info("raw: %s: downloading specs from %s", name, source)
                try:
                    raw = site.fetch(name, url=url)
                except NotFound as e:
                    reasons.append(f"{source}: {e}")
                    continue
                except SourceBlocked as e:
                    blocked_sources.add(source)
                    reasons.append(f"{source}: blocked: {e}")
                    kind = "blocked"
                    continue
                except FetchError as e:
                    reasons.append(f"{source}: {e}")
                    kind = "fetch_error"
                    continue
                if raw.row_count < 20:
                    reasons.append(f"{source}: only {raw.row_count} spec rows")
                    kind = "too_few_rows"
                    continue
                data = raw.to_json(f"brand_site:{row['brand']}" if source == "brand_site" else source)
                extra = {}
                pn = (data.get("page_name") or "").strip()
                if pn and pn != row["model_name"] and len(pn) <= 80:
                    extra["model_name"] = pn     # sitemap names come from the URL slug
                db.set_status(row["id"], db.RAW, raw_data=data, engine=engine, **extra)
                bump("raw")
                miss = f" (missing: {', '.join(raw.missing)})" if raw.missing else ""
                _note(report, 
                    f"{name}: {source}, {raw.row_count} rows, {len(raw.images)} images{miss}")
                break
            else:
                if not tried and kind == "not_found":
                    kind = "no_source"       # nothing to try: no link, no brand site configured
                db.mark_failed(row["id"], RAW_PREFIX + " | ".join(reasons), engine=engine)
                bump(kind)
                _note(report, f"{name}: FAILED - {' | '.join(reasons)}")
    finally:
        if own:
            fetcher.close()
    return report


# --- Stage 4: cleaning (Phase 5) --------------------------------------------
AI_PREFIX = "ai: "


@dataclass
class CleanReport:
    category: str
    counts: Dict[str, int] = field(default_factory=dict)
    details: List[str] = field(default_factory=list)
    ai_calls: int = 0


def clean(category: str, *, ai=None, engine=None, limit: Optional[int] = None,
          use_ai: bool = True, check_url=None, redo: bool = False,
          ai_mode: Optional[str] = None) -> CleanReport:
    """raw -> clean. Rules map what they can; the AI places leftovers. If the AI is
    configured but every provider fails, the row stays `raw` and is retried next run.
    If no AI is configured, leftovers go to clean_data.extras and the row is noted."""
    from core.ai import AIClient, AIUnavailable
    from core.ai_fill import ai_fill
    from core.cleaner import RuleCleaner
    from core.validator import Validator

    report = CleanReport(category)
    rule = RuleCleaner(category)
    validator = Validator(category, check_url=check_url)
    ai_error = None
    # Specs are cleaned by scripts. The AI is only a last resort ("fallback"): used when the
    # rules placed less than `min_rules_share` of a page's rows (e.g. 91mobiles changed its
    # layout). Otherwise leftovers go to clean_data.extras with no note. mode: off | fallback | always
    spec_ai = load_yaml(category, "config.yaml").get("spec_ai") or {}
    ai_mode = str(ai_mode or spec_ai.get("mode", "fallback")).lower()
    min_share = float(spec_ai.get("min_rules_share", 0.6))
    if ai_mode in ("off", "false", "none"):
        use_ai = False
    if use_ai and ai is None:
        try:
            ai = AIClient()
        except AIUnavailable as e:
            ai_error = str(e)

    def bump(k):
        report.counts[k] = report.counts.get(k, 0) + 1

    rows = db.list_by_status(category, [db.RAW], engine=engine)
    if redo:   # re-clean already-cleaned products after a cleaning-rule change (not pushed ones)
        rows += [r for r in db.list_by_status(category, [db.CLEAN, db.NEEDS_REVIEW], engine=engine)
                 if r["raw_data"] and (r["status"] == db.CLEAN or not r["error_message"]
                                       or r["error_message"].startswith(VALIDATION_PREFIX))]
    for row in progress.track("clean", rows[:limit] if limit else rows, name=lambda r: r["model_name"]):
        raw = row["raw_data"] or {}
        res = rule.clean(raw)
        provider = "rules"
        note = None
        if res.unmapped and ai is not None and ai_mode != "always":
            placed = res.filled()
            share = placed / float(placed + len(res.unmapped))
            if share >= min_share:              # normal page: scripts are enough
                res.extras.extend(res.unmapped)
                res.unmapped = []
        if res.unmapped:
            if ai is not None:
                log.info("clean: %s: rules placed %d rows, %d left: asking AI",
                         row["model_name"], res.filled(), len(res.unmapped))
                try:
                    provider = "rules+" + ai_fill(res, rule, ai, product=row["model_name"])
                    report.ai_calls += 1
                except AIUnavailable as e:
                    db.set_status(row["id"], db.RAW, error_message=f"{AI_PREFIX}{e}", engine=engine)
                    bump("ai_failed")
                    _note(report, f"{row['model_name']}: stays raw ({e})")
                    continue
            else:
                if use_ai:   # last resort wanted but no AI available: say so
                    note = f"{AI_PREFIX}skipped ({ai_error or 'disabled'}); {len(res.unmapped)} rows in extras"
                res.extras.extend(res.unmapped)
                res.unmapped = []
        rule.finalize(res)
        clean_data = {
            "specs": res.specs,
            "extras": res.extras,
            "problems": res.problems,
            "images": raw.get("images") or [],
            "launch_price": raw.get("launch_price"),
            "source": raw.get("source"),
            "source_url": raw.get("spec_url"),
        }
        status, msg = _apply_validation(validator, row, clean_data, note)
        db.set_status(row["id"], status, clean_data=clean_data, ai_provider=provider,
                      error_message=msg, engine=engine)
        bump(status)
        _note(report, f"{row['model_name']}: {res.filled()} keys via {provider}"
                              + (f", {len(res.extras)} extras" if res.extras else "")
                              + _validation_note(clean_data["validation"]))
    return report


# --- Stage 5: validation (Phase 6) ------------------------------------------
VALIDATION_PREFIX = "validation: "


def _apply_validation(validator, row, clean_data: dict, note: Optional[str] = None):
    """Validates clean_data in place. Returns (status, error_message)."""
    val = validator.validate(clean_data, upcoming=row["launch_status"] == "upcoming",
                             name=row["model_name"] or "")
    clean_data["validation"] = val.to_json()
    notes = [n for n in (note,) if n]
    if not val.ok:
        if all(i.code == "images" for i in val.errors):
            # no usable image: skipped, not an editor case; the spec fetch retries it next run,
            # when 91mobiles may have added photos (owner, 2026-12-15)
            return db.FAILED, RAW_PREFIX + "no usable image on 91mobiles yet; retried next run"
        return db.NEEDS_REVIEW, VALIDATION_PREFIX + val.summary() + (f" | {note}" if note else "")
    if val.warnings:
        notes.insert(0, f"{len(val.warnings)} warning(s): " + val.summary())
    return db.CLEAN, " | ".join(notes) or None


def _validation_note(v: dict) -> str:
    if not v["ok"]:
        return f" -> needs_review ({v['errors']} errors)"
    return f", {v['warnings']} warnings" if v["warnings"] else ""


@dataclass
class ValidateReport:
    category: str
    counts: Dict[str, int] = field(default_factory=dict)
    details: List[str] = field(default_factory=list)
    images_checked: int = 0


def validate(category: str, *, engine=None, check_url=None, limit: Optional[int] = None) -> ValidateReport:
    """Re-validate products already cleaned: `clean` rows, and `needs_review` rows that were
    put there by validation (not by matching). Use after changing rules.yaml."""
    from core.validator import Validator
    validator = Validator(category, check_url=check_url)
    report = ValidateReport(category)
    rows = [r for r in db.list_by_status(category, [db.CLEAN, db.NEEDS_REVIEW], limit=limit, engine=engine)
            if r["status"] == db.CLEAN or (r["error_message"] or "").startswith(VALIDATION_PREFIX)]
    for row in progress.track("validate", rows, name=lambda r: r["model_name"]):
        cd = dict(row["clean_data"] or {})
        if not cd.get("specs"):
            continue
        old = row["error_message"] or ""
        keep = next((p.strip() for p in old.split(" | ") if p.strip().startswith(AI_PREFIX)), None)
        status, msg = _apply_validation(validator, row, cd, keep)
        db.set_status(row["id"], status, clean_data=cd, error_message=msg, engine=engine)
        report.counts[status] = report.counts.get(status, 0) + 1
        report.images_checked += cd["validation"]["images_checked"]
        if cd["validation"]["issues"]:
            _note(report, f"{row['model_name']}: {status}: " + "; ".join(
                f"[{i['severity'][0].upper()}] {i['field']}: {i['message']}" for i in cd["validation"]["issues"]))
    return report


# --- Stage 6: push to the CMS as drafts (Phase 7) -----------------------------
# Never publishes: see core/publisher.check_publish_rule and config.yaml `publish:`.
PUSH_PREFIX = "push: "
IMAGES_PREFIX = "images: "


@dataclass
class PushReport:
    category: str
    counts: Dict[str, int] = field(default_factory=dict)
    details: List[str] = field(default_factory=list)
    images: Dict[str, int] = field(default_factory=dict)
    previews: List[dict] = field(default_factory=list)      # dry run: payloads not sent


def _image_tools(category: str, cfg: dict, *, fetcher, checker, kit, engine, gallery=None):
    from imagecheck import ImageChecker
    from imagekit import ImageKit, UploadStore
    from core.images import ProductImages
    icfg = cfg.get("images") or {}
    checker = checker or ImageChecker(min_long_side=int(icfg.get("min_long_side", 0)),
                                      min_short_side=int(icfg.get("min_short_side", 0)),
                                      allow_photos=bool(icfg.get("allow_photos", True)),
                                      min_confidence=float(icfg.get("min_confidence", 0.7)))
    if kit is None:
        from core.config import ROOT
        from imagekit.kit import DEFAULT_ALT, DEFAULT_FILE
        kit = ImageKit(gallery, UploadStore(str(ROOT / "imagekit.db")),
                       alt_template=icfg.get("alt_template", DEFAULT_ALT),
                       file_template=icfg.get("file_template", DEFAULT_FILE))
    images = ProductImages(category, icfg, fetcher=fetcher, checker=checker, kit=kit, engine=engine)
    if icfg.get("colours_source") == "smartprix" and fetcher is not None:
        from sources.smartprix import SmartprixColours
        sp = SmartprixColours(fetcher)
        images.colour_lookup = lambda row: sp.lookup(row["brand"], row["model_name"])
    return images


def _add(counter: Dict[str, int], step) -> None:
    for k in ("downloaded", "checked", "ok", "rejected", "identified", "uploaded", "reused", "failed"):
        counter[k] = counter.get(k, 0) + getattr(step, k)


def _already_in_cms(writer, row) -> Optional[str]:
    """Last safety net before creating: an exact name/slug match means the CMS check was
    skipped or missed it. Returns the CMS model description, or None."""
    from core.publisher import slugify as pslug
    name = re.sub(r"\s+5g$", "", row["model_name"], flags=re.I)
    want_norm = normalize_model(row["model_name"], row["brand"])
    for m in writer.search_models(name, limit=20):
        if m.slug == pslug(row["model_name"]) or normalize_model(m.name, row["brand"]) == want_norm:
            return f"{m.name} ({m.id})"
    return None


def _slug_taken(writer, slug: str) -> Optional[str]:
    """The CMS product already using `slug` (slugs are unique in the CMS), or None.
    Owner rule (2026-12-16): a duplicate slug fails the phone; no brand-prefixed fallback."""
    for m in writer.search_models(slug.replace("-", " "), limit=50):
        if m.slug == slug:
            return f"{m.name} ({m.brand_name or 'no brand'}, {m.id})"
    return None


def push(category: str, *, writer=None, fetcher: Optional[Fetcher] = None, checker=None,
         kit=None, gallery=None, engine=None, limit: Optional[int] = None,
         dry_run: bool = False) -> PushReport:
    """clean -> published (created as a draft with specs + main image).
    needs_update -> exists (launch facts updated on the existing CMS model).

    dry_run: build every payload, send nothing to the CMS (images are not uploaded either;
    angleImage shows as a placeholder)."""
    from core.cms import CmsError, CmsNotConfigured
    from core.publisher import (BrandIndex, CmsWriter, PublishRuleViolation, create_payload,
                                model_slug, slugify as pslug, update_payload)
    from imagekit.testing import FakeGallery
    from imagevision import VisionUnavailable

    cfg = load_yaml(category, "config.yaml")
    pub = cfg.get("publish") or {}
    mirror = pub.get("mirror_keys") or {}
    report = PushReport(category)

    def bump(k):
        report.counts[k] = report.counts.get(k, 0) + 1

    # Real run: reads and writes. Dry run: still READS from the API when it is configured
    # (brand ids, duplicate check) so the preview shows real values, but never writes:
    # every create/update below sits after an `if dry_run: continue`.
    own_writer = writer is None
    if own_writer:
        try:
            writer = CmsWriter(cfg["cms"])        # raises CmsNotConfigured
        except CmsNotConfigured:
            if not dry_run:
                raise
            writer, own_writer = None, False
    own_fetcher = fetcher is None
    fetcher = fetcher or Fetcher()
    if gallery is None and kit is None:
        if dry_run:
            gallery = FakeGallery()
        else:
            from imagekit import CmsGallery
            cms = cfg.get("cms") or {}
            gallery = CmsGallery(upload_path=cms.get("upload_image", "admin/images/create-image"),
                                 update_path=cms.get("update_image", "admin/images/update-image/{id}"))
    images = _image_tools(category, cfg, fetcher=fetcher, checker=checker, kit=kit,
                          engine=engine, gallery=gallery)
    if dry_run and images.kit.gallery is not None and not isinstance(images.kit.gallery, FakeGallery):
        images.kit.gallery = FakeGallery()
    try:
        brands = BrandIndex(writer.brands() if writer else [],
                            (load_yaml(category, "brands.yaml").get("brands") or {}))

        # needs_update: existing CMS models whose launch status changed
        for row in progress.track("update", db.list_by_status(category, [db.NEEDS_UPDATE], limit=limit, engine=engine),
                                  name=lambda r: r["model_name"]):
            if not row["cms_product_id"]:
                continue
            payload = update_payload(row)
            if dry_run:
                report.previews.append({"id": row["id"], "mode": "update",
                                        "cms_id": row["cms_product_id"], "payload": payload})
                bump("would_update")
                continue
            log.info("update: %s: sending %s to CMS model %s", row["model_name"],
                     ", ".join(payload), row["cms_product_id"])
            try:
                writer.update_model(row["cms_product_id"], payload)
            except (CmsError, PublishRuleViolation) as e:
                db.set_status(row["id"], db.NEEDS_UPDATE, error_message=f"{PUSH_PREFIX}{e}",
                              engine=engine)
                bump("failed")
                _note(report, f"{row['model_name']}: update failed ({e})")
                continue
            db.set_status(row["id"], db.EXISTS, engine=engine)
            bump("updated")
            _note(report, f"{row['model_name']}: launch info updated in CMS")

        from core.images import ImageStep
        ai_error = None
        if checker is None and kit is None:
            try:
                from imagevision import VisionClient
                VisionClient()
            except VisionUnavailable as e:
                ai_error = str(e)
        clean_rows = db.list_by_status(category, [db.CLEAN], limit=limit, engine=engine)
        if ai_error and not dry_run:
            report.counts["waiting_images"] = len(clean_rows)
            _note(report, f"{len(clean_rows)} clean products wait: image check needs a "
                                  f"vision AI ({ai_error})")
            clean_rows = []
        for row in progress.track("push", clean_rows, name=lambda r: r["model_name"]):
            name = row["model_name"]
            brand_id = brands.lookup(row["brand"], name) if writer else f"<brand:{row['brand']}>"
            brand_name = brands.names.get(brand_id, "") if writer else ""
            if not brand_id:
                db.set_status(row["id"], db.NEEDS_REVIEW, engine=engine,
                              error_message=f"{PUSH_PREFIX}brand '{row['brand']}' is not in the CMS; "
                                            "an editor must create it first")
                bump("needs_review")
                _note(report, f"{name}: brand {row['brand']} missing in CMS")
                continue
            if writer:
                taken = _slug_taken(writer, model_slug(row, brand_name))
                if taken:
                    db.set_status(row["id"], db.FAILED, engine=engine,
                                  error_message=f"{PUSH_PREFIX}slug '{model_slug(row, brand_name)}' is "
                                                f"already used by {taken}; not created")
                    bump("failed")
                    _note(report, f"{name}: slug already used by {taken}")
                    continue
                dup = _already_in_cms(writer, row)
                if dup:
                    db.set_status(row["id"], db.NEEDS_REVIEW, engine=engine,
                                  error_message=f"{PUSH_PREFIX}looks like it is already in the CMS: {dup}")
                    bump("needs_review")
                    _note(report, f"{name}: already in CMS? {dup}")
                    continue

            if ai_error:                               # dry run without a vision AI
                payload = create_payload(row, brand_id=brand_id, slug=model_slug(row, brand_name), brand_name=brand_name,
                                         images={"angleImage": "<main image: needs vision AI>"},
                                         mirror=mirror)
                report.previews.append({"id": row["id"], "mode": "create", "payload": payload,
                                        "note": "images not checked (no vision AI)"})
                bump("would_create")
                continue
            step = ImageStep()
            log.info("push: %s: checking images", name)
            which = "none" if dry_run else ((cfg.get("images") or {}).get("upload_on_push") or "main")
            try:
                images.process(row, step, which=which)
            except VisionUnavailable as e:
                db.set_status(row["id"], db.CLEAN, engine=engine,
                              error_message=f"{PUSH_PREFIX}image check needs a vision AI ({e})")
                bump("waiting_images")
                from core.ai import explain_ai_error
                _note(report, f"{name}: waiting, image AI unavailable: {explain_ai_error(e)}")
                _add(report.images, step)
                break                                  # same for every product: stop here
            _add(report.images, step)
            fields, flags = images.cms_fields(row["id"])
            if dry_run:     # nothing uploaded: show which source images would be sent
                usable = [im for im in db.list_images(row["id"], engine=engine)
                          if im["check_status"] == db.IMG_OK]
                main = next((im for im in usable if im["role"] == "main"), None)
                if main:
                    fields = {"angleImage": f"<upload of {main['source_url']}>",
                              "otherImages": [f"<upload of {im['source_url']}>"
                                              for im in usable if im is not main]}
            if not fields.get("angleImage"):
                why = "; ".join(step.errors[:2]) or "no image passed the check"
                db.set_status(row["id"], db.CLEAN, engine=engine,
                              error_message=f"{PUSH_PREFIX}waiting for a usable main image ({why})")
                bump("waiting_images")
                _note(report, f"{name}: no usable main image yet")
                continue
            payload = create_payload(row, brand_id=brand_id, slug=model_slug(row, brand_name), brand_name=brand_name,
                                     images={"angleImage": fields["angleImage"],
                                             # main-only pushes leave the rest to stage 2
                                             "otherImages": (fields.get("otherImages") or [])
                                             if which == "all" or dry_run else [],
                                             "colors": (fields.get("colors") or [])
                                             if which == "all" else []},
                                     mirror=mirror)
            pending = images.pending(row["id"])
            note = f"{IMAGES_PREFIX}{pending} more image(s) to upload" if pending else None
            if dry_run:
                report.previews.append({"id": row["id"], "mode": "create", "payload": payload,
                                        "note": note})
                bump("would_create")
                continue
            log.info("push: %s: creating draft in CMS (slug %s, brand %s)", name,
                     payload.get("slug"), brand_id)
            try:
                cms_id = writer.create_model(payload)
            except (CmsError, PublishRuleViolation) as e:
                db.set_status(row["id"], db.CLEAN, engine=engine,
                              error_message=f"{PUSH_PREFIX}{e}")
                bump("failed")
                _note(report, f"{name}: create failed ({e})")
                continue
            db.set_status(row["id"], db.PUBLISHED, cms_product_id=cms_id, error_message=note,
                          engine=engine)
            bump("pushed")
            _note(report, f"{name}: draft created ({cms_id})"
                                  + (f", {pending} images pending" if pending else ""))
    finally:
        if own_fetcher:
            fetcher.close()
        if own_writer:
            writer.close()
    return report


# --- Stage 7: full image fill (Phase 7, run when you choose) -----------------------
@dataclass
class ImagesReport:
    category: str
    counts: Dict[str, int] = field(default_factory=dict)
    details: List[str] = field(default_factory=list)
    images: Dict[str, int] = field(default_factory=dict)


def fill_images(category: str, *, writer=None, fetcher: Optional[Fetcher] = None, checker=None,
                kit=None, gallery=None, engine=None, limit: Optional[int] = None,
                ids: Optional[List[int]] = None) -> ImagesReport:
    """Pushed products with images still to upload: upload them, then add otherImages and
    colors to the CMS model (editor's images and colours are kept; isPublished untouched)."""
    from core.cms import CmsError
    from core.images import ImageStep
    from core.publisher import CmsWriter, PublishRuleViolation, image_update_payload
    from imagevision import VisionUnavailable

    cfg = load_yaml(category, "config.yaml")
    report = ImagesReport(category)

    def bump(k):
        report.counts[k] = report.counts.get(k, 0) + 1

    own_writer = writer is None
    writer = writer or CmsWriter(cfg["cms"])
    own_fetcher = fetcher is None
    fetcher = fetcher or Fetcher()
    if gallery is None and kit is None:
        from imagekit import CmsGallery
        cms = cfg.get("cms") or {}
        gallery = CmsGallery(upload_path=cms.get("upload_image", "admin/images/create-image"),
                             update_path=cms.get("update_image", "admin/images/update-image/{id}"))
    images = _image_tools(category, cfg, fetcher=fetcher, checker=checker, kit=kit,
                          engine=engine, gallery=gallery)
    try:
        rows = db.list_by_status(category, [db.PUBLISHED], engine=engine)
        if ids:
            rows = [r for r in rows if r["id"] in set(ids)]
        else:
            rows = [r for r in rows if r["cms_product_id"] and
                    (images.pending(r["id"]) or not db.list_images(r["id"], engine=engine))]
        for row in progress.track("images", rows[:limit] if limit else rows, name=lambda r: r["model_name"]):
            if not row["cms_product_id"]:
                continue
            step = ImageStep()
            try:
                images.process(row, step, which="all")
            except VisionUnavailable as e:
                bump("waiting")
                _note(report, f"{row['model_name']}: image AI unavailable ({e})")
                _add(report.images, step)
                break
            _add(report.images, step)
            fields, flags = images.cms_fields(row["id"])
            log.info("images: %s: updating CMS model %s", row["model_name"], row["cms_product_id"])
            try:
                current = writer.get_model(row["cms_product_id"])
                payload = image_update_payload(fields, current)
                writer.update_model(row["cms_product_id"], payload)
            except (CmsError, PublishRuleViolation) as e:
                db.set_status(row["id"], db.PUBLISHED, engine=engine,
                              error_message=f"{IMAGES_PREFIX}CMS update failed ({e})")
                bump("failed")
                _note(report, f"{row['model_name']}: CMS update failed ({e})")
                continue
            left = images.pending(row["id"])
            notes = list(flags) + ([f"{left} image(s) still to upload"] if left else [])
            if "colors" not in payload and fields.get("colors"):
                notes.append("colours kept as the editor set them")
            db.set_status(row["id"], db.PUBLISHED, engine=engine,
                          error_message=(IMAGES_PREFIX + "; ".join(notes)) if notes else None)
            bump("done" if not left else "partial")
            _note(report, 
                f"{row['model_name']}: {len(payload.get('otherImages', []))} images, "
                f"{len(payload.get('colors', []))} colours" + (f" ({'; '.join(notes)})" if notes else ""))
    finally:
        if own_fetcher:
            fetcher.close()
        if own_writer:
            writer.close()
    return report
