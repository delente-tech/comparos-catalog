"""Sitemap discovery: names from slugs, filters, de-duplication with listing pages,
launch detection (upcoming -> launched sitemap) and drop detection."""
import httpx
import pytest
import yaml

from core import db, pipeline
from core.fetcher import Fetcher
from sources import sitemap
from sources.listing_page import BrandResolver

R = BrandResolver(yaml.safe_load(open("categories/mobile/brands.yaml"))["brands"])
SRC = {
    "name": "sm", "type": "sitemap", "launch_status": "launched",
    "url_pattern": r"^https://www\.91mobiles\.com/(?P<slug>[^/?#]+)-price-in-india$",
    "exclude_slug": r"(^|-)(pad|ipad|matepad|tab|tablet|watch|band|buds|book|laptop)(-|$)",
    "slug_prefixes": {"ai-plus": "ai+"},
}
U = "https://www.91mobiles.com/{}-price-in-india"


def xml(*slugs, extra=""):
    body = "".join(f"<url><loc>{U.format(s)}</loc><lastmod>2026-12-14</lastmod></url>" for s in slugs)
    return ('<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
            f"<url><loc>https://www.91mobiles.com/</loc></url>{body}{extra}</urlset>")


@pytest.mark.parametrize("slug,name", [
    ("lava-bold-n4-pro-4g", "Lava Bold N4 Pro 4G"),
    ("samsung-galaxy-a18-4g", "Samsung Galaxy A18 4G"),
    ("iqoo-neo-11-ultra-5g", "iQOO Neo 11 Ultra 5G"),
    ("oneplus-15r", "OnePlus 15R"),
    ("apple-iphone-17-pro-max", "Apple iPhone 17 Pro Max"),
    ("samsung-galaxy-s25-fe", "Samsung Galaxy S25 FE"),
    ("vivo-x500", "vivo X500"),
])
def test_title_from_slug(slug, name):
    assert sitemap.title_from_slug(slug) == name


def test_parse_filters_and_brands():
    text = xml("vivo-x500", "oneplus-pad-go-2r", "samsung-galaxy-tab-s11", "ai-plus-nova-2-power-5g",
               "moto-g100", "xiaomi-redmi-note-15", "zzzphone-x1", "vivo-x500",
               extra="<url><loc>https://www.91mobiles.com/compare/a-vs-b</loc></url>")
    items, warnings = sitemap.parse(text, SRC, R)
    got = {(i.brand, i.model_name) for i in items}
    assert got == {("Vivo", "vivo X500"), ("AI+", "AI+ Nova 2 Power 5G"), ("Motorola", "Moto G100"),
                   ("Xiaomi", "Xiaomi Redmi Note 15")}
    assert all(i.launch_status == "launched" and i.source_url.endswith("-price-in-india") for i in items)
    assert any("unknown brand" in w and "zzzphone-x1" in w for w in warnings)
    assert any("2 excluded" in w for w in warnings)


def test_parse_bad_xml_falls_back():
    items, _ = sitemap.parse("<urlset><url><loc>" + U.format("vivo-x500") + "</loc></url>", SRC, R)
    assert [i.model_name for i in items] == ["vivo X500"]


# --- discovery stage --------------------------------------------------------------
@pytest.fixture
def env(tmp_path, monkeypatch):
    e = db.get_engine(f"sqlite:///{tmp_path / 's.db'}")
    db.init_db(e)
    pages = {}

    def handler(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")
        return httpx.Response(200, text=pages[str(req.url)])

    sources = [
        dict(SRC, name="91mobiles_sitemap_launched", url="https://www.91mobiles.com/sm-launched.xml", min_results=3),
        dict(SRC, name="91mobiles_sitemap_upcoming", url="https://www.91mobiles.com/sm-upcoming.xml",
             launch_status="upcoming"),
    ]
    real = pipeline.load_yaml
    monkeypatch.setattr(pipeline, "load_yaml",
                        lambda c, n: {"sources": sources} if n == "sources.yaml" else real(c, n))
    f = Fetcher(transport=httpx.MockTransport(handler), sleep=lambda s: None, delay=0)
    return e, pages, f


def run(env):
    e, _, f = env
    return pipeline.discover("mobile", fetcher=f, engine=e)


def test_no_duplicate_with_listing_rows_and_launch_detection(env):
    e, pages, _ = env
    # found earlier by the listing page, under its proper name; later checked: exists in CMS
    rid, _ = db.upsert_discovered(category="mobile", source="91mobiles_upcoming", brand="AI+",
                                  model_name="Ai+ Nova 2 Power 5G", launch_status="upcoming",
                                  source_url=U.format("ai-plus-nova-2-power-5g"), engine=e)
    db.set_status(rid, db.EXISTS, cms_product_id="c1", engine=e)
    pages["https://www.91mobiles.com/sm-launched.xml"] = xml("vivo-x500", "vivo-x500-pro", "oneplus-15r")
    pages["https://www.91mobiles.com/sm-upcoming.xml"] = xml("ai-plus-nova-2-power-5g")

    rep = run(env)
    assert [(s.found, s.new) for s in rep.sources] == [(3, 3), (1, 0)]     # AI+ matched by URL
    assert rep.alerts == [] and rep.gone == []
    assert db.get(rid, engine=e)["status"] == db.EXISTS                     # same launch status: untouched
    assert sum(db.status_counts("mobile", engine=e).values()) == 4

    # next run: it has moved to the launched sitemap -> launch detected -> re-check vs CMS
    pages["https://www.91mobiles.com/sm-launched.xml"] = xml("vivo-x500", "vivo-x500-pro", "oneplus-15r",
                                                             "ai-plus-nova-2-power-5g")
    pages["https://www.91mobiles.com/sm-upcoming.xml"] = xml("vivo-x600")
    run(env)
    row = db.get(rid, engine=e)
    assert row["status"] == db.DISCOVERED and row["launch_status"] == "launched"
    assert "upcoming -> launched" in row["error_message"]
    assert row["model_name"] == "Ai+ Nova 2 Power 5G"                       # listing name kept


def test_gone_and_min_results(env):
    e, pages, _ = env
    pages["https://www.91mobiles.com/sm-launched.xml"] = xml("vivo-x500", "vivo-x500-pro", "oneplus-15r")
    pages["https://www.91mobiles.com/sm-upcoming.xml"] = xml("vivo-x600")
    run(env)
    # vivo X500 Pro dropped from the launched sitemap
    pages["https://www.91mobiles.com/sm-launched.xml"] = xml("vivo-x500", "oneplus-15r", "oneplus-16")
    rep = run(env)
    assert rep.gone == ["vivo X500 Pro"]
    # nothing is changed for it, it is only reported
    assert {r["status"] for r in db.list_by_status("mobile", [db.DISCOVERED], engine=e)} == {db.DISCOVERED}

    # a sitemap that suddenly lists far fewer products -> alert, and no "gone" report
    pages["https://www.91mobiles.com/sm-launched.xml"] = xml("vivo-x500")
    rep = run(env)
    assert any("expected at least 3" in a for a in rep.alerts) and rep.gone == []


def test_raw_fetch_order_and_proper_name(tmp_path):
    e = db.get_engine(f"sqlite:///{tmp_path / 'o.db'}")
    db.init_db(e)
    a, _ = db.upsert_discovered(category="mobile", source="91mobiles_sitemap_launched", brand="vivo",
                                model_name="vivo X200", launch_status="launched", engine=e)
    b, _ = db.upsert_discovered(category="mobile", source="91mobiles_sitemap_upcoming", brand="vivo",
                                model_name="vivo X700", launch_status="upcoming", engine=e)
    c, _ = db.upsert_discovered(category="mobile", source="91mobiles_latest", brand="vivo",
                                model_name="vivo X500", launch_status="launched", engine=e)
    for i in (a, b, c):
        db.set_status(i, db.NEW, engine=e)
    order = []
    rep = pipeline.fetch_raw("mobile", engine=e, limit=2,
                             fetcher=type("F", (), {"get_text": lambda self, u: order.append(u) or "",
                                                    "close": lambda self: None})())
    # no URLs saved -> nothing fetched, but the cap picked listing find + launched first
    assert sum(rep.counts.values()) == 2
    picked = {r["model_name"] for r in db.list_by_status("mobile", [db.FAILED], engine=e)}
    assert picked == {"vivo X500", "vivo X200"}


def test_in_both_sitemaps_stays_launched(env):
    e, pages, _ = env
    pages["https://www.91mobiles.com/sm-launched.xml"] = xml("vivo-x500", "vivo-x500-pro", "oneplus-15r")
    pages["https://www.91mobiles.com/sm-upcoming.xml"] = xml("vivo-x500-pro", "vivo-x600")   # overlap
    run(env)
    rid = next(r["id"] for r in db.list_by_status("mobile", [db.DISCOVERED], engine=e)
               if r["model_name"] == "vivo X500 Pro")
    db.set_status(rid, db.EXISTS, engine=e)
    before = db.get(rid, engine=e)
    for _ in range(2):
        run(env)
    after = db.get(rid, engine=e)
    assert after["launch_status"] == "launched" and after["status"] == db.EXISTS
    assert after["updated_at"] == before["updated_at"]          # nothing flipped


def test_variant_pages_fold_into_one_product(env):
    e, pages, _ = env
    pages["https://www.91mobiles.com/sm-launched.xml"] = xml(
        "samsung-galaxy-s26-fe-256gb", "samsung-galaxy-s26-fe", "xiaomi-redmi-note-17-5g", "oneplus-15r")
    pages["https://www.91mobiles.com/sm-upcoming.xml"] = xml("xiaomi-redmi-note-17-4g")
    rep = run(env)
    rows = {r["model_name"]: r for r in db.list_by_status("mobile", [db.DISCOVERED], engine=e)}
    # storage variant folds in; the 4G version is its own phone (decided 2026-12-14)
    assert set(rows) == {"Samsung Galaxy S26 FE", "Xiaomi Redmi Note 17 5G", "Xiaomi Redmi Note 17 4G", "OnePlus 15R"}
    assert rows["Samsung Galaxy S26 FE"]["source_url"] == U.format("samsung-galaxy-s26-fe")   # shortest page
    assert rows["Xiaomi Redmi Note 17 5G"]["launch_status"] == "launched"
    assert rows["Xiaomi Redmi Note 17 4G"]["launch_status"] == "upcoming"
    assert rep.merged == 1 and rep.network_merged == 0
    before = {r["id"]: r["updated_at"] for r in rows.values()}
    run(env)
    after = {r["id"]: r["updated_at"] for r in db.list_by_status("mobile", [db.DISCOVERED], engine=e)}
    assert after == before                                  # stable: nothing flips between runs


def test_plain_page_with_5g_sibling_is_the_4g_phone(env):
    e, pages, _ = env
    # first seen alone: plain page only -> "Samsung Galaxy A07"
    pages["https://www.91mobiles.com/sm-launched.xml"] = xml("samsung-galaxy-a07", "oppo-f35-pro-5g", "vivo-x500")
    pages["https://www.91mobiles.com/sm-upcoming.xml"] = xml("vivo-x600")
    run(env)
    # later the 5G version appears -> two phones; the plain page becomes the 4G one
    pages["https://www.91mobiles.com/sm-launched.xml"] = xml("samsung-galaxy-a07", "samsung-galaxy-a07-5g",
                                                             "oppo-f35-pro-5g", "vivo-x500")
    rep = run(env)
    assert rep.network_split == 1
    rows = {r["model_name"]: r["source_url"] for r in db.list_by_status("mobile", [db.DISCOVERED], engine=e)}
    assert rows["Samsung Galaxy A07 4G"] == U.format("samsung-galaxy-a07")
    assert rows["Samsung Galaxy A07"] == U.format("samsung-galaxy-a07-5g")      # original row, now the 5G page
    assert "OPPO F35 Pro 5G" in rows                                            # lone -5g page: unchanged
    before = sum(db.status_counts("mobile", engine=e).values())
    run(env)
    assert sum(db.status_counts("mobile", engine=e).values()) == before        # stable
