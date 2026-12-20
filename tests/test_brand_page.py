"""Phase 4: brand page finding + extraction, on small synthetic pages that copy the
structure of oppo.com/in and vivo.com/in spec pages (no network)."""
import httpx
import pytest

from core import db, pipeline
from core.fetcher import Fetcher
from sources.brand_page import BrandSite, NotFound, clean_text, name_key, parse_specs

OPPO_CFG = {
    "find": {"sitemap": "https://oppo.test/in/sitemap.xml",
             "url_pattern": r"^https://oppo\.test/in/smartphones/series-[^/]+/(?P<slug>[^/]+)/specs/$"},
    "spec": {"section": "div.param-detail-item", "section_title": ".item-left-heading",
             "row": "div.item-right-list", "label": "p.key", "value": "p.value"},
    "pages": {"overview": {"replace": ["/specs/", "/"]}},
    "images": [{"page": "overview", "meta": "og:image"}],
    "price": [{"page": "overview", "regex": r"₹\s?([\d,]{4,})"}],
}
VIVO_CFG = {
    "find": {"url_pattern": r"^https://vivo\.test/in/products/param/(?P<slug>[^/?#]+)$",
             "url_template": "https://vivo.test/in/products/param/{slug}"},
    "verify_name": {"selector": "div.product-nav-bar", "attr": "data-name"},
    "spec": {"section": "li.parameter-item", "section_title": "h2.parameter-title",
             "row": "li.attr-item", "label": "p.attr-item-name", "value": ".attr-item-text"},
    "pages": {"gallery": {"template": "https://vivo.test/in/products/picture/{slug}",
                          "verify_title": r"\s*gallery\s*$"}},
    "images": [{"page": "gallery", "regex": r"https://[^\"'\s]*/Picture_library/[^\"'\s]*\.jpg"}],
}


def oppo_specs(n_rows=24):
    rows = "".join(f'<div class="item-right-list"><p class="key"><span>Key {i}</span></p>'
                   f'<p class="value">Value {i}<br/>line 2</p></div>' for i in range(n_rows))
    return f"""<html><script>var x = "Battery 9999 mAh";</script>
    <div class="param-detail-item"><div class="item-left"><div class="item-left-heading"><span>Battery</span></div></div>
     <div class="item-right item-content">
      <div class="item-right-list"><p class="key"><span>Fast Charge</span></p>
       <p class="value">80 W SUPERVOOC<sub>TM</sub><br/>50 W AIRVOOC</p></div>
      <div class="item-right-list"><p class="key"><span>Battery</span></p><p class="value">* trademark note</p></div>
     </div></div>
    <div class="param-detail-item"><div class="item-left-heading">Other<sup>3</sup></div>{rows}</div></html>"""


SITEMAP = """<urlset>
<url><loc>https://oppo.test/in/smartphones/series-find-x/find-x10-pro-max/specs/</loc></url>
<url><loc>https://oppo.test/in/smartphones/series-find-x/find-x10/specs/</loc></url>
<url><loc>https://oppo.test/in/smartphones/series-f/f35-5g/specs/</loc></url>
<url><loc>https://oppo.test/in/smartphones/series-f/f35-5g/</loc></url></urlset>"""


def vivo_page(name, n_rows=24):
    rows = "".join(f'<li class="attr-item"><p class="attr-item-name">K{i}</p>'
                   f'<div class="attr-item-text"><p>V{i}</p></div></li>' for i in range(n_rows))
    return (f'<div class="product-nav-bar" data-name="{name}"></div><ul class="parameter-container">'
            f'<li class="parameter-item"><h2 class="parameter-title">Basic<sup>1</sup></h2>'
            f'<ul class="attr-list">{rows}</ul></li></ul>')


def handler(req: httpx.Request):
    u = str(req.url)
    if req.url.path == "/robots.txt":
        return httpx.Response(404)
    pages = {
        "https://oppo.test/in/sitemap.xml": SITEMAP,
        "https://oppo.test/in/smartphones/series-find-x/find-x10/specs/": oppo_specs(),
        "https://oppo.test/in/smartphones/series-find-x/find-x10/":
            '<meta property="og:image" content="/img/find-x10.png"><b>₹74,999</b>',
        "https://oppo.test/in/smartphones/series-f/f35-5g/specs/": oppo_specs(n_rows=3),
        "https://oppo.test/in/smartphones/series-f/f35-5g/": "<p>no image</p>",
        # vivo: x500 exists; "x500-pro-max" is a soft 404 showing another phone
        "https://vivo.test/in/products/param/x500": vivo_page("X500"),
        "https://vivo.test/in/products/param/x500-pro-max": vivo_page("X300"),
        "https://vivo.test/in/products/picture/x500":
            '<title>vivo X500 GALLERY</title><img src="" data-x="https://cdn.test/Picture_library/1/pc1.jpg">',
        # vivo bug: the V80 gallery URL shows the V80 Lite
        "https://vivo.test/in/products/param/v80": vivo_page("V80"),
        "https://vivo.test/in/products/picture/v80":
            '<title>vivo V80 Lite 5G GALLERY</title><img data-x="https://cdn.test/Picture_library/9/pc1.jpg">',
    }
    if u in pages:
        return httpx.Response(200, text=pages[u])
    return httpx.Response(404, text="not found")


@pytest.fixture
def fetcher():
    f = Fetcher(transport=httpx.MockTransport(handler), sleep=lambda s: None, delay=0, retries=0)
    yield f
    f.close()


def test_clean_text_and_keys():
    assert clean_text(__import__("bs4").BeautifulSoup("<p>a<br/>b <b>c</b></p><p>d</p>", "html.parser")) == "a\nb c\nd"
    assert name_key("find-x10-pro-max", "oppo") == name_key("OPPO Find X10 Pro Max", "oppo")
    assert name_key("f35-5g", "oppo") == name_key("OPPO F35", "oppo") == "f35"
    assert name_key("t1pro5g") == "t1pro"


def test_parse_specs_skips_scripts_disclaimers_and_footnotes():
    secs = parse_specs(oppo_specs(), OPPO_CFG["spec"])
    assert [s["title"] for s in secs] == ["Battery", "Other"]
    assert secs[0]["rows"] == [{"label": "Fast Charge", "value": "80 W SUPERVOOCTM\n50 W AIRVOOC"}]
    assert secs[0]["notes"] == ["* trademark note"]
    assert "9999" not in str(secs)


def test_oppo_sitemap_find_and_extract(fetcher):
    raw = BrandSite("oppo", OPPO_CFG, fetcher.get_text).fetch("OPPO Find X10")
    assert raw.spec_url.endswith("/find-x10/specs/")
    assert raw.row_count == 25 and raw.price == 74999
    assert raw.images == ["https://oppo.test/img/find-x10.png"] and raw.missing == []


def test_oppo_not_in_sitemap(fetcher):
    with pytest.raises(NotFound):
        BrandSite("oppo", OPPO_CFG, fetcher.get_text).find("OPPO K14 Plus 5G")


def test_vivo_template_fallback_verifies_name(fetcher):
    site = BrandSite("vivo", VIVO_CFG, fetcher.get_text)
    raw = site.fetch("vivo X500")
    assert raw.page_name == "X500" and raw.row_count == 24
    assert raw.images == ["https://cdn.test/Picture_library/1/pc1.jpg"]
    assert raw.missing == ["launch_price"]
    with pytest.raises(NotFound):          # the x500-pro-max URL shows "X300" -> rejected
        site.find("vivo X500 Pro Max")
    v80 = site.fetch("vivo V80 5G")        # gallery shows another phone -> no images, says why
    assert v80.images == [] and "gallery page shows 'vivo V80 Lite 5G'" in v80.missing


def test_fetch_raw_stage(tmp_path, monkeypatch, fetcher):
    eng = db.get_engine(f"sqlite:///{tmp_path / 't.db'}")
    db.init_db(eng)
    ids = {}
    for brand, name in [("oppo", "OPPO Find X10"), ("oppo", "OPPO F35"), ("vivo", "vivo X500"),
                        ("vivo", "vivo X500 Pro Max"), ("honor", "Honor 700")]:
        ids[name], _ = db.upsert_discovered(category="mobile", source="t", brand=brand,
                                            model_name=name, engine=eng)
        db.set_status(ids[name], db.NEW, engine=eng)
    monkeypatch.setattr(pipeline, "load_yaml", lambda c, n: {"oppo": OPPO_CFG, "vivo": VIVO_CFG})
    rep = pipeline.fetch_raw("mobile", fetcher=fetcher, engine=eng)
    assert rep.counts == {"raw": 2, "too_few_rows": 1, "not_found": 1, "no_source": 1}
    row = db.get(ids["OPPO Find X10"], engine=eng)
    assert row["status"] == db.RAW and row["raw_data"]["row_count"] == 25
    assert row["raw_data"]["sections"][0]["title"] == "Battery"
    failed = db.get(ids["vivo X500 Pro Max"], engine=eng)
    assert failed["status"] == db.FAILED and failed["error_message"].startswith("raw: ")

    # next run retries the stage's own failures (page may exist after launch); raw rows untouched
    rep2 = pipeline.fetch_raw("mobile", fetcher=fetcher, engine=eng)
    assert sum(rep2.counts.values()) == 3 and "raw" not in rep2.counts


# --- 91mobiles as first source, brand site as fallback ---------------------------
M91_CFG = {
    "find": {"url_pattern": r"^https://m91\.test/(?P<slug>[^/?#]+)-price-in-india$"},
    "spec": {"section": "#ProductPage-specs table.key-specs-info", "section_title": "h3.key-spec-ttl",
             "row": ":scope > tbody > tr", "label": "td.spl_heading", "value": "td.spl_text",
             "drop_lines": ["^Expand$", "^View Details?$"]},
    "images": [{"page": "spec", "ld_json": "image"}],
    "price": [{"page": "spec", "ld_json": "offers.lowPrice"}],
}


def m91_page(n_rows=22):
    rows = "".join(f'<tr><td class="spl_heading">K{i}</td><td class="spl_text">V{i}</td></tr>'
                   for i in range(n_rows))
    cam = ('<tr><td class="spl_heading">Resolution</td></tr>'
           '<tr><td class="spl_text"><table><tr><th>Camera</th><td>MP</td><td>Aperture</td></tr>'
           '<tr><th>Primary</th><td>50 MP</td><td>f/1.8</td></tr>'
           '<tr><th>Secondary</th><td>8 MP</td><td></td></tr></table></td></tr>'
           '<tr><td class="rear-camera-specs-td"><span>Rear Camera Samples</span></td></tr>'
           '<tr><td class="spl_heading">SIM 1</td><td class="spl_text"><span>5G bands, 4G bands</span>'
           '<div>Expand</div></td></tr>'
           '<tr><td class="spl_text"><table><tr><th>Bands</th><td>Features</td></tr>'
           '<tr><th>5G bands</th><td>FDD N1 / N3</td></tr><tr><th></th><td>TDD N78</td></tr></table></td></tr>')
    ld = ('<script type="application/ld+json">{"@context":"https://schema.org","@type":"Product",'
          '"name":"vivo X500","image":["https://img.test/x500-1.jpg","https://img.test/x500-2.jpg"],'
          '"offers":{"@type":"AggregateOffer","lowPrice":119999,"priceCurrency":"INR"}}</script>')
    return (f'{ld}<div id="ProductPage-specs"><section><table class="key-specs-info"><thead><tr><th>'
            f'<h3 class="key-spec-ttl">Rear Camera</h3></th></tr></thead><tbody>{cam}</tbody></table>'
            f'</section><section><table class="key-specs-info"><thead><tr><th><h3 class="key-spec-ttl">'
            f'General</h3></th></tr></thead><tbody>{rows}</tbody></table></section></div>')


def test_91mobiles_page_parsing():
    site = BrandSite("91mobiles", M91_CFG, lambda u: m91_page())
    raw = site.fetch("vivo X500", url="https://m91.test/vivo-x500-price-in-india")
    cam = raw.sections[0]
    assert cam["title"] == "Rear Camera" and len(cam["rows"]) == 2
    assert cam["rows"][1] == {"label": "SIM 1",
                              "value": "5G bands, 4G bands\n5G bands: FDD N1 / N3\n5G bands: TDD N78"}
    assert cam["rows"][0] == {"label": "Resolution",
                              "value": "Primary: MP: 50 MP; Aperture: f/1.8\nSecondary: MP: 8 MP"}
    assert raw.price == 119999 and raw.images == ["https://img.test/x500-1.jpg", "https://img.test/x500-2.jpg"]
    assert raw.row_count == 24 and raw.missing == []


def test_sources_in_order_with_fallback(tmp_path, monkeypatch):
    seen = []

    def h(req):
        u = str(req.url)
        seen.append(u)
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        if u == "https://m91.test/vivo-x500-price-in-india":
            return httpx.Response(200, text=m91_page())
        if u == "https://m91.test/oppo-find-x10-price-in-india":
            return httpx.Response(200, text=m91_page(n_rows=2))      # too thin -> fallback
        if u.startswith("https://m91.test/honor"):
            return httpx.Response(403, text="<title>Just a moment...</title>")
        return handler(req)

    eng = db.get_engine(f"sqlite:///{tmp_path / 't.db'}")
    db.init_db(eng)
    ids = {}
    for brand, name, link in [
            ("vivo", "vivo X500", "https://m91.test/vivo-x500-price-in-india"),
            ("oppo", "OPPO Find X10", "https://m91.test/oppo-find-x10-price-in-india"),
            ("honor", "Honor 700", "https://m91.test/honor-700-price-in-india"),
            ("honor", "Honor 600", "https://m91.test/honor-600-price-in-india")]:
        ids[name], _ = db.upsert_discovered(category="mobile", source="t", brand=brand,
                                            model_name=name, source_url=link, engine=eng)
        db.set_status(ids[name], db.NEW, engine=eng)
    cfgs = {"brand_sites.yaml": {"91mobiles": M91_CFG, "oppo": OPPO_CFG, "vivo": VIVO_CFG},
            "config.yaml": {"spec_sources": ["91mobiles", "brand_site"]}}
    monkeypatch.setattr(pipeline, "load_yaml", lambda c, n: cfgs[n])
    with Fetcher(transport=httpx.MockTransport(h), sleep=lambda s: None, delay=0, retries=0) as f:
        rep = pipeline.fetch_raw("mobile", fetcher=f, engine=eng)

    x500 = db.get(ids["vivo X500"], engine=eng)["raw_data"]
    assert x500["source"] == "91mobiles" and x500["launch_price"] == 119999
    fx10 = db.get(ids["OPPO Find X10"], engine=eng)["raw_data"]
    assert fx10["source"] == "brand_site:oppo" and fx10["row_count"] == 25          # fell back to brand site
    assert rep.counts == {"raw": 2, "blocked": 2}
    # after Honor 700 was blocked, 91mobiles was not asked about Honor 600
    assert not any("honor-600" in u for u in seen)
    assert "blocked earlier this run" in db.get(ids["Honor 600"], engine=eng)["error_message"]
