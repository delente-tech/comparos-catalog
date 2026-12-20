"""Phase 3 'done when': 20 known phones, ones the CMS has and ones it doesn't.

The CMS is faked with httpx.MockTransport, reproducing the backend's search rule
(admin-service model-list-query.util.ts): every word must appear in the model name,
slug, or brand name/slug, case-insensitive, words split on space/dash/underscore.
"""
import re

import httpx
import pytest

from core import db, pipeline
from core.cms import CmsClient, CmsModel
from core.matcher import Matcher
from sources.listing_page import BrandResolver

B = {  # brand docs
    "samsung": ("Samsung", "samsung"), "apple": ("Apple", "apple"), "redmi": ("Redmi", "redmi"),
    "oppo": ("OPPO", "oppo"), "oneplus": ("OnePlus", "oneplus"), "iqoo": ("iQOO", "iqoo"),
    "vivo": ("vivo", "vivo"), "tecno": ("Tecno", "tecno"), "lava": ("Lava", "lava"),
    "honor": ("Honor", "honor"), "nothing": ("Nothing", "nothing"), "poco": ("Poco", "poco"),
    "motorola": ("Motorola", "motorola"),
}


def m(i, brand, name, slug, upcoming=False, old=(), aka=""):
    bn, bs = B[brand]
    return {"_id": f"id{i}", "name": name, "slug": slug, "oldSlug": list(old),
            "brand": {"_id": f"b-{bs}", "name": bn, "slug": bs}, "isUpcomming": upcoming,
            "status": "upcoming" if upcoming else "active",
            "specs": {"general": {"alsoKnownAs": {"value": aka, "unit": ""}}}}


CMS = [
    m(1, "samsung", "Samsung Galaxy S25 Ultra", "samsung-galaxy-s25-ultra"),
    m(2, "apple", "Apple iPhone 18 Pro", "apple-iphone-18-pro", upcoming=True),
    m(3, "apple", "Apple iPhone 18 Pro Max", "apple-iphone-18-pro-max"),
    m(4, "redmi", "Redmi Note 17 Pro 5G", "redmi-note-17-pro-5g"),
    m(5, "oppo", "OPPO Reno 17", "oppo-reno-17"),
    m(6, "oneplus", "OnePlus 15", "oneplus-15"),
    m(7, "iqoo", "iQOO Neo 11", "iqoo-neo-11"),
    m(8, "vivo", "vivo X500 Pro", "vivo-x500-pro"),
    m(9, "samsung", "Samsung Galaxy A18 5G", "samsung-galaxy-a18-5g"),
    m(10, "vivo", "vivo T5 Ultra", "vivo-t5-ultra", aka="vivo S60t, vivo S60t 5G (China)"),
    m(11, "tecno", "Tecno Spark 50", "tecno-spark-50"),
    m(12, "lava", "Lava Virat Curve", "lava-virat-curve"),
    m(13, "honor", "Honor 600", "honor-600"),
    m(14, "oppo", "OPPO F35", "oppo-f35"),
    m(15, "oppo", "Oppo F35", "oppo-f35-2"),
    m(16, "samsung", "Samsung Galaxy F70 (2026)", "samsung-galaxy-f70-2026",
      old=["samsung-galaxy-f70-5g-price-in-india"]),
    m(17, "iqoo", "iQOO 16", "iqoo-16"),
    m(18, "nothing", "Nothing Phone (3)", "nothing-phone-3"),
    m(19, "poco", "Poco F9 Pro", "poco-f9-pro"),
    m(20, "motorola", "Motorola Signature 27", "motorola-signature-27", upcoming=True),
    m(21, "samsung", "Samsung Galaxy M40", "samsung-galaxy-m40"),
    m(22, "redmi", "Redmi Note 16 4G", "redmi-note-16-4g"),
]

# (brand as discovery stores it, 91mobiles name, launch_status) -> expected outcome
CASES = [
    ("samsung", "Samsung Galaxy S25 Ultra 5G", "launched", db.EXISTS, "id1"),
    ("apple", "Apple iPhone 18 Pro", "launched", db.NEEDS_UPDATE, "id2"),    # CMS still upcoming
    ("apple", "Apple iPhone 18 Pro Max", "launched", db.EXISTS, "id3"),
    ("xiaomi", "Xiaomi Redmi Note 17 Pro 5G", "launched", db.EXISTS, "id4"),  # CMS brand Redmi
    ("oppo", "OPPO Reno17 5G", "upcoming", db.EXISTS, "id5"),                # "Reno17" == "Reno 17"
    ("oneplus", "OnePlus 16", "upcoming", db.NEW, None),
    ("iqoo", "iQOO Neo 11 Ultra 5G", "upcoming", db.NEW, None),               # Ultra = other phone
    ("vivo", "vivo X500 Pro Max", "launched", db.NEW, None),                  # Max = other phone
    ("samsung", "Samsung Galaxy A18 4G", "upcoming", db.NEW, None),           # CMS has the 5G = other phone
    ("vivo", "vivo S60t 5G", "upcoming", db.EXISTS, "id10"),                  # alsoKnownAs
    ("tecno", "Tecno Spark 50s 5G", "launched", db.NEW, None),                # 50s vs CMS 50: different model number
    ("lava", "Lava Virat Curve 5G", "launched", db.EXISTS, "id12"),
    ("honor", "Honor 700", "upcoming", db.NEW, None),
    ("oppo", "OPPO F35", "launched", db.EXISTS, None),                        # two CMS entries: on the site
    ("samsung", "Samsung Galaxy F70 5G", "launched", db.EXISTS, "id16"),      # old slug
    ("iqoo", "iQOO 16", "upcoming", db.EXISTS, "id17"),
    ("google", "Google Pixel 10a", "launched", db.NEW, None),
    ("nothing", "Nothing Phone (3)", "launched", db.EXISTS, "id18"),
    ("poco", "POCO F9 Pro 5G", "upcoming", db.EXISTS, "id19"),
    ("motorola", "Motorola Signature 27", "upcoming", db.EXISTS, "id20"),     # both upcoming
    ("samsung", "Samsung Galaxy M40 4G", "launched", db.EXISTS, "id21"),        # CMS name has no 4G: same phone
    ("xiaomi", "Xiaomi Redmi Note 16 4G", "launched", db.EXISTS, "id22"),      # 4G = 4G
    ("xiaomi", "Xiaomi Redmi Note 16 5G", "launched", db.NEW, None),           # 5G != CMS 4G
]

RESOLVER = BrandResolver({"Xiaomi": ["mi", "redmi"], "Samsung": ["galaxy"], "Apple": ["iphone"],
                          "OnePlus": ["one plus"], "Google": ["pixel"], "Motorola": ["moto"],
                          "POCO": [], "iQOO": [], "Vivo": [], "Oppo": [], "Tecno": [],
                          "Lava": [], "Honor": [], "Nothing": []})


def fake_cms(calls=None):
    def handler(req: httpx.Request):
        assert req.url.path == "/admin/mobiles/get-mobilemodels"
        q = req.url.params
        words = [w for w in re.split(r"[\s\-_]+", q["search"].lower()) if w]
        if calls is not None:
            calls.append(q["search"])
        hits = [d for d in CMS if all(
            w in d["name"].lower() or w in d["slug"] or w in d["brand"]["name"].lower()
            or w in d["brand"]["slug"] for w in words)]
        limit = int(q["limit"])
        return httpx.Response(200, json={"success": True, "message": "here is your mobile model",
                                         "data": {"page": 1, "limit": limit, "total": len(hits),
                                                  "hasNextPage": int(q["page"]) * limit < len(hits),
                                                  "data": hits[(int(q["page"]) - 1) * limit:int(q["page"]) * limit]}})
    return CmsClient({"search_models": "admin/mobiles/get-mobilemodels"},
                     base_url="https://cms.test", transport=httpx.MockTransport(handler),
                     sleep=lambda s: None)


@pytest.mark.parametrize("brand,name,launch,expected,cms_id", CASES, ids=[c[1] for c in CASES])
def test_twenty_known_phones(brand, name, launch, expected, cms_id):
    with fake_cms() as client:
        res = Matcher(client, RESOLVER).match(brand, name, launch)
    assert res.outcome == expected, res.reason
    if cms_id:
        assert res.cms.id == cms_id
    if expected == db.NEEDS_REVIEW:
        assert res.reason


def test_cms_model_parsing():
    c = CmsModel.from_api(CMS[9])
    assert (c.brand_name, c.also_known_as, c.upcoming) == ("vivo", "vivo S60t, vivo S60t 5G (China)", False)


def test_check_stage_updates_rows(tmp_path, monkeypatch):
    eng = db.get_engine(f"sqlite:///{tmp_path / 't.db'}")
    db.init_db(eng)
    for brand, name, launch, *_ in CASES:
        db.upsert_discovered(category="mobile", source="t", brand=brand, model_name=name,
                             launch_status=launch, engine=eng)
    monkeypatch.setattr(pipeline.listing_page, "BrandResolver", lambda brands: RESOLVER)
    calls = []
    with fake_cms(calls) as client:
        rep = pipeline.check("mobile", client=client, engine=eng)
    want = {}
    for *_, exp, _ in CASES:
        want[exp] = want.get(exp, 0) + 1
    assert rep.counts == want and rep.error is None
    assert len(rep.reviews) == want.get(db.NEEDS_REVIEW, 0)
    assert len(calls) <= 3 * len(CASES)
    row = next(r for r in db.list_by_status("mobile", [db.NEEDS_UPDATE], engine=eng))
    assert row["cms_product_id"] == "id2" and "upcoming" in row["error_message"]

    # second run: only `new` rows are re-checked (an editor may have added them by hand);
    # exists / needs_review / needs_update rows are not looked up again
    with fake_cms() as client:
        rep2 = pipeline.check("mobile", client=client, engine=eng)
    assert rep2.counts == {db.NEW: want[db.NEW]}
    assert db.status_counts("mobile", engine=eng) == want

    # rediscovery with the same launch status changes nothing (no updated_at churn)
    moto = next(r for r in db.list_by_status("mobile", [db.EXISTS], engine=eng)
                if r["model_name"] == "Motorola Signature 27")
    db.upsert_discovered(category="mobile", source="t", brand="motorola", model_name="Motorola Signature 27",
                         launch_status="upcoming", engine=eng)
    assert db.get(moto["id"], engine=eng)["updated_at"] == moto["updated_at"]

    # it launches (sitemap/listing now says launched) -> back to discovered -> CMS still
    # says upcoming -> needs_update
    db.upsert_discovered(category="mobile", source="t", brand="motorola", model_name="Motorola Signature 27",
                         launch_status="launched", engine=eng)
    assert db.get(moto["id"], engine=eng)["status"] == db.DISCOVERED
    with fake_cms() as client:
        pipeline.check("mobile", client=client, engine=eng)
    assert db.get(moto["id"], engine=eng)["status"] == db.NEEDS_UPDATE


def test_check_skips_without_base_url(monkeypatch):
    monkeypatch.setattr("core.cms.settings", type("S", (), {"api_base_url": "",
                        "http_timeout_seconds": 5, "http_user_agent": "x"})())
    import core.cms as cms
    with pytest.raises(cms.CmsNotConfigured):
        cms.CmsClient({}, base_url="")
    rep = pipeline.check("mobile")
    assert rep.error.startswith("skipped")


def test_cms_upcoming_flag_either_spelling():
    base = dict(CMS[0])
    for flag in ("isUpcoming", "isUpcomming"):
        d = {k: v for k, v in base.items() if k != "isUpcomming"}
        d[flag] = True
        assert CmsModel.from_api(d).upcoming


def test_also_known_as_any_shape():
    from core.cms import CmsModel
    aka = lambda v: CmsModel.from_api({"specs": {"general": {"alsoKnownAs": v}}}).also_known_as
    assert aka({"value": ["Reno 11 Pro", "CPH2599"]}) == "Reno 11 Pro, CPH2599"
    assert aka({"value": None}) == "" and aka({"value": 123}) == "123" and aka(None) == ""


def test_different_model_number_is_a_different_phone():
    from core.matcher import _different_model
    from core.normalize import normalize_model as n
    for ours, brand, cms in [("OPPO Reno17 5G", "oppo", "Reno7 5G"), ("Samsung Galaxy A18 4G", "samsung", "Galaxy A08 4G"),
                             ("vivo X500 Pro", "vivo", "X50 Pro"), ("Tecno Spark 50s 5G", "tecno", "Spark 50 5G"),
                             ("Nothing Phone 4a", "nothing", "Phone 4b")]:
        assert _different_model(n(ours, brand), n(cms, brand)), (ours, cms)
    for ours, brand, cms in [("vivo Y05", "vivo", "Y05 4G"), ("OPPO Reno 17", "oppo", "Reno17 5G")]:
        assert not _different_model(n(ours, brand), n(cms, brand)), (ours, cms)


def test_plain_name_matches_cms_5g_and_numbers_still_differ():
    """Owner rule (2026-12-15): CMS 'Y21 5G' + 91mobiles 'Y21' = same phone; Y21 5G vs Y11 5G differ."""
    from contextlib import contextmanager
    cms = [m(91, "vivo", "Y21 5G", "y21-5g"), m(92, "vivo", "Y11 5G", "y11-5g")]

    class C:
        def search_models(self, q, limit=50):
            words = q.lower().split()
            return [CmsModel.from_api(d) for d in cms
                    if all(w in (d["name"] + " " + d["slug"]).lower().replace("-", " ") for w in words)]

        def search_all(self, q, max_pages=20):
            return [CmsModel.from_api(d) for d in cms]

    mt = Matcher(C(), RESOLVER)
    res = mt.match("vivo", "vivo Y21", "launched")
    assert res.outcome == db.EXISTS and res.cms.name == "Y21 5G"
    res = mt.match("vivo", "vivo Y31 5G", "launched")
    assert res.outcome == db.NEW            # Y31 vs Y21 / Y11: different model numbers


def test_series_letter_makes_a_different_phone():
    """Owner rule: X500 Pro vs Y500 Pro, Galaxy M08 vs F08 are different phones."""
    from core.matcher import _different_model as d
    assert d("x500 pro", "y500 pro") and d("galaxy m08", "galaxy f08") and d("galaxy f06", "galaxy a06")
    assert not d("y21", "y21 5g") and not d("galaxy s25", "s25") and not d("reno17", "reno 17")
