"""imagecheck + imagekit, with a fake AI and a fake gallery (no network)."""
import io
import json
import random

import httpx
import pytest
from PIL import Image

from imagecheck import ImageChecker, ImageInput
from imagekit import CmsGallery, GalleryError, ImageKit, UploadStore, norm_hex, slugify
from imagekit.testing import FakeGallery, FakeVision
from imagevision import VisionUnavailable, image_data_url, providers_from_env


def picture(seed: int, size=(800, 1000), fmt="JPEG") -> bytes:
    rnd = random.Random(seed)
    w, h = 9, 8
    small = Image.frombytes("RGB", (w, h), bytes(rnd.randrange(256) for _ in range(w * h * 3)))
    buf = io.BytesIO()
    small.resize(size, Image.NEAREST).save(buf, fmt)
    return buf.getvalue()


def answers(**per_index):
    """Responder that answers {"images": [...]} with defaults, overridden per index."""
    def respond(system, text, n):
        base = {"is_product": True, "product_count": 1, "watermark": False, "kind": "render",
                "other_issue": "", "confidence": 0.95}
        return {"images": [dict(base, index=i, **per_index.get(f"i{i}", {})) for i in range(n)]}
    return respond


# --- imagevision -------------------------------------------------------------------
def test_providers_image_first_then_general(monkeypatch):
    for k in ("IMAGE_AI_BASE_URL", "IMAGE_AI_MODEL", "IMAGE_AI_API_KEY",
              "AI_BASE_URL", "AI_MODEL", "AI_API_KEY", "AI_2_BASE_URL"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AI_BASE_URL", "https://g.test/v1")
    monkeypatch.setenv("AI_MODEL", "gem")
    monkeypatch.setenv("AI_API_KEY", "k")
    assert [p.model for p in providers_from_env()] == ["gem"]
    monkeypatch.setenv("IMAGE_AI_BASE_URL", "https://o.test/v1")
    monkeypatch.setenv("IMAGE_AI_MODEL", "vis")
    monkeypatch.setenv("IMAGE_AI_API_KEY", "k2")
    assert [p.model for p in providers_from_env()] == ["vis", "gem"]


def test_no_provider_raises():
    from imagevision import VisionClient
    with pytest.raises(VisionUnavailable):
        VisionClient(providers=[])


def test_image_data_url_shrinks_and_flattens():
    buf = io.BytesIO()
    Image.new("RGBA", (2000, 1000), (255, 0, 0, 0)).save(buf, "PNG")
    url = image_data_url(buf.getvalue(), max_side=500)
    assert url.startswith("data:image/jpeg;base64,")
    import base64
    img = Image.open(io.BytesIO(base64.b64decode(url.split(",", 1)[1])))
    assert max(img.size) == 500 and img.mode == "RGB"


# --- imagecheck ----------------------------------------------------------------------
def test_local_checks_reject_small_broken_and_duplicates():
    vision = FakeVision(answers())
    a = picture(1)
    imgs = [ImageInput("1", a), ImageInput("2", a), ImageInput("3", picture(2, (300, 300))),
            ImageInput("4", b"not an image"), ImageInput("5", picture(3)),
            ImageInput("6", picture(1, fmt="PNG"))]
    res = {r.key: r for r in ImageChecker(vision, min_long_side=600, min_short_side=600)
           .check("OnePlus 16", imgs)}
    assert res["1"].ok and res["5"].ok
    assert not res["2"].ok and res["2"].duplicate_of == "1" and "same file" in res["2"].reasons[0]
    assert not res["3"].ok and "too small" in res["3"].reasons[0]
    assert not res["4"].ok and res["4"].reasons == ["not a readable image"]
    assert not res["6"].ok and "near-duplicate of image 1" in res["6"].reasons[0]
    assert vision.calls == [('Product: "OnePlus 16". 2 image(s) follow.', 2)]   # only 1 and 5


def test_ai_rejects_watermark_not_product_and_unsure():
    vision = FakeVision(answers(
        i1={"watermark": True, "watermark_text": "91mobiles"},
        i2={"is_product": False},
        i3={"confidence": 0.4},
        i4={"kind": "photo", "product_count": 3}))
    imgs = [ImageInput(str(i), picture(10 + i)) for i in range(5)]
    res = ImageChecker(vision).check("vivo X500", imgs)
    assert [r.ok for r in res] == [True, False, False, False, True]
    assert res[1].reasons == ["watermark: 91mobiles"] and res[1].watermark
    assert res[2].reasons == ["not the product"]
    assert "AI not sure enough" in res[3].reasons[0]
    assert res[4].kind == "photo" and res[4].product_count == 3
    strict = ImageChecker(FakeVision(answers(i0={"kind": "photo"})), allow_photos=False,
                          allow_groups=False).check("X", [ImageInput("a", picture(50))])
    assert not strict[0].ok and "not a studio render (photo)" in strict[0].reasons


def test_missing_ai_answer_is_not_ok_and_batches():
    def respond(system, text, n):
        return {"images": [{"index": 0, "is_product": True, "product_count": 1,
                            "watermark": False, "kind": "render", "confidence": 0.9}]}
    vision = FakeVision(respond)
    res = ImageChecker(vision, batch_size=2).check("X", [ImageInput(str(i), picture(20 + i))
                                                         for i in range(3)])
    assert [r.ok for r in res] == [True, False, True]
    assert res[1].reasons == ["AI gave no answer for this image"]
    assert [n for _, n in vision.calls] == [2, 1]


# --- imagekit ------------------------------------------------------------------------
def ident_responder(images, colours):
    def respond(system, text, n):
        return {"images": [dict(images[i], index=i) for i in range(n)], "colours": colours}
    return respond


def test_identify_with_trusted_colour_list():
    vision = FakeVision(ident_responder(
        [{"colour": "peach", "view": "angle", "hexacode": "E8A98F", "confidence": 0.9},
         {"colour": "Black", "view": "back", "hexacode": "#222222"},
         {"colour": "Gold", "view": "front", "hexacode": "#ccaa00"},     # not in the list
         {"colour": "Black", "view": "group", "hexacode": ""}],
        [{"name": "Peach", "hexacode": "#e8a98f"}, {"name": "Black", "hexacode": "#1a1a1a"},
         {"name": "Gold", "hexacode": "#ccaa00"}]))
    from imagekit import Identifier
    ident = Identifier(vision).identify(
        "OnePlus 16", [(str(i), picture(30 + i)) for i in range(4)],
        colours=["Peach", "Black", "Blue"])
    assert [(i.colour, i.view, i.hexacode) for i in ident.images] == [
        ("Peach", "angle", "#e8a98f"), ("Black", "back", "#222222"),
        (None, "front", "#ccaa00"), (None, "group", None)]
    names = {c.name: c for c in ident.colours}
    assert set(names) == {"Peach", "Black", "Blue"} and not names["Peach"].suggested
    assert names["Black"].hexacode == "#1a1a1a" and names["Blue"].hexacode is None
    assert "image 2: colour 'Gold' is not in the list" in ident.flags
    assert "no image for colour 'Blue'" in ident.flags
    assert 'Colour list: "Peach", "Black", "Blue".' in vision.calls[0][0]


def test_identify_without_list_marks_suggested():
    vision = FakeVision(ident_responder(
        [{"colour": "Peach", "view": "back", "hexacode": "#e8a98f"}],
        [{"name": "Peach", "hexacode": "#e8a98f"}]))
    from imagekit import Identifier
    ident = Identifier(vision).identify("OnePlus 16", [("1", picture(40))])
    assert [(c.name, c.suggested) for c in ident.colours] == [("Peach", True)]
    assert ident.flags == []


def test_process_names_uploads_annotates_and_picks():
    vision = FakeVision(ident_responder(
        [{"colour": "Peach", "view": "back", "hexacode": "#e8a98f"},
         {"colour": "Peach", "view": "angle", "hexacode": "#e8a98f"},
         {"colour": "Black", "view": "front", "hexacode": "#111111"},
         {"colour": "Black", "view": "back", "hexacode": "#111111"},
         {"colour": "", "view": "group", "hexacode": ""}],
        [{"name": "Peach", "hexacode": "#e8a98f"}, {"name": "Black", "hexacode": "#111111"}]))
    gallery, store = FakeGallery(), UploadStore(":memory:")
    from imagekit import Identifier
    kit = ImageKit(gallery, store, Identifier(vision))
    imgs = [(str(i), picture(60 + i)) for i in range(5)]
    res = kit.process("OnePlus 16", imgs, colours=["Peach", "Black"])
    assert res.main == "1"                                   # Peach angle shot
    assert res.best_per_colour == {"Peach": "0", "Black": "3"}   # back views preferred
    assert [i.filename for i in res.images] == [
        "oneplus-16-peach-back-1.jpg", "oneplus-16-peach-angle-2.jpg",
        "oneplus-16-black-front-3.jpg", "oneplus-16-black-back-4.jpg", "oneplus-16-5.jpg"]
    assert res.images[0].alt == "OnePlus 16 - Peach (back)"
    assert res.images[4].alt == "OnePlus 16"
    assert [u["id"] for u in gallery.uploads] == ["img1", "img2", "img3", "img4", "img5"]
    assert gallery.annotations["img1"] == {"hexacode": "#e8a98f", "colorName": "Peach",
                                           "view": "back"}
    assert "img5" not in gallery.annotations                 # group shot: nothing to store

    # a second run (retry, or another product with the same photos) uploads nothing
    gallery2_before = len(gallery.uploads)
    res2 = kit.process("OnePlus 16", imgs, colours=["Peach", "Black"])
    assert len(gallery.uploads) == gallery2_before
    assert all(i.reused for i in res2.images)
    assert [i.gallery_id for i in res2.images] == [i.gallery_id for i in res.images]


def test_process_main_only():
    vision = FakeVision(ident_responder(
        [{"colour": "Red", "view": "back", "hexacode": "#c8102e"},
         {"colour": "Red", "view": "front", "hexacode": "#c8102e"}],
        [{"name": "Red", "hexacode": "#c8102e"}]))
    gallery = FakeGallery()
    from imagekit import Identifier
    res = ImageKit(gallery, None, Identifier(vision)).process(
        "OPPO Reno 11", [("a", picture(70)), ("b", picture(71))], upload="main")
    assert res.main == "b" and [i.gallery_id for i in res.images] == [None, "img1"]
    assert gallery.uploads[0]["filename"] == "oppo-reno-11-red-front-2.jpg"


def test_helpers():
    assert norm_hex("E8A98F") == "#e8a98f" and norm_hex("#12345") is None and norm_hex(None) is None
    assert slugify("Galaxy S26+ (5G)") == "galaxy-s26-plus-5g"


# --- CmsGallery (fake HTTP) ------------------------------------------------------------
def test_cms_gallery_upload_and_annotate():
    seen = []

    def handler(request: httpx.Request):
        seen.append(request)
        if request.method == "POST":
            body = request.content
            assert b'name="fileName"' in body and b"oneplus-16-1.jpg" in body
            assert b'name="alternativeText"' in body
            return httpx.Response(201, json={"success": True, "message": "saved",
                                             "data": {"_id": "abc123", "url": "https://s3/x.jpg"}})
        return httpx.Response(200, json={"success": True, "data": {}})

    g = CmsGallery("https://cms.test/api", "tok", transport=httpx.MockTransport(handler),
                   sleep=lambda s: None)
    img = g.upload(b"\xff\xd8data", "oneplus-16-1.jpg", "OnePlus 16")
    assert (img.id, img.url) == ("abc123", "https://s3/x.jpg")
    g.annotate("abc123", {"hexacode": "#e8a98f"})
    assert str(seen[0].url) == "https://cms.test/api/admin/images/create-image"
    assert seen[0].headers["authorization"] == "Bearer tok"
    assert str(seen[1].url) == "https://cms.test/api/admin/images/update-image/abc123"
    assert json.loads(seen[1].content) == {"hexacode": "#e8a98f"}


def test_cms_gallery_errors_and_no_retry_on_500():
    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(200, json={"message": "File not supported or empty file"})
        return httpx.Response(500, text="boom")

    g = CmsGallery("https://cms.test", "tok", transport=httpx.MockTransport(handler),
                   sleep=lambda s: None)
    with pytest.raises(GalleryError, match="no image id"):
        g.upload(b"x", "a.jpg", "A")
    with pytest.raises(GalleryError, match="HTTP 500"):
        g.upload(b"x", "a.jpg", "A")
    assert len(calls) == 2            # a 500 is not retried (the upload may have been saved)


def test_cms_gallery_needs_url_and_token(monkeypatch):
    from imagekit import GalleryNotConfigured
    for k in ("IMAGEKIT_GALLERY_URL", "API_BASE_URL", "IMAGEKIT_GALLERY_TOKEN", "API_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    with pytest.raises(GalleryNotConfigured):
        CmsGallery()
    with pytest.raises(GalleryNotConfigured):
        CmsGallery("https://cms.test")


def test_no_size_limit_by_default():
    res = ImageChecker(FakeVision(answers())).check("X", [ImageInput("s", picture(90, (120, 260)))])
    assert res[0].ok and (res[0].width, res[0].height) == (120, 260)
