"""Access to the product_ingest table.

Works with PostgreSQL, MySQL or SQLite via SQLAlchemy Core; pick the backend
with DATABASE_URL. Raw DDL for Postgres/MySQL is also in migrations/.
"""
from __future__ import annotations

import re

from datetime import date, datetime, timezone
from typing import Any, Iterable, Optional

from sqlalchemy import (
    JSON, BigInteger, Column, Date, DateTime, Float, Index, Integer, MetaData, String,
    Table, Text, UniqueConstraint, create_engine, func, insert, select, update,
)
from sqlalchemy.engine import Engine, RowMapping
from sqlalchemy.exc import IntegrityError

from core.config import settings
from core.normalize import normalize_brand, normalize_model

# --- statuses --------------------------------------------------------------
DISCOVERED = "discovered"
EXISTS = "exists"
NEEDS_UPDATE = "needs_update"
NEW = "new"
RAW = "raw"
CLEAN = "clean"
PUBLISHED = "published"
FAILED = "failed"
NEEDS_REVIEW = "needs_review"

STATUSES = {
    DISCOVERED, EXISTS, NEEDS_UPDATE, NEW, RAW, CLEAN, PUBLISHED, FAILED, NEEDS_REVIEW,
}
# When a tracked product's launch status changes, where it goes next:
#   exists / new / published -> discovered : re-check against the CMS (it may need an update)
#   raw / clean / failed     -> new         : not in the CMS yet; refetch the now-official specs
# needs_review / needs_update stay with the editor.
LAUNCH_CHANGE_RESET = {
    "exists": "discovered", "new": "discovered", "published": "discovered",
    "raw": "new", "clean": "new", "failed": "new",
}
LAUNCH_STATUSES = {"upcoming", "launched", "rumored", "unknown"}

# --- schema ----------------------------------------------------------------
metadata = MetaData()

# BigInteger PK, but plain Integer on SQLite so autoincrement works.
_PK = BigInteger().with_variant(Integer(), "sqlite")

product_ingest = Table(
    "product_ingest",
    metadata,
    Column("id", _PK, primary_key=True, autoincrement=True),
    Column("category", String(50), nullable=False),
    Column("source", String(100), nullable=False),
    Column("brand", String(100), nullable=False),
    Column("model_name", String(255), nullable=False),
    Column("normalized_name", String(255), nullable=False),
    Column("status", String(30), nullable=False, default=DISCOVERED),
    Column("launch_status", String(30), nullable=True),
    Column("launch_date", Date, nullable=True),
    Column("source_url", Text, nullable=True),
    Column("raw_data", JSON, nullable=True),
    Column("clean_data", JSON, nullable=True),
    Column("cms_product_id", String(100), nullable=True),
    Column("ai_provider", String(100), nullable=True),
    Column("error_message", Text, nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    UniqueConstraint("category", "brand", "normalized_name", name="uq_ingest_cat_brand_name"),
    Index("ix_ingest_category_status", "category", "status"),
)

_engine: Optional[Engine] = None


def get_engine(url: Optional[str] = None) -> Engine:
    global _engine
    if url is not None:
        return create_engine(url, future=True)
    if _engine is None:
        _engine = create_engine(settings.database_url, future=True, pool_pre_ping=True)
    return _engine


def init_db(engine: Optional[Engine] = None) -> None:
    engine = engine or get_engine()
    metadata.create_all(engine)
    _add_missing_columns(engine)


def _add_missing_columns(engine: Engine) -> None:
    """create_all() doesn't alter existing tables: add columns introduced later."""
    from sqlalchemy import inspect
    insp = inspect(engine)
    for table in metadata.sorted_tables:
        if not insp.has_table(table.name):
            continue
        have = {c["name"] for c in insp.get_columns(table.name)}
        for col in table.columns:
            if col.name not in have:
                ddl = col.type.compile(dialect=engine.dialect)
                q = engine.dialect.identifier_preparer.quote      # `trigger` etc. on MySQL
                with engine.begin() as conn:
                    conn.exec_driver_sql(f"ALTER TABLE {q(table.name)} ADD COLUMN {q(col.name)} {ddl}")


def _now() -> datetime:
    return datetime.now(timezone.utc)


# --- writes ----------------------------------------------------------------
def _has_4g(norm: str) -> bool:
    return bool(re.search(r"\b4g\b", norm or ""))


def upsert_discovered(
    *,
    category: str,
    source: str,
    brand: str,
    model_name: str,
    launch_status: Optional[str] = None,
    launch_date: Optional[date] = None,
    source_url: Optional[str] = None,
    engine: Optional[Engine] = None,
) -> tuple[int, bool]:
    """Insert a discovered product, or refresh launch info if it is already there.

    Returns (id, created). A row with the same source_url, or else the same
    brand + normalized name, is the same product. Existing rows keep their pipeline
    status; only launch_status / launch_date / source_url are refreshed.
    """
    if launch_status is not None and launch_status not in LAUNCH_STATUSES:
        raise ValueError(f"unknown launch_status {launch_status!r}")
    eng = engine or get_engine()
    b = normalize_brand(brand)
    norm = normalize_model(model_name, brand)
    if not norm:
        raise ValueError(f"model name normalizes to empty: {model_name!r}")

    key = (
        (product_ingest.c.category == category)
        & (product_ingest.c.brand == b)
        & (product_ingest.c.normalized_name == norm)
    )
    refresh = {k: v for k, v in {
        "launch_status": launch_status,
        "launch_date": launch_date,
        "source_url": source_url,
    }.items() if v is not None}

    with eng.begin() as conn:
        existing = None
        if source_url:   # same product page = same product, whatever the name spelling...
            hit = conn.execute(select(product_ingest.c.id, product_ingest.c.normalized_name).where(
                (product_ingest.c.category == category) & (product_ingest.c.source_url == source_url)
            ).limit(1)).first()
            # ...unless one is the 4G version and the other not (a page can be re-labelled
            # 4G when its 5G sibling appears): those are different phones
            if hit is not None and _has_4g(hit.normalized_name) == _has_4g(norm):
                existing = hit.id
        if existing is None:
            existing = conn.execute(select(product_ingest.c.id).where(key)).scalar_one_or_none()
        if existing is not None:
            cur = conn.execute(select(product_ingest).where(product_ingest.c.id == existing)).mappings().one()
            changes = {k: v for k, v in refresh.items() if cur[k] != v}
            if "launch_status" in changes and cur["launch_status"]:
                # e.g. upcoming -> launched: send the product back through the right stage
                back = LAUNCH_CHANGE_RESET.get(cur["status"])
                if back:
                    changes["status"] = back
                    changes["error_message"] = f"launch status changed: {cur['launch_status']} -> {launch_status}"
            if changes:      # only touch updated_at on a real change
                conn.execute(update(product_ingest).where(product_ingest.c.id == existing)
                             .values(**changes, updated_at=_now()))
            return int(existing), False
        try:
            res = conn.execute(insert(product_ingest).values(
                category=category, source=source, brand=b, model_name=model_name.strip(),
                normalized_name=norm, status=DISCOVERED, created_at=_now(),
                updated_at=_now(), **refresh,
            ))
            return int(res.inserted_primary_key[0]), True
        except IntegrityError:
            # Lost a race with a concurrent run; fall through to the existing row.
            pass
    with eng.begin() as conn:
        return int(conn.execute(select(product_ingest.c.id).where(key)).scalar_one()), False


def set_status(
    row_id: int,
    status: str,
    *,
    engine: Optional[Engine] = None,
    **fields: Any,
) -> None:
    """Move a row to `status`, optionally setting other columns (raw_data, clean_data,
    cms_product_id, ai_provider, error_message, ...). error_message is cleared unless given."""
    if status not in STATUSES:
        raise ValueError(f"unknown status {status!r}")
    allowed = set(product_ingest.c.keys()) - {"id", "created_at", "updated_at", "status"}
    bad = set(fields) - allowed
    if bad:
        raise ValueError(f"unknown columns: {sorted(bad)}")
    fields.setdefault("error_message", None)
    with (engine or get_engine()).begin() as conn:
        n = conn.execute(update(product_ingest).where(product_ingest.c.id == row_id)
                         .values(status=status, updated_at=_now(), **fields)).rowcount
    if n == 0:
        raise KeyError(f"product_ingest row {row_id} not found")


def mark_failed(row_id: int, reason: str, *, engine: Optional[Engine] = None) -> None:
    set_status(row_id, FAILED, error_message=reason[:4000], engine=engine)


# --- reads -----------------------------------------------------------------
def get(row_id: int, *, engine: Optional[Engine] = None) -> Optional[RowMapping]:
    with (engine or get_engine()).connect() as conn:
        return conn.execute(select(product_ingest).where(product_ingest.c.id == row_id)
                            ).mappings().one_or_none()


def list_by_status(
    category: str,
    statuses: Iterable[str],
    *,
    limit: Optional[int] = None,
    engine: Optional[Engine] = None,
) -> list[RowMapping]:
    q = (select(product_ingest)
         .where(product_ingest.c.category == category,
                product_ingest.c.status.in_(list(statuses)))
         .order_by(product_ingest.c.id))
    if limit:
        q = q.limit(limit)
    with (engine or get_engine()).connect() as conn:
        return list(conn.execute(q).mappings())


def status_counts(category: str, *, engine: Optional[Engine] = None) -> dict[str, int]:
    q = (select(product_ingest.c.status, func.count())
         .where(product_ingest.c.category == category)
         .group_by(product_ingest.c.status))
    with (engine or get_engine()).connect() as conn:
        return {s: int(n) for s, n in conn.execute(q)}


# --- run history (dashboard) -------------------------------------------------
RUN_RUNNING, RUN_OK, RUN_ALERTS, RUN_FAILED = "running", "ok", "alerts", "failed"

ingest_runs = Table(
    "ingest_runs",
    metadata,
    Column("id", _PK, primary_key=True, autoincrement=True),
    Column("category", String(50), nullable=False),
    Column("kind", String(30), nullable=False),          # run | raw | clean
    Column("trigger", String(30), nullable=False),       # cron | manual
    Column("status", String(20), nullable=False, default=RUN_RUNNING),
    Column("started_at", DateTime(timezone=True), nullable=False),
    Column("finished_at", DateTime(timezone=True), nullable=True),
    Column("summary", JSON, nullable=True),              # {stage: {...counts}}
    Column("alerts", JSON, nullable=True),               # [str]
    Column("error", Text, nullable=True),
    Column("progress", JSON, nullable=True),             # live stage / done / total / ETA
    Index("ix_runs_category_started", "category", "started_at"),
)


def start_run(category: str, kind: str, trigger: str = "manual", *,
              engine: Optional[Engine] = None) -> int:
    with (engine or get_engine()).begin() as conn:
        res = conn.execute(insert(ingest_runs).values(
            category=category, kind=kind, trigger=trigger, status=RUN_RUNNING,
            started_at=_now(), summary={}, alerts=[]))
        return int(res.inserted_primary_key[0])


def finish_run(run_id: int, status: str, *, summary: Optional[dict] = None,
               alerts: Optional[list] = None, error: Optional[str] = None,
               engine: Optional[Engine] = None) -> None:
    with (engine or get_engine()).begin() as conn:
        conn.execute(update(ingest_runs).where(ingest_runs.c.id == run_id).values(
            status=status, finished_at=_now(), summary=summary or {}, alerts=alerts or [],
            error=(error or None) and error[:4000]))


def update_run_progress(run_id: int, progress: dict, *, engine: Optional[Engine] = None) -> None:
    with (engine or get_engine()).begin() as conn:
        conn.execute(update(ingest_runs).where(ingest_runs.c.id == run_id).values(progress=progress))


def list_runs(category: Optional[str] = None, *, limit: int = 20,
              engine: Optional[Engine] = None) -> list:
    q = select(ingest_runs).order_by(ingest_runs.c.started_at.desc(), ingest_runs.c.id.desc()).limit(limit)
    if category:
        q = q.where(ingest_runs.c.category == category)
    with (engine or get_engine()).connect() as conn:
        return list(conn.execute(q).mappings())


def renormalize(category: str, *, engine: Optional[Engine] = None, dry_run: bool = False) -> dict:
    """Recompute normalized_name for every row after the name rules change.
    A row whose new name would collide with another row is left as it is and reported."""
    eng = engine or get_engine()
    t = product_ingest
    out = {"changed": [], "collisions": []}
    with eng.begin() as conn:
        rows = conn.execute(select(t.c.id, t.c.brand, t.c.model_name, t.c.normalized_name)
                            .where(t.c.category == category)).mappings().all()
        taken = {(r["brand"], r["normalized_name"]): r["id"] for r in rows}
        for r in rows:
            new = normalize_model(r["model_name"], r["brand"])
            if not new or new == r["normalized_name"]:
                continue
            other = taken.get((r["brand"], new))
            if other is not None and other != r["id"]:
                out["collisions"].append((r["model_name"], new, other))
                continue
            out["changed"].append((r["model_name"], r["normalized_name"], new))
            del taken[(r["brand"], r["normalized_name"])]
            taken[(r["brand"], new)] = r["id"]
            if not dry_run:
                conn.execute(update(t).where(t.c.id == r["id"]).values(normalized_name=new))
    return out


# --- product images (Phase 7) -------------------------------------------------
# One row per image of a product. Tracks the image from its source URL through download,
# imagecheck (ok / rejected), imagekit identification (colour, view, hex) and gallery upload.
IMG_PENDING, IMG_OK, IMG_REJECTED = "pending", "ok", "rejected"            # check_status
UP_PENDING, UP_UPLOADED, UP_FAILED = "pending", "uploaded", "failed"       # upload_status

product_images = Table(
    "product_images",
    metadata,
    Column("id", _PK, primary_key=True, autoincrement=True),
    Column("product_id", BigInteger().with_variant(Integer(), "sqlite"), nullable=False),
    Column("position", Integer, nullable=False),          # order on the source page (1 = first)
    # VARCHAR on MySQL: it can't put a TEXT column in the unique key below
    Column("source_url", Text().with_variant(String(700), "mysql"), nullable=False),
    Column("local_path", Text, nullable=True),             # temp file until uploaded
    Column("sha256", String(64), nullable=True),
    Column("width", Integer, nullable=True),
    Column("height", Integer, nullable=True),
    Column("check_status", String(20), nullable=False, default=IMG_PENDING),
    Column("check_reason", Text, nullable=True),
    Column("kind", String(20), nullable=True),             # render | photo
    Column("colour", String(100), nullable=True),
    Column("colour_suggested", Integer, nullable=True),    # 1 = AI-proposed name
    Column("view", String(20), nullable=True),
    Column("hexacode", String(7), nullable=True),
    Column("filename", String(255), nullable=True),
    Column("alt", String(255), nullable=True),
    Column("role", String(20), nullable=True),             # main | colour | other
    Column("gallery_id", String(100), nullable=True),
    Column("gallery_url", Text, nullable=True),
    Column("upload_status", String(20), nullable=False, default=UP_PENDING),
    Column("error", Text, nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    UniqueConstraint("product_id", "source_url", name="uq_images_product_url"),
    Index("ix_images_product", "product_id"),
)

_IMAGE_FIELDS = set(product_images.c.keys()) - {"id", "product_id", "created_at", "updated_at"}


def sync_images(product_id: int, urls: Iterable[str], *,
                engine: Optional[Engine] = None) -> int:
    """Add rows for image URLs not tracked yet (keeps existing rows). Returns rows added."""
    added = 0
    with (engine or get_engine()).begin() as conn:
        have = {r[0] for r in conn.execute(select(product_images.c.source_url)
                                           .where(product_images.c.product_id == product_id))}
        pos = len(have)
        for url in urls:
            if not url or url in have:
                continue
            pos += 1
            conn.execute(insert(product_images).values(
                product_id=product_id, position=pos, source_url=url,
                check_status=IMG_PENDING, upload_status=UP_PENDING))
            have.add(url)
            added += 1
    return added


def list_images(product_id: int, *, engine: Optional[Engine] = None) -> list[RowMapping]:
    with (engine or get_engine()).connect() as conn:
        return list(conn.execute(select(product_images)
                                 .where(product_images.c.product_id == product_id)
                                 .order_by(product_images.c.position)).mappings())


def update_image(image_id: int, *, engine: Optional[Engine] = None, **fields: Any) -> None:
    bad = set(fields) - _IMAGE_FIELDS
    if bad:
        raise ValueError(f"unknown image columns: {sorted(bad)}")
    with (engine or get_engine()).begin() as conn:
        conn.execute(update(product_images).where(product_images.c.id == image_id)
                     .values(updated_at=_now(), **fields))


def image_summary(product_ids: Optional[Iterable[int]] = None, *,
                  engine: Optional[Engine] = None) -> dict[int, dict]:
    """Per product: total, ok, rejected, uploaded, main_uploaded."""
    q = select(product_images.c.product_id, product_images.c.check_status,
               product_images.c.upload_status, product_images.c.role)
    if product_ids is not None:
        q = q.where(product_images.c.product_id.in_(list(product_ids)))
    out: dict[int, dict] = {}
    with (engine or get_engine()).connect() as conn:
        for pid, chk, up, role in conn.execute(q):
            s = out.setdefault(pid, {"total": 0, "ok": 0, "rejected": 0, "uploaded": 0,
                                     "main_uploaded": False})
            s["total"] += 1
            s["ok"] += chk == IMG_OK
            s["rejected"] += chk == IMG_REJECTED
            s["uploaded"] += up == UP_UPLOADED
            s["main_uploaded"] |= (role == "main" and up == UP_UPLOADED)
    return out


# --- AI use (dashboard) --------------------------------------------------------------
# One row per AI request (successes AND failures such as a daily-limit 429), linked to the run.
ai_calls = Table(
    "ai_calls",
    metadata,
    Column("id", _PK, primary_key=True, autoincrement=True),
    Column("run_id", BigInteger().with_variant(Integer(), "sqlite"), nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("purpose", String(40), nullable=True),     # spec cleaning | image check | colour matching
    Column("kind", String(10), nullable=True),        # text | vision
    Column("provider", String(200), nullable=True),
    Column("model", String(100), nullable=True),
    Column("ok", Integer, nullable=False, default=1),
    Column("status", Integer, nullable=True),         # HTTP status on failure (429 = limit)
    Column("error", Text, nullable=True),
    Column("input_tokens", Integer, nullable=True),
    Column("output_tokens", Integer, nullable=True),
    Column("images", Integer, nullable=True),
    Column("seconds", Float, nullable=True),
)


def record_ai_call(event: dict, *, run_id: Optional[int] = None,
                   engine: Optional[Engine] = None) -> None:
    with (engine or get_engine()).begin() as conn:
        conn.execute(insert(ai_calls).values(
            run_id=run_id, created_at=datetime.now(timezone.utc),
            purpose=event.get("purpose") or None, kind=event.get("kind"),
            provider=event.get("provider"), model=event.get("model"),
            ok=1 if event.get("ok") else 0, status=event.get("status"),
            error=(event.get("error") or None), input_tokens=event.get("input_tokens"),
            output_tokens=event.get("output_tokens"), images=event.get("images"),
            seconds=event.get("seconds")))


def list_ai_calls(since: datetime, *, engine: Optional[Engine] = None) -> list:
    with (engine or get_engine()).connect() as conn:
        rows = conn.execute(select(ai_calls).where(ai_calls.c.created_at >= since)
                            .order_by(ai_calls.c.id)).mappings().all()
    return [dict(r) for r in rows]


def ai_calls_by_run(run_ids, *, engine: Optional[Engine] = None) -> dict:
    """{run_id: number of AI requests} for these runs."""
    ids = [i for i in run_ids if i is not None]
    if not ids:
        return {}
    with (engine or get_engine()).connect() as conn:
        rows = conn.execute(select(ai_calls.c.run_id, func.count()).where(ai_calls.c.run_id.in_(ids))
                            .group_by(ai_calls.c.run_id)).all()
    return {r[0]: r[1] for r in rows}
