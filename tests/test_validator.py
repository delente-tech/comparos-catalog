"""Phase 6: validation rules + pipeline routing (clean / needs_review)."""
import copy

import httpx
import pytest

from core import db, pipeline
from core.fetcher import Fetcher
from core.validator import Validator


def S(value, unit=""):
    return {"value": value, "unit": unit}


GOOD = {
    "specs": {
        "keySpecs": {"processor": S("Dimensity 9600"), "ram": S("12", "GB"), "battery": S("7500", "mAh"),
                     "display": S("6.59", "inch"), "rearCamera": S("50", "MP"), "frontCamera": S("32", "MP")},
        "performance": {"chipset": S("Dimensity 9600")},
        "display": {"screenSize": S("6.59", "inch"), "screenResolution": S("1260x2750 px (FHD+)"),
                    "pixelDensity": S("459", "ppi"), "refreshRate": S("120", "Hz")},
        "battery": {"batteryCapacity": S("7500", "mAh")},
        "rearCamera": {"rearCameraResolution": S("50", "MP")},
        "frontCamera": {"frontCameraResolution": S("32", "MP")},
        "storage": {"internalMemory": S("256", "GB")},
        "design": {"height": S("163.9", "mm"), "width": S("76.5", "mm")},
    },
    "images": ["https://www.91-img.com/a.jpg", "https://www.91-img.com/b.jpg"],
    "launch_price": 59999,
}


def issues(v):
    return {(i.severity, i.code, i.field) for i in v.issues}


def test_good_product_passes():
    v = Validator("mobile").validate(copy.deepcopy(GOOD))
    assert v.ok and v.issues == []


def mutate(fn):
    d = copy.deepcopy(GOOD)
    fn(d)
    return d


@pytest.mark.parametrize("change,expected", [
    # types / units
    (lambda d: d["specs"]["battery"].update(batteryCapacity=S("lots", "mAh")), ("error", "type", "battery.batteryCapacity")),
    (lambda d: d["specs"]["battery"].update(batteryCapacity=S("7500", "Wh")), ("error", "type", "battery.batteryCapacity")),
    (lambda d: d["specs"].setdefault("madeUp", {}).update(x=S("1")), ("error", "type", "madeUp.x")),
    (lambda d: d["specs"]["keySpecs"].update(meta=S("x")), ("error", "type", "keySpecs.meta")),
    (lambda d: d["specs"]["performance"].update(graphicsGpu=S("N/A")), ("warning", "text", "performance.graphicsGpu")),
    # ranges
    (lambda d: d["specs"]["battery"].update(batteryCapacity=S("75000", "mAh")), ("error", "range", "battery.batteryCapacity")),
    (lambda d: d["specs"]["display"].update(screenSize=S("16.7", "inch")), ("error", "range", "display.screenSize")),
    (lambda d: d["specs"]["display"].update(screenToBodyRatioCalculated=S("103.47", "percent")),
     ("error", "range", "display.screenToBodyRatioCalculated")),
    (lambda d: d["specs"]["display"].update(brightness=S("20000", "nits")), ("warning", "range", "display.brightness")),
    # required
    # consistency
    (lambda d: d["specs"]["keySpecs"].update(battery=S("5000", "mAh")), ("error", "consistency", "keySpecs.battery")),
    (lambda d: d["specs"]["display"].update(pixelDensity=S("300", "ppi")), ("warning", "consistency", "display.pixelDensity")),
    (lambda d: d["specs"]["design"].update(height=S("70", "mm"), width=S("150", "mm")), ("warning", "consistency", "design.height")),
    # price / images
    (lambda d: d.update(launch_price=12), ("error", "price", "price")),
    (lambda d: d.update(images=[]), ("error", "images", "images")),
    (lambda d: d.update(images=["http://insecure/a.jpg", "javascript:alert(1)"]), ("error", "images", "images")),
])
def test_rules(change, expected):
    v = Validator("mobile").validate(mutate(change))
    assert expected in issues(v)
    assert v.ok == (expected[0] != "error")


def test_upcoming_is_lenient_on_missing_data():
    d = mutate(lambda d: (d["specs"]["performance"].pop("chipset"), d.update(images=[], launch_price=None)))
    v = Validator("mobile").validate(d, upcoming=True)
    assert v.ok
    assert ("warning", "images", "images") in issues(v) and not any(i.code == "required" for i in v.issues)
    assert not any(i.code == "price" for i in v.issues)     # no price expected before launch
    # ranges are still errors for upcoming phones
    d["specs"]["battery"]["batteryCapacity"] = S("75000", "mAh")
    assert not Validator("mobile").validate(d, upcoming=True).ok


def test_foldable_height_width_not_flagged():
    d = mutate(lambda d: d["specs"]["design"].update(height=S("117.8", "mm"), width=S("150", "mm")))
    assert not any(i.field == "design.height" for i in Validator("mobile").validate(d, name="Xiaomi 18 Fold").issues)


def test_image_reachability_with_fetcher():
    seen = []

    def handler(req):
        seen.append((req.method, req.url.path))
        if req.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")
        return httpx.Response(200 if req.url.path == "/a.jpg" else 404)

    f = Fetcher(transport=httpx.MockTransport(handler), sleep=lambda s: None, delay=0)
    rules = dict(Validator("mobile").rules, images={"min_count": 1, "check_reachable": 2, "allowed_schemes": ["https"]})
    v = Validator("mobile", rules=rules, check_url=f.check_url).validate(copy.deepcopy(GOOD))
    assert v.images_checked == 2 and ("HEAD", "/a.jpg") in seen
    assert [i.message for i in v.errors] == ["image not reachable (HTTP 404): https://www.91-img.com/b.jpg"]


# --- pipeline -------------------------------------------------------------------
@pytest.fixture
def eng(tmp_path):
    e = db.get_engine(f"sqlite:///{tmp_path / 'v.db'}")
    db.init_db(e)
    return e


def add(e, name, status, cd, launch="launched", err=None):
    rid, _ = db.upsert_discovered(category="mobile", source="t", brand="vivo", model_name=name,
                                  launch_status=launch, engine=e)
    db.set_status(rid, status, clean_data=cd, error_message=err, engine=e)
    return rid


def test_validate_stage_routes_and_revalidates(eng):
    good = add(eng, "vivo Good", db.CLEAN, copy.deepcopy(GOOD), err="ai: skipped (no key); 1 rows in extras")
    bad = add(eng, "vivo Bad", db.CLEAN, mutate(lambda d: d["specs"]["battery"].update(batteryCapacity=S("75000", "mAh"))))
    other = add(eng, "vivo Fuzzy", db.NEEDS_REVIEW, copy.deepcopy(GOOD), err="fuzzy match: vivo Fuzzy+")

    rep = pipeline.validate("mobile", engine=eng)
    assert rep.counts == {"clean": 1, "needs_review": 1}
    g, b, o = db.get(good, engine=eng), db.get(bad, engine=eng), db.get(other, engine=eng)
    assert g["status"] == "clean" and g["clean_data"]["validation"]["ok"]
    assert g["error_message"].startswith("ai: skipped")                      # AI note kept
    assert b["status"] == "needs_review" and b["error_message"].startswith("validation: battery.batteryCapacity")
    assert o["status"] == "needs_review" and o["error_message"] == "fuzzy match: vivo Fuzzy+"   # not touched

    # editor/rule fix -> re-validation sends it back to clean
    cd = b["clean_data"]
    cd["specs"]["battery"]["batteryCapacity"] = S("7500", "mAh")
    db.set_status(bad, db.NEEDS_REVIEW, clean_data=cd, error_message=b["error_message"], engine=eng)
    pipeline.validate("mobile", engine=eng)
    assert db.get(bad, engine=eng)["status"] == "clean"


def test_keypad_phone_passes_and_sizes_compare_in_gb():
    from core.validator import Validator
    spec = lambda v, u="": {"value": v, "unit": u}
    keypad = {"specs": {
        "keySpecs": {"battery": spec(800, "mAh"), "display": spec(1.8, "inch"), "ram": spec(4, "MB")},
        "display": {"screenSize": spec(1.8, "inch")},
        "battery": {"batteryCapacity": spec(800, "mAh")},
        "storage": {"internalMemory": spec(4, "MB")}},
        "images": ["https://i/1.jpg"], "launch_price": 899}
    v = Validator("mobile").validate(keypad)
    assert not [i for i in v.issues if i.severity == "error"], v.issues
    smart = {"specs": {**keypad["specs"], "display": {"screenSize": spec(6.7, "inch")},
                       "keySpecs": {**keypad["specs"]["keySpecs"], "display": spec(6.7, "inch")}},
             "images": ["https://i/1.jpg"], "launch_price": 9999}
    errs = {i.field for i in Validator("mobile").validate(smart).issues if i.code == "required"}
    assert not errs                                 # missing specs add no note (editors verify)
    big = {"specs": {"keySpecs": {"ram": spec(64, "TB")}}}
    assert any(i.field == "keySpecs.ram" and i.code == "range" for i in Validator("mobile").validate(big).issues)


def test_no_image_is_skipped_not_reviewed():
    from core import db
    from core.pipeline import RAW_PREFIX, _apply_validation
    from core.validator import Validator
    d = mutate(lambda d: d.update(images=[]))
    status, msg = _apply_validation(Validator("mobile"), {"launch_status": "launched", "model_name": "X"}, d)
    assert status == db.FAILED and msg.startswith(RAW_PREFIX)
