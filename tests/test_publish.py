"""Phase 7: images + CMS push, all against fakes (no CMS, no AI, no network)."""
import io
import json
import random
from datetime import date

import httpx
import pytest
from PIL import Image

from core import db, pipeline
from core.images import ProductImages, colours_from_specs
from core.publisher import (BrandIndex, CmsWriter, PublishRuleViolation, check_publish_rule,
                            create_payload, image_update_payload, update_payload)
from imagecheck import ImageChecker
from imagekit import Identifier, ImageKit, UploadStore
from imagekit.testing import FakeGallery, FakeVision

PATHS = pipeline.load_yaml("mobile", "config.yaml")["cms"]


def picture(seed: int, size=(800, 1000)) -> bytes:
    rnd = random.Random(seed)
    small = Image.frombytes("RGB", (9, 8), bytes(rnd.randrange(256) for _ in range(9 * 8 * 3)))
    buf = io.BytesIO()
    small.resize(size, Image.NEAREST).save(buf, "JPEG")
    return buf.getvalue()


class FakeFetcher:
    def __init__(self):
        self.urls = []

    def get_bytes(self, url):
        self.urls.append(url)
        if url.endswith("small.jpg"):
            return picture(hash(url) % 1000, (200, 200))
        return picture(sum(map(ord, url)))

    def get_text(self, url):
        """A 91mobiles gallery page: 4 renders in the Design slider, 2 photos in the grid below."""
        self.urls.append(url)
        base = url.split("?")[0]
        slide = "".join(f'<div class="card_slide"><img data-src="{base}-hres-{i}.jpg?tr=w-200"></div>'
                        for i in range(1, 5))
        grid = "".join(f'<div class="v-imgs"><img src="{base}-photo-{i}.jpg"></div>' for i in (1, 2))
        return (f'<section id="design"><h2>Design</h2><div class="slide_box">{slide}</div>'
                f'<div class="vert-wrapper">{grid}</div></section>'
                f'<section id="rear-camera"><img src="{base}-sample.jpg"></section>')

    def close(self):
        pass


@pytest.fixture
def colour_mode(monkeypatch):
    """Old image mode: images from clean_data, AI colour identification, main image on push."""
    real = pipeline.load_yaml

    def load(category, name):
        data = real(category, name)
        if name == "config.yaml":
            data = dict(data)
            data["images"] = {**data["images"], "source": {}, "identify_colours": True,
                              "upload_on_push": "main", "alt_template": "{product} - {colour} ({view})",
                              "file_template": "{product}-{colour}-{view}-{n}", "max_per_product": 12}
        return data
    monkeypatch.setattr(pipeline, "load_yaml", load)


def vision_responder(watermarked=(), views=None, colours=("Peach", "Black")):
    """Checker answers + identifier answers. `views` cycles over images per call."""
    views = views or ["angle", "back", "front", "back"]

    def respond(system, text, n):
        if system.startswith("You check"):
            return {"images": [{"index": i, "is_product": True, "product_count": 1,
                                "watermark": i in watermarked, "kind": "render",
                                "confidence": 0.95} for i in range(n)]}
        return {"images": [{"index": i, "view": views[i % len(views)],
                            "colour": colours[(i // 2) % len(colours)],
                            "hexacode": "#e8a98f" if (i // 2) % 2 == 0 else "#111111",
                            "confidence": 0.9} for i in range(n)],
                "colours": [{"name": c, "hexacode": h} for c, h in
                            zip(colours, ("#e8a98f", "#111111"))]}
    return respond


class FakeCms:
    def __init__(self, brands=None, existing=None, current=None):
        self.brands = brands if brands is not None else [
            {"_id": "b-oneplus", "name": "OnePlus", "slug": "oneplus"},
            {"_id": "b-xiaomi", "name": "Xiaomi", "slug": "xiaomi"},
            {"_id": "b-redmi", "name": "Redmi", "slug": "redmi"}]
        self.existing = existing or []
        self.current = current or {}
        self.requests = []
        self.created = 0

    def handler(self, request: httpx.Request):
        path = request.url.path
        body = json.loads(request.content) if request.content else None
        self.requests.append((request.method, path, body))
        if path.endswith("get-mobilebrand"):
            return httpx.Response(200, json={"success": True, "data": self.brands})
        if path.endswith("get-mobilemodels"):
            return httpx.Response(200, json={"data": {"data": self.existing, "hasNextPage": False}})
        if "create-mobileModel" in path:
            self.created += 1
            return httpx.Response(201, json={"success": True, "data": {"_id": f"m{self.created}"}})
        if "get-singleMobileModels" in path:
            return httpx.Response(200, json={"success": True, "data": self.current})
        if "update-mobileModel" in path:
            return httpx.Response(200, json={"success": True, "data": {}})
        return httpx.Response(404, text="no route")

    def writer(self):
        return CmsWriter(PATHS, base_url="https://cms.test/api", token="tok",
                         transport=httpx.MockTransport(self.handler), sleep=lambda s: None)

    def sent(self, kind):
        return [b for m, p, b in self.requests if kind in p]


@pytest.fixture
def engine(tmp_path):
    eng = db.get_engine(f"sqlite:///{tmp_path / 't.db'}")
    db.init_db(eng)
    return eng


def add_clean(engine, brand, name, *, images=4, launch="launched", price=49999, colours=None,
              day=date(2026, 11, 26)):
    rid, _ = db.upsert_discovered(category="mobile", source="91mobiles_latest", brand=brand,
                                  model_name=name, launch_status=launch,
                                  launch_date=day if launch == "launched" else None,
                                  source_url=f"https://www.91mobiles.com/{name.lower().replace(' ', '-')}",
                                  engine=engine)
    specs = {"rearCamera": {"rearCameraShootingModes": {"value": "Night, Portrait", "unit": ""}},
             "storage": {"internalMemory": {"value": 256, "unit": "GB"}},
             "battery": {"capacity": {"value": 7300, "unit": "mAh"}}}
    if colours:
        specs["general"] = {"colours": {"value": colours, "unit": ""}}
    clean = {"specs": specs, "images": [f"https://www.91-img.com/{rid}-{i}.jpg" for i in range(images)],
             "launch_price": price if launch == "launched" else None}
    db.set_status(rid, db.CLEAN, clean_data=clean, engine=engine)
    return rid


def tools(responder, tmp_path):
    vision = FakeVision(responder)
    gallery = FakeGallery()
    kit = ImageKit(gallery, UploadStore(":memory:"), Identifier(vision))
    return vision, gallery, kit, ImageChecker(vision, min_long_side=600, min_short_side=600)  # size rule exercised here; off in config


# --- publish rule ------------------------------------------------------------------
def test_publish_rule_never_true():
    with pytest.raises(PublishRuleViolation):
        check_publish_rule({"isPublished": True}, "create")
    with pytest.raises(PublishRuleViolation):
        check_publish_rule({"name": "x"}, "create")                 # must say false
    with pytest.raises(PublishRuleViolation):
        check_publish_rule({"isPublished": False}, "update")        # update never sends it
    with pytest.raises(PublishRuleViolation):
        check_publish_rule({"isPublished": "true"}, "create")
    check_publish_rule({"isPublished": False}, "create")
    check_publish_rule({"status": "active"}, "update")


def test_writer_refuses_before_sending():
    cms = FakeCms()
    w = cms.writer()
    with pytest.raises(PublishRuleViolation):
        w.create_model({"name": "x", "isPublished": True})
    with pytest.raises(PublishRuleViolation):
        w.update_model("m1", {"isPublished": False})
    assert cms.requests == []


# --- payloads ----------------------------------------------------------------------
def test_create_payload(engine):
    rid = add_clean(engine, "oneplus", "OnePlus 16")
    p = create_payload(db.get(rid, engine=engine), brand_id="b1", slug="oneplus-16",
                       images={"angleImage": "img1"},
                       mirror=PATHS and pipeline.load_yaml("mobile", "config.yaml")["publish"]["mirror_keys"])
    assert p["isPublished"] is False and p["isUpcoming"] is False and p["isUpcomming"] is False
    assert p["status"] == "active" and p["launchedAt"] == "2026-11-26T00:00:00.000Z"
    assert p["colors"] == [] and p["exterior"] == [] and p["interior"] == [] and p["otherImages"] == []
    assert p["minPrice"] == p["maxPrice"] == 49999 and p["angleImage"] == "img1"
    assert p["specs"]["rearCamera"]["shootingModes"] == {"value": "Night, Portrait", "unit": ""}
    assert p["specs"]["storage"]["internalStorage"] == {"value": 256, "unit": "GB"}

    up = add_clean(engine, "oneplus", "OnePlus 17", launch="upcoming")
    p2 = create_payload(db.get(up, engine=engine), brand_id="b1", slug="oneplus-17",
                        images={"angleImage": "img2"})
    assert p2["isUpcoming"] and p2["isUpcomming"] and p2["status"] == "upcoming"
    assert p2["minPrice"] == 0 and "launchedAt" not in p2

    u = update_payload(db.get(rid, engine=engine))
    assert "isPublished" not in u and u["status"] == "active" and "minPrice" not in u


def test_image_update_keeps_editor_work():
    ours = {"angleImage": "a1", "otherImages": ["o1", "o2"],
            "colors": [{"title": "Peach", "hexacode": "#e8a98f", "image": "o1"}]}
    fresh = image_update_payload(ours, {"angleImage": "a0", "otherImages": [], "colors": []})
    assert fresh == {"otherImages": ["o1", "o2"], "colors": ours["colors"]}
    edited = image_update_payload(ours, {"angleImage": "a0", "otherImages": [{"_id": "e1"}, "o2"],
                                         "colors": [{"title": "Red"}]})
    assert edited == {"otherImages": ["e1", "o2", "o1"]}           # editor colours untouched


def test_brand_index_sub_brand_first():
    aliases = {"Xiaomi": ["mi", "redmi"], "Apple": ["iphone"]}
    idx = BrandIndex([{"_id": "x", "name": "Xiaomi", "slug": "xiaomi"},
                      {"_id": "r", "name": "Redmi", "slug": "redmi"},
                      {"_id": "a", "name": "Apple", "slug": "apple"}], aliases)
    assert idx.lookup("xiaomi", "Xiaomi Redmi Note 17 Pro") == "r"
    assert idx.lookup("xiaomi", "Xiaomi 17T") == "x"
    assert idx.lookup("apple", "Apple iPhone 18") == "a"             # no "iPhone" brand in CMS
    assert idx.lookup("trump mobile", "Trump Mobile T1") is None
    only_x = BrandIndex([{"_id": "x", "name": "Xiaomi"}], aliases)
    assert only_x.lookup("xiaomi", "Xiaomi Redmi Note 17") == "x"


def test_colours_from_specs():
    assert colours_from_specs({"specs": {"general": {"colours": {"value": "Red, Black and Ice Blue"}}}}) \
        == ["Red", "Black", "Ice Blue"]
    assert colours_from_specs({}) == []


# --- images ------------------------------------------------------------------------
def test_product_images_stage1_then_cms_fields(engine, tmp_path):
    rid = add_clean(engine, "oneplus", "OnePlus 16", images=5)
    db.set_status(rid, db.CLEAN, engine=engine, clean_data={
        **db.get(rid, engine=engine)["clean_data"],
        "images": [f"https://www.91-img.com/{rid}-{i}.jpg" for i in range(4)]
        + ["https://www.91-img.com/small.jpg"]})
    vision, gallery, kit, checker = tools(vision_responder(watermarked=(1,)), tmp_path)
    pi = ProductImages("mobile", {"max_per_product": 12}, fetcher=FakeFetcher(), checker=checker,
                       kit=kit, engine=engine, tmp_dir=tmp_path / "img")
    from core.images import ImageStep
    step = ImageStep()
    pi.process(db.get(rid, engine=engine), step, which="main")
    rows = db.list_images(rid, engine=engine)
    assert [r["check_status"] for r in rows] == ["ok", "rejected", "ok", "ok", "rejected"]
    assert rows[1]["check_reason"] == "watermark" and "too small" in rows[4]["check_reason"]
    assert step.uploaded == 1 and len(gallery.uploads) == 1
    main = next(r for r in rows if r["role"] == "main")
    assert main["view"] == "angle" and main["upload_status"] == "uploaded"
    assert main["filename"] == "oneplus-16-peach-angle-1.jpg"
    assert gallery.annotations[main["gallery_id"]]["hexacode"] == "#e8a98f"
    assert pi.pending(rid) == 2
    assert all(r["local_path"] is None for r in rows if r["check_status"] == "rejected")
    fields, flags = pi.cms_fields(rid)
    assert fields == {"angleImage": "img1", "otherImages": [], "colors": [
        {"title": "Peach", "hexacode": "#e8a98f", "image": "img1"}]}
    assert "colour names suggested by AI" in flags

    step2 = ImageStep()
    pi.process(db.get(rid, engine=engine), step2, which="all")
    assert step2.uploaded == 2 and pi.pending(rid) == 0
    assert vision.calls and len([c for c in vision.calls]) == 2      # no new AI calls in stage 2
    fields, _ = pi.cms_fields(rid)
    assert fields["angleImage"] == "img1" and fields["otherImages"] == ["img2", "img3"]
    assert [c["title"] for c in fields["colors"]] == ["Peach", "Black"]
    assert fields["colors"][1]["image"] == "img3"                    # Black back view
    assert not list((tmp_path / "img").rglob("*.img"))               # temp files gone


def test_missing_hex_leaves_colours_empty(engine, tmp_path):
    rid = add_clean(engine, "oneplus", "OnePlus 16", images=2)

    def respond(system, text, n):
        if system.startswith("You check"):
            return {"images": [{"index": i, "is_product": True, "product_count": 1,
                                "watermark": False, "kind": "render", "confidence": 0.9}
                               for i in range(n)]}
        return {"images": [{"index": 0, "view": "back", "colour": "Peach", "hexacode": ""},
                           {"index": 1, "view": "front", "colour": "Peach", "hexacode": ""}],
                "colours": [{"name": "Peach", "hexacode": ""}]}
    vision, gallery, kit, checker = tools(respond, tmp_path)
    pi = ProductImages("mobile", {}, fetcher=FakeFetcher(), checker=checker, kit=kit,
                       engine=engine, tmp_dir=tmp_path / "img")
    from core.images import ImageStep
    pi.process(db.get(rid, engine=engine), ImageStep(), which="all")
    fields, flags = pi.cms_fields(rid)
    assert fields["colors"] == [] and flags == ["check colours: no hex code for Peach"]


# --- push + fill_images ------------------------------------------------------------
def test_push_creates_drafts_and_reviews(engine, tmp_path, monkeypatch, colour_mode):
    monkeypatch.setenv("IMAGE_TMP_DIR", str(tmp_path / "img"))
    ok = add_clean(engine, "oneplus", "OnePlus 16")
    nobrand = add_clean(engine, "trump mobile", "Trump Mobile T1")
    dup = add_clean(engine, "xiaomi", "Xiaomi Redmi Note 17")
    cms = FakeCms(existing=[{"_id": "c9", "name": "Redmi Note 17", "slug": "xiaomi-redmi-note-17",
                             "brand": {"name": "Redmi", "slug": "redmi"}}])
    vision, gallery, kit, checker = tools(vision_responder(), tmp_path)
    rep = pipeline.push("mobile", writer=cms.writer(), fetcher=FakeFetcher(), checker=checker,
                        kit=kit, engine=engine)
    assert rep.counts == {"pushed": 1, "needs_review": 2}
    row = db.get(ok, engine=engine)
    assert row["status"] == db.PUBLISHED and row["cms_product_id"] == "m1"
    assert row["error_message"] == "images: 3 more image(s) to upload"
    assert "brand 'trump mobile' is not in the CMS" in db.get(nobrand, engine=engine)["error_message"]
    assert "already in the CMS: Redmi Note 17 (c9)" in db.get(dup, engine=engine)["error_message"]
    [sent] = cms.sent("create-mobileModel")
    assert sent["isPublished"] is False and sent["brand"] == "b-oneplus"
    assert sent["angleImage"] == "img1" and sent["slug"] == "16" and sent["phoneType"] == "Smart Phone" and sent["colors"] == []
    assert len(gallery.uploads) == 1                                 # stage 1: main image only

    # stage 2: the rest + colours; the editor already set a different main image
    cms.current = {"_id": "m1", "brand": {"_id": "b-oneplus"}, "angleImage": "editor-img",
                   "otherImages": [], "colors": []}
    rep2 = pipeline.fill_images("mobile", writer=cms.writer(), fetcher=FakeFetcher(),
                                checker=checker, kit=kit, engine=engine)
    assert rep2.counts == {"done": 1}
    [upd] = cms.sent("update-mobileModel")
    assert "isPublished" not in upd and "angleImage" not in upd and "brand" not in upd   # editor's main image untouched
    assert upd["otherImages"] == ["img2", "img3", "img4"]
    assert [c["title"] for c in upd["colors"]] == ["Peach", "Black"]
    assert db.get(ok, engine=engine)["error_message"] == "images: colour names suggested by AI"
    # nothing left: a re-run does nothing
    assert pipeline.fill_images("mobile", writer=cms.writer(), fetcher=FakeFetcher(),
                                checker=checker, kit=kit, engine=engine).counts == {}


def test_push_waits_without_usable_image(engine, tmp_path, monkeypatch, colour_mode):
    monkeypatch.setenv("IMAGE_TMP_DIR", str(tmp_path / "img"))
    rid = add_clean(engine, "oneplus", "OnePlus 16", images=2)
    cms = FakeCms()
    vision, gallery, kit, checker = tools(vision_responder(watermarked=(0, 1)), tmp_path)
    rep = pipeline.push("mobile", writer=cms.writer(), fetcher=FakeFetcher(), checker=checker,
                        kit=kit, engine=engine)
    assert rep.counts == {"waiting_images": 1}
    row = db.get(rid, engine=engine)
    assert row["status"] == db.CLEAN and "waiting for a usable main image" in row["error_message"]
    assert cms.sent("create-mobileModel") == [] and gallery.uploads == []


def test_push_updates_launched_phone(engine, tmp_path):
    rid, _ = db.upsert_discovered(category="mobile", source="s", brand="oneplus",
                                  model_name="OnePlus 15", launch_status="launched",
                                  launch_date=date(2026, 10, 1), engine=engine)
    db.set_status(rid, db.NEEDS_UPDATE, cms_product_id="c1", engine=engine)
    cms = FakeCms(current={"_id": "c1", "brand": {"_id": "b-oneplus", "name": "OnePlus"},
                           "angleImage": {"_id": "a1"}, "otherImages": [{"_id": "o1"}, "o2"]})
    vision, gallery, kit, checker = tools(vision_responder(), tmp_path)
    rep = pipeline.push("mobile", writer=cms.writer(), fetcher=FakeFetcher(), checker=checker,
                        kit=kit, engine=engine)
    assert rep.counts == {"updated": 1}
    [upd] = cms.sent("update-mobileModel/c1")
    # only the launch facts: the fixed backend leaves brand and images alone
    assert upd == {"isUpcoming": False, "isUpcomming": False, "status": "active",
                   "launchedAt": "2026-10-01T00:00:00.000Z"}
    assert not cms.sent("get-singleMobileModels/c1")            # no extra read
    assert db.get(rid, engine=engine)["status"] == db.EXISTS


def test_dry_run_sends_nothing_without_ai(engine, tmp_path, monkeypatch):
    for k in ("AI_BASE_URL", "AI_MODEL", "AI_API_KEY", "IMAGE_AI_BASE_URL", "IMAGE_AI_MODEL",
              "IMAGE_AI_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    rid = add_clean(engine, "oneplus", "OnePlus 16")
    fetcher = FakeFetcher()
    rep = pipeline.push("mobile", fetcher=fetcher, engine=engine, dry_run=True)
    assert rep.counts == {"would_create": 1} and fetcher.urls == []
    [prev] = rep.previews
    assert prev["payload"]["isPublished"] is False
    assert prev["payload"]["angleImage"] == "<main image: needs vision AI>"
    assert db.get(rid, engine=engine)["status"] == db.CLEAN

    # a real run without a vision AI touches nothing and says why
    cms = FakeCms()
    rep2 = pipeline.push("mobile", writer=cms.writer(), fetcher=fetcher, engine=engine,
                         gallery=FakeGallery())
    assert rep2.counts == {"waiting_images": 1} and "vision AI" in rep2.details[0]
    assert fetcher.urls == [] and cms.sent("create") == []


def test_model_only_name():
    from core.publisher import model_only_name as m
    assert m("OnePlus 16", ["oneplus", "OnePlus"]) == "16"
    assert m("Apple iPhone 18 Pro Max", ["apple", "Apple"]) == "iPhone 18 Pro Max"
    assert m("Xiaomi Redmi Note 17", ["xiaomi", "Redmi"]) == "Note 17"
    assert m("Xiaomi Redmi Note 17", ["xiaomi", "Xiaomi"]) == "Redmi Note 17"
    assert m("Trump Mobile T1", ["trump mobile"]) == "T1"
    assert m("Honor", ["honor"]) == "Honor"


def test_dry_run_reads_brand_ids_but_writes_nothing(engine, tmp_path, monkeypatch):
    monkeypatch.setenv("IMAGE_TMP_DIR", str(tmp_path / "img"))
    rid = add_clean(engine, "xiaomi", "Xiaomi Redmi Note 17")
    cms = FakeCms()
    vision, gallery, kit, checker = tools(vision_responder(), tmp_path)
    rep = pipeline.push("mobile", writer=cms.writer(), fetcher=FakeFetcher(), checker=checker,
                        kit=kit, engine=engine, dry_run=True)
    [prev] = rep.previews
    assert prev["payload"]["brand"] == "b-redmi" and prev["payload"]["name"] == "Note 17"
    assert prev["payload"]["slug"] == "note-17"                 # model name only, no brand
    assert {m for m, _, _ in cms.requests} == {"GET"}                # reads only
    assert db.get(rid, engine=engine)["status"] == db.CLEAN


def test_slider_images_uploaded_with_model_name(engine, tmp_path, monkeypatch):
    """Current mode: Design-slider renders only, no colour step, every usable image uploaded
    on push with the product name as alt text; the first one is the main image."""
    monkeypatch.setenv("IMAGE_TMP_DIR", str(tmp_path / "img"))
    rid = add_clean(engine, "oneplus", "OnePlus 16")
    cms = FakeCms()
    vision, gallery, kit, checker = tools(vision_responder(), tmp_path)
    kit.alt_template, kit.file_template = "{product}", "{product}-{n}"
    fetcher = FakeFetcher()
    rep = pipeline.push("mobile", writer=cms.writer(), fetcher=fetcher, checker=checker,
                        kit=kit, engine=engine)
    assert rep.counts == {"pushed": 1}
    page = "https://www.91mobiles.com/oneplus-16"
    assert f"{page}?ty=gallery" in fetcher.urls
    # only the 4 slider renders, query strings dropped; grid photos and camera samples ignored
    srcs = [im["source_url"] for im in db.list_images(rid, engine=engine)]
    assert srcs == [f"{page}-hres-{i}.jpg" for i in range(1, 5)]
    assert len(gallery.uploads) == 4
    assert {u["alt"] for u in gallery.uploads} == {"OnePlus 16"}
    [sent] = cms.sent("create-mobileModel")
    assert sent["isPublished"] is False and sent["colors"] == []
    assert sent["angleImage"] == "img1" and sent["otherImages"] == ["img2", "img3", "img4"]
    # no colour/view questions were asked: only the check prompt went to the AI
    assert len(vision.calls) == 1                                    # one check batch, no identify call
    # nothing left for stage 2
    assert pipeline.fill_images("mobile", writer=cms.writer(), fetcher=FakeFetcher(),
                                checker=checker, kit=kit, engine=engine).counts == {}


class SmartprixFetcher(FakeFetcher):
    """FakeFetcher plus a Smartprix sitemap and product page."""
    def get_text(self, url):
        if "smartprix.com/sitemaps" in url:
            self.urls.append(url)
            return ("<urlset><url><loc>https://www.smartprix.com/mobiles/oneplus-16-12gb-ram-ppd1aaaa</loc></url>"
                    "<url><loc>https://www.smartprix.com/mobiles/oneplus-16-ppd1gxjpt2qh</loc></url>"
                    "<url><loc>https://www.smartprix.com/mobiles/oneplus-16-pro-ppd1bbbb</loc></url></urlset>")
        if "smartprix.com/mobiles/" in url:
            self.urls.append(url)
            return ('<div class="sm-fullspecs"><table><tr><td>Weight</td><td>217 g</td></tr>'
                    '<tr><td>Colors</td><td>Peach, Black</td></tr></table></div>')
        return super().get_text(url)


def test_smartprix_colours_then_ai_matches_images(engine, tmp_path, monkeypatch):
    monkeypatch.setenv("IMAGE_TMP_DIR", str(tmp_path / "img"))
    rid = add_clean(engine, "oneplus", "OnePlus 16")
    cms = FakeCms()
    vision, gallery, kit, checker = tools(vision_responder(), tmp_path)
    kit.alt_template, kit.file_template = "{product} - {colour}", "{product}-{colour}-{n}"
    fetcher = SmartprixFetcher()
    rep = pipeline.push("mobile", writer=cms.writer(), fetcher=fetcher, checker=checker,
                        kit=kit, engine=engine)
    assert rep.counts == {"pushed": 1}
    # the base page, not the RAM variant or the Pro
    assert "https://www.smartprix.com/mobiles/oneplus-16-ppd1gxjpt2qh" in fetcher.urls
    row = db.get(rid, engine=engine)
    assert row["clean_data"]["specs"]["general"]["colours"]["value"] == "Peach, Black"
    assert row["clean_data"]["colour_source"].endswith("oneplus-16-ppd1gxjpt2qh")
    assert {u["alt"] for u in gallery.uploads} == {"OnePlus 16 - Peach", "OnePlus 16 - Black"}
    [sent] = cms.sent("create-mobileModel")
    assert [c["title"] for c in sent["colors"]] == ["Peach", "Black"]
    assert all(c["hexacode"] and c["image"] for c in sent["colors"])
    assert len(sent["otherImages"]) == 3 and sent["isPublished"] is False
    assert "suggested" not in (row["error_message"] or "")


def test_smartprix_parsing_and_matching():
    from sources.smartprix import SmartprixColours, parse_colours, split_colours
    assert split_colours("Black, Silver and Orange") == ["Black", "Silver", "Orange"]
    assert split_colours("Pantone: Coal Smoke, Capulet Olive") == ["Coal Smoke", "Capulet Olive"]
    assert split_colours("Star White | Solar Orange") == ["Star White", "Solar Orange"]
    assert parse_colours("<div class='sm-fullspecs'><table><tr><td>Colours</td>"
                         "<td>Titan Grey / Ice Blue</td></tr></table></div>") == ["Titan Grey", "Ice Blue"]
    assert parse_colours("<p>no table</p>") == []

    class F:
        def get_text(self, url):
            return ("<loc>https://www.smartprix.com/mobiles/xiaomi-redmi-note-17-pro-max-5g-12gb-ram-ppd17f</loc>"
                    "<loc>https://www.smartprix.com/mobiles/xiaomi-poco-f8-ppd15d</loc>"
                    "<loc>https://www.smartprix.com/mobiles/samsung-galaxy-a07-4g-ppd1a</loc>"
                    "<loc>https://www.smartprix.com/mobiles/samsung-galaxy-a07-5g-ppd1b</loc>")
    sp = SmartprixColours(F())
    assert sp.find_page("xiaomi", "Xiaomi Redmi Note 17 Pro Max 5G").endswith("12gb-ram-ppd17f")
    assert sp.find_page("poco", "POCO F8").endswith("xiaomi-poco-f8-ppd15d")
    assert sp.find_page("samsung", "Samsung Galaxy A07 4G").endswith("a07-4g-ppd1a")
    assert sp.find_page("samsung", "Samsung Galaxy A07 5G").endswith("a07-5g-ppd1b")
    assert sp.find_page("samsung", "Samsung Galaxy A08") is None


def test_old_backend_mode_sends_refs_and_refuses_without_main_image():
    """cms.send_current_refs_on_update: true (old backend): refs are sent back; a model
    with no main image is refused rather than letting the old route write a random id."""
    cms = FakeCms(current={"_id": "c9", "brand": "b-oneplus", "otherImages": []})
    w = cms.writer(); w.paths = dict(w.paths, send_current_refs_on_update=True)
    with pytest.raises(__import__("core.cms", fromlist=["CmsError"]).CmsError):
        w.update_model("c9", {"status": "active"})
    assert not cms.sent("update-mobileModel")              # nothing written
    cms.current = {"_id": "c9", "brand": "b-oneplus", "angleImage": "a1", "otherImages": ["o1"]}
    w.update_model("c9", {"status": "active"})
    [upd] = cms.sent("update-mobileModel")
    assert upd == {"status": "active", "brand": "b-oneplus", "angleImage": "a1", "otherImages": ["o1"]}


def test_price_never_from_stores_and_expected_price_used():
    import re as _re
    import yaml as _yaml
    rules = _yaml.safe_load(open("categories/mobile/brand_sites.yaml"))["91mobiles"]["price"]
    assert all("ld_json" not in r for r in rules)          # offers.* = Amazon/Flipkart prices
    rx = rules[0]["regex"]
    assert _re.search(rx, "<div>Expected Price</div><span>₹ 49,999</span>").group(1) == "49,999"
    assert _re.search(rx, "Amazon ₹119,999 Go To Store") is None


def test_phone_type_and_os_and_model_slug():
    from core.publisher import model_slug, operating_system, phone_type
    smart = {"specs": {"display": {"screenSize": {"value": 6.7}},
                       "keySpecs": {"operatingSystem": {"value": "Android v17"}}}}
    keypad = {"specs": {"display": {"screenSize": {"value": 1.8}}}}
    assert phone_type(smart) == "Smart Phone" and phone_type(keypad) == "Keypad phone"
    assert operating_system(smart) == "Android v17" and operating_system(keypad) == ""
    assert model_slug({"model_name": "Xiaomi 18 Pro", "brand": "xiaomi"}, "Xiaomi") == "18-pro"


def test_duplicate_slug_fails_before_images(engine, tmp_path):
    rid = add_clean(engine, "oneplus", "OnePlus 16")
    cms = FakeCms(existing=[{"_id": "x1", "name": "16", "slug": "16",
                             "brand": {"_id": "b-other", "name": "Other", "slug": "other"}}])
    vision, gallery, kit, checker = tools(vision_responder(), tmp_path)
    fetcher = FakeFetcher()
    rep = pipeline.push("mobile", writer=cms.writer(), fetcher=fetcher, checker=checker,
                        kit=kit, engine=engine)
    row = db.get(rid, engine=engine)
    assert row["status"] == db.FAILED and "slug '16' is already used" in row["error_message"]
    assert not cms.sent("create-mobileModel") and fetcher.urls == []    # no images fetched
