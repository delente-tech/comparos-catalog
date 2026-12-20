"""Entry point.

    python -m jobs.run init-db
    python -m jobs.run status --category mobile
    python -m jobs.run run --category mobile [--source NAME] [--push-limit N]   # discover + DB check + raw fetch + clean
    python -m jobs.run raw --category mobile [--status new] [--limit N]   # raw fetch only
    python -m jobs.run clean --category mobile [--no-ai] [--limit N]       # raw -> clean (+ validation)
    python -m jobs.run validate --category mobile [--no-images]            # re-check cleaned products
    python -m jobs.run push --category mobile [--dry-run] [--limit N]      # clean -> CMS draft (main image)
    python -m jobs.run images --category mobile [--id 12,34] [--limit N]   # upload the rest + colours
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
import time
import traceback
from dataclasses import asdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import db, pipeline  # noqa: E402
from core import log as logsetup  # noqa: E402

log = logging.getLogger("jobs.run")

CATEGORIES_DIR = Path(__file__).resolve().parent.parent / "categories"


def main(argv=None) -> int:
    """`--dashboard` (any command): also start the dashboard, open it in the browser, run
    the job, then keep the dashboard open until Ctrl+C."""
    argv = list(sys.argv[1:] if argv is None else argv)
    logsetup.setup()
    from core.config import settings
    log.info("database %s | CMS %s", logsetup.safe_url(settings.database_url),
             settings.api_base_url or "not set")
    if "--dashboard" not in argv:
        return _main(argv)
    argv.remove("--dashboard")
    from jobs import dashboard
    url, started = dashboard.start_in_background()
    print(f"Dashboard: {url}" + ("" if started else "  (already running; using that one)"))
    if started:
        import webbrowser
        webbrowser.open(url)
    code = _main(argv)
    if started:
        print(f"\nJob finished. Dashboard still open at {url} - press Ctrl+C to close it.")
        try:
            while True:
                time.sleep(3600)
        except KeyboardInterrupt:
            pass
    return code


def _main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="compares-ingest")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init-db", help="create the product_ingest table if missing")
    rn = sub.add_parser("renormalize", help="recompute normalized names after the name rules change")
    rn.add_argument("--category", required=True)
    rn.add_argument("--dry-run", action="store_true")
    for name in ("status", "run", "raw", "clean", "validate", "push", "images"):
        sp = sub.add_parser(name)
        sp.add_argument("--category", required=True)
        if name != "status":
            sp.add_argument("--trigger", default=os.getenv("INGEST_TRIGGER", "manual"),
                            choices=["manual", "cron"], help="recorded in run history")
        if name == "run":
            sp.add_argument("--source", help="run only this source (by name)")
            sp.add_argument("--push-limit", type=int, metavar="N",
                            help="create at most N drafts this run (default: push_per_run in config.yaml)")
        if name in ("clean", "validate", "run"):
            sp.add_argument("--no-images", action="store_true", help="skip the image reachability check")
        if name in ("clean", "validate", "push", "images"):
            sp.add_argument("--limit", type=int)
        if name == "push":
            sp.add_argument("--dry-run", action="store_true",
                            help="build payloads and print them; nothing is sent or uploaded")
        if name == "images":
            sp.add_argument("--id", help="comma-separated product ids (default: all with images left)")
        if name == "clean":
            sp.add_argument("--no-ai", action="store_true", help="rules only")
            sp.add_argument("--redo", action="store_true",
                            help="also re-clean clean / validation-review products (after rule changes)")
        if name == "raw":
            sp.add_argument("--status", default="new",
                            help="comma-separated statuses to fetch (default: new)")
            sp.add_argument("--limit", type=int)
            sp.add_argument("--brand", help="comma-separated brands, e.g. oppo,vivo")
    args = p.parse_args(argv)

    if args.cmd == "init-db":
        db.init_db()
        print("product_ingest table ready")
        return 0

    if not (CATEGORIES_DIR / args.category).is_dir():
        p.error(f"unknown category {args.category!r}")

    if args.cmd == "renormalize":
        out = db.renormalize(args.category, dry_run=args.dry_run)
        for name, old, new in out["changed"]:
            print(f"  {name}: {old!r} -> {new!r}")
        for name, new, other in out["collisions"]:
            print(f"  COLLISION {name}: {new!r} already used by row {other}; left unchanged")
        print(f"{'would change' if args.dry_run else 'changed'} {len(out['changed'])}, "
              f"collisions {len(out['collisions'])}")
        return 1 if out["collisions"] else 0

    if args.cmd == "status":
        counts = db.status_counts(args.category)
        for s, n in sorted(counts.items()):
            print(f"{s:14} {n}")
        if not counts:
            print("(no rows)")
        return 0

    db.init_db()
    from core.lock import AlreadyRunning, CategoryLock
    lock = CategoryLock(args.category)
    try:
        lock.acquire()           # one run per category at a time (manual or automatic)
    except AlreadyRunning:
        print(f"{args.category}: another run is still in progress; not starting a second one")
        return 3
    try:
        return _run_locked(args)
    finally:
        lock.release()


def _run_locked(args) -> int:
    run_id = db.start_run(args.category, args.cmd, args.trigger)
    log.info("start: %s %s (run #%s, %s)", args.cmd, args.category, run_id, args.trigger)
    t0 = time.monotonic()
    from core import progress
    progress.set_run(run_id)
    from core import ai_usage
    ai_usage.start_recording(run_id)          # every AI call -> ai_calls (dashboard)
    summary, alerts = {}, []
    try:
        failed = _execute(args, summary, alerts)
    except Exception as e:  # recorded, then re-raised so cron mails/logs it
        log.exception("run #%s crashed after %.0fs", run_id, time.monotonic() - t0)
        db.finish_run(run_id, db.RUN_FAILED, summary=summary, alerts=alerts,
                      error="".join(traceback.format_exception_only(type(e), e)).strip())
        raise
    db.finish_run(run_id, db.RUN_ALERTS if (failed or alerts) else db.RUN_OK,
                  summary=summary, alerts=alerts)
    for a in alerts:
        log.warning("alert: %s", a)
    log.info("finished: run #%s in %.0fs (%s)", run_id, time.monotonic() - t0,
             "with problems" if (failed or alerts) else "ok")
    return 1 if failed else 0


def _execute(args, summary: dict, alerts: list) -> bool:
    """Runs the requested stages, filling `summary` / `alerts` for run history."""
    limits = pipeline.load_yaml(args.category, "config.yaml").get("limits") or {}
    if args.cmd == "push":
        return _push(args, summary, alerts, limit=args.limit or limits.get("push_per_run"),
                     dry_run=args.dry_run, required=True)
    if args.cmd == "images":
        from core.cms import CmsNotConfigured
        from imagekit import GalleryNotConfigured
        try:
            rep = pipeline.fill_images(
                args.category, limit=args.limit or limits.get("images_per_run"),
                ids=[int(x) for x in args.id.split(",")] if args.id else None)
        except (CmsNotConfigured, GalleryNotConfigured) as e:
            print(f"Images - {args.category}\n  not run: {e}", file=sys.stderr)
            alerts.append(f"images: {e}")
            return True
        summary["images"] = _stage(rep)
        print_images(rep)
        if rep.counts.get("waiting"):
            alerts.append("images: vision AI unavailable")
        return bool(rep.counts.get("failed"))
    if args.cmd == "validate":
        with _image_checker(args) as check:
            rep = pipeline.validate(args.category, limit=args.limit, check_url=check)
        summary["validate"] = _stage(rep)
        print_validate(rep)
        return False
    if args.cmd == "clean":
        with _image_checker(args) as check:
            rep = pipeline.clean(args.category, limit=args.limit, use_ai=not args.no_ai,
                                 check_url=check, redo=args.redo)
        summary["clean"] = _stage(rep)
        print_clean(rep)
        return False
    if args.cmd == "raw":
        rep = pipeline.fetch_raw(args.category, statuses=tuple(args.status.split(",")),
                                 limit=args.limit, brand=args.brand)
        summary["raw"] = _stage(rep)
        print_raw(rep)
        return False

    report = pipeline.discover(args.category, only=args.source)
    summary["discover"] = {"sources": [
        {"name": s.name, "found": s.found, "new": s.new, "blocked": s.blocked,
         "error": s.error, "warnings": s.warnings[:20]} for s in report.sources],
        "gone": report.gone[:200], "gone_count": len(report.gone),
        "merged": report.merged, "network_split": report.network_split}
    print(f"Discovery - {args.category}")
    if not report.sources:
        print("  no enabled sources in sources.yaml")
        alerts.append("discovery: no enabled sources")
    for s in report.sources:
        print(f"  {s.name:28} found={s.found:<4} new={s.new}")
        for w in s.warnings:
            print(f"    warn: {w}")
    if report.merged:
        print(f"  {report.merged} extra pages folded into products (storage variants / in several lists)")
    if report.network_split:
        print(f"  {report.network_split} plain pages with a '-5g' sibling kept as separate 4G phones")
    if report.gone:
        print(f"  no longer in the sitemaps (discontinued?): {len(report.gone)}: "
              + ", ".join(report.gone[:10]) + (" ..." if len(report.gone) > 10 else ""))
    for a in report.alerts:
        print(f"ALERT {a}", file=sys.stderr)
        alerts.append(f"discovery: {a}")
    failed = bool(report.alerts or not report.sources)

    chk = pipeline.check(args.category, limit=limits.get("check_per_run"))
    summary["check"] = {"counts": chk.counts, "error": chk.error, "api_calls": chk.api_calls,
                        "reviews": chk.reviews[:50]}
    print(f"DB check - {args.category}")
    if chk.error:
        print(f"  {chk.error}", file=sys.stderr if not chk.error.startswith("skipped") else sys.stdout)
        if not chk.error.startswith("skipped"):
            failed = True
            alerts.append(f"check: {chk.error}")
    for outcome, n in sorted(chk.counts.items()):
        print(f"  {outcome:14} {n}")
    for r in chk.reviews:
        print(f"    review: {r}")
    if chk.api_calls:
        print(f"  ({chk.api_calls} CMS API calls)")

    raw = pipeline.fetch_raw(args.category, limit=limits.get("raw_per_run"))
    summary["raw"] = _stage(raw)
    if raw.counts.get("blocked"):
        alerts.append(f"raw: {raw.counts['blocked']} products blocked by a spec source")
    print_raw(raw)

    with _image_checker(args) as check:
        cln = pipeline.clean(args.category, check_url=check)
    summary["clean"] = _stage(cln)
    if cln.counts.get("ai_failed"):
        alerts.append(f"clean: AI failed for {cln.counts['ai_failed']} products")
    print_clean(cln)

    failed = _push(args, summary, alerts, limit=args.push_limit or limits.get("push_per_run"), dry_run=False,
                   required=False) or failed
    return failed


def _push(args, summary, alerts, *, limit, dry_run, required) -> bool:
    """Stage 1 push. In `run` it is skipped quietly while the CMS isn't configured."""
    from core.cms import CmsNotConfigured
    from imagekit import GalleryNotConfigured
    print(f"Push to CMS - {args.category}" + (" (dry run: nothing sent)" if dry_run else ""))
    try:
        rep = pipeline.push(args.category, limit=limit, dry_run=dry_run)
    except (CmsNotConfigured, GalleryNotConfigured) as e:
        print(f"  skipped: {e}", file=sys.stderr if required else sys.stdout)
        summary["push"] = {"skipped": str(e)}
        if required:
            alerts.append(f"push: {e}")
        return required
    summary["push"] = _stage(rep)
    summary["push"]["previews"] = len(rep.previews)
    print_push(rep)
    if dry_run:
        import json
        from core.config import ROOT
        out = ROOT / "data" / "push-preview.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(rep.previews, indent=1, default=str))
        print(f"  payloads written to {out}")
    ai_notes = [d.split("image AI unavailable: ", 1)[1] for d in rep.details
                if "image AI unavailable: " in d]
    if rep.counts.get("waiting_images") and ai_notes:
        alerts.append(f"push: images not checked, so nothing was sent: {ai_notes[0]}")
    elif rep.counts.get("waiting_images") and any("AI" in d for d in rep.details):
        alerts.append("push: image check needs a vision AI (set AI_API_KEY in .env)")
    return bool(rep.counts.get("failed"))


class _image_checker:
    """Context manager yielding Fetcher.check_url, or None with --no-images."""
    def __init__(self, args):
        self.off = getattr(args, "no_images", False)
        self.f = None

    def __enter__(self):
        if self.off:
            return None
        from core.fetcher import Fetcher
        self.f = Fetcher()
        return self.f.check_url

    def __exit__(self, *exc):
        if self.f:
            self.f.close()


def print_validate(rep) -> None:
    print(f"Validate - {rep.category}")
    if not rep.counts:
        print("  nothing to validate")
    for k, n in sorted(rep.counts.items()):
        print(f"  {k:14} {n}")
    for d in rep.details:
        print(f"    {d}")
    if rep.images_checked:
        print(f"  ({rep.images_checked} images checked)")


def _stage(rep) -> dict:
    d = asdict(rep)
    d.pop("category", None)
    if "details" in d:
        d["details"] = d["details"][:100]
    return d


def print_clean(rep) -> None:
    print(f"Clean - {rep.category}")
    if not rep.counts:
        print("  nothing to clean")
    for k, n in sorted(rep.counts.items()):
        print(f"  {k:14} {n}")
    for d in rep.details:
        print(f"    {d}")
    if rep.ai_calls:
        print(f"  ({rep.ai_calls} AI calls)")


def print_push(rep) -> None:
    if not rep.counts:
        print("  nothing to push")
    for k, n in sorted(rep.counts.items()):
        print(f"  {k:14} {n}")
    if any(rep.images.values()):
        print("  images: " + ", ".join(f"{k} {v}" for k, v in rep.images.items() if v))
    for d in rep.details:
        print(f"    {d}")


def print_images(rep) -> None:
    print(f"Images - {rep.category}")
    if not rep.counts:
        print("  no pushed products with images left")
    for k, n in sorted(rep.counts.items()):
        print(f"  {k:14} {n}")
    if any(rep.images.values()):
        print("  images: " + ", ".join(f"{k} {v}" for k, v in rep.images.items() if v))
    for d in rep.details:
        print(f"    {d}")


def print_raw(rep) -> None:
    print(f"Raw spec fetch - {rep.category}")
    if not rep.counts:
        print("  nothing to fetch")
    for k, n in sorted(rep.counts.items()):
        print(f"  {k:14} {n}")
    for d in rep.details:
        print(f"    {d}")


if __name__ == "__main__":
    raise SystemExit(main())
