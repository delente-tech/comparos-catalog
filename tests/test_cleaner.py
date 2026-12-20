"""Phase 5: rules mapping + AI fill (AI mocked at the HTTP level through the real OpenAI SDK)."""
import json

import httpx
import pytest

from core import db, pipeline
from core.ai import AIClient, AIUnavailable, Provider, parse_json
from core.ai_fill import ai_fill
from core.cleaner import RuleCleaner, camel, parse_lenses, parse_number

RAW_91 = {
    "source": "91mobiles", "spec_url": "https://www.91mobiles.com/vivo-x500-price-in-india",
    "images": ["https://img/x500-1.jpg"], "launch_price": 119999,
    "sections": [
        {"title": "General", "rows": [
            {"label": "Launch Date", "value": "November 26, 2026 (Official)"},
            {"label": "Operating System", "value": "Android v17"}]},
        {"title": "Performance", "rows": [
            {"label": "Chipset", "value": "MediaTek Dimensity 9600M"},
            {"label": "RAM", "value": "12 GB / 16 GB"},
            {"label": "AnTuTu Score", "value": "3.9M+"}]},
        {"title": "Display", "rows": [
            {"label": "Screen Size", "value": "6.59 inches (16.74 cm)"},
            {"label": "Screen to Body Ratio (calculated)", "value": "90.95 %"},
            {"label": "Resolution", "value": "1260x2750 px (FHD+)"}]},
        {"title": "Design", "rows": [{"label": "Weight", "value": "211 grams"}]},
        {"title": "Rear Camera", "rows": [
            {"label": "Resolution", "value": "Primary: MP: 50 MP; Lens Features: Wide Angle; Sensor Name: Sony LYT 828\n"
                                             "Secondary: MP: 50 MP; Lens Features: Ultra-Wide Angle; Aperture: f/2.0\n"
                                             "Tertiary: MP: 64 MP; Lens Features: Telephoto"},
            {"label": "Flash", "value": "Yes, LED Flash"},
            {"label": "Video Recording", "value": "8K @30 fps\nUHD @30/60 fps"}]},
        {"title": "Front Camera", "rows": [
            {"label": "Resolution", "value": "Primary: MP: 32 MP; Aperture: f/2.2"},
            {"label": "Flash", "value": "No"}]},
        {"title": "Battery", "rows": [{"label": "Capacity", "value": "7500 mAh"}]},
        {"title": "Storage", "rows": [{"label": "Internal Storage", "value": "256 GB"}]},
        {"title": "Network & Connectivity", "rows": [
            {"label": "SIM Slot(s)", "value": "Dual SIM"},
            {"label": "Network Support", "value": "5G, 4G"},
            {"label": "Satellite Messaging", "value": "Yes, two-way"}]},          # unknown label
        {"title": "Sensors", "rows": [
            {"label": "Other Sensors", "value": "Light sensor, Proximity sensor, Gyroscope"}]},
    ],
}


def spec(res, sk):
    s, k = sk.split(".")
    return res.specs.get(s, {}).get(k)


@pytest.mark.parametrize("label,expected", [
    ("SIM Slot(s)", "simSlotS"), ("Screen to Body Ratio (calculated)", "screenToBodyRatioCalculated"),
    ("HDR 10 / HDR+ Support", "hdr10HdrSupport"), ("Wi-Fi", "wiFi"), ("Graphics (GPU)", "graphicsGpu"),
])
def test_camel_matches_cms(label, expected):
    assert camel(label) == expected


@pytest.mark.parametrize("text,unit,expected", [
    ("6.59 inches (16.74 cm)", "inch", "6.59"), ('16.74 cm (6.59")', "inch", "6.59"),
    ("7500 mAh (TYP)", "mAh", "7500"), ("211 grams", "g", "211"), ("90.95 %", "percent", "90.95"),
    ("12 GB / 16 GB", "GB", "12"), ("Not available", "GB", None), ("120.0 Hz", "Hz", "120"),
])
def test_parse_number(text, unit, expected):
    assert parse_number(text, unit) == expected


def test_parse_lenses():
    l = parse_lenses("Primary: MP: 50 MP; Aperture: f/1.8\nSecondary: MP: 8 MP")
    assert l == [{"role": "Primary", "mp": "50 MP", "aperture": "f/1.8"}, {"role": "Secondary", "mp": "8 MP"}]


def test_rules_map_91mobiles():
    res = RuleCleaner("mobile").clean(RAW_91)
    v = lambda k: (spec(res, k) or {}).get("value")
    u = lambda k: (spec(res, k) or {}).get("unit")
    assert (v("display.screenSize"), u("display.screenSize")) == ("6.59", "inch")
    assert (v("battery.batteryCapacity"), u("battery.batteryCapacity")) == ("7500", "mAh")
    assert v("display.screenToBodyRatioCalculated") == "90.95"
    assert v("design.weight") == "211" and v("keySpecs.ram") == "12"
    assert v("keySpecs.operatingSystem") == "Android v17" and v("general.launchDate").startswith("November 26")
    assert v("rearCamera.videoRecording") == "8K @30 fps, UHD @30/60 fps"            # lines joined
    # camera lens tables
    assert v("rearCamera.rearCameraResolution") == "50" and v("rearCamera.rearCameraSetup") == "Triple"
    assert v("rearCamera.cameraResolutionSecondary") == "50"
    assert v("rearCamera.ultraWideAngleCamera") == "50 MP, f/2.0, Ultra-Wide Angle"
    assert v("rearCamera.telephotoCameraResolution") == "64 MP"
    assert v("rearCamera.rearCameraSensor") == "Sony LYT 828"
    assert v("frontCamera.frontCameraResolution") == "32" and v("frontCamera.frontCameraSetup") == "Single"
    # front "Flash" lands in frontCamera, not rearCamera
    assert v("frontCamera.frontCameraFlash") == "No" and v("rearCamera.rearCameraFlash") == "Yes, LED Flash"
    # derived
    assert v("keySpecs.battery") == "7500" and v("keySpecs.display") == "6.59"
    assert v("keySpecs.rearCamera") == "50" and v("keySpecs.frontCamera") == "32"
    assert v("keySpecs.processor") == "MediaTek Dimensity 9600M"
    assert v("network.sim1") == "5" and v("network.sim2") == "5" and u("network.sim1") == "G"
    assert v("sensors.lightSensor") == v("sensors.gyroscope") == v("sensors.proximitySensor") == "Yes"
    # extras / unmapped
    assert res.extras == []                                   # AnTuTu now has a CMS key
    assert res.specs["performance"]["antutuScore"]["value"] == "3900000"
    assert [u["label"] for u in res.unmapped] == ["Satellite Messaging"]
    assert res.problems == []
    assert spec(res, "keySpecs.meta") is None                                      # fill: false


# --- mocked AI ----------------------------------------------------------------
def completion(content):
    return {"id": "c1", "object": "chat.completion", "created": 0, "model": "m",
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": content}}]}


def fake_ai(script):
    """script: list of (host, status, content) consumed in order per host."""
    calls = []

    def handler(req: httpx.Request):
        body = json.loads(req.content)
        calls.append((req.url.host, body))
        for i, (host, status, content) in enumerate(script):
            if host == req.url.host:
                script.pop(i)
                if status != 200:
                    return httpx.Response(status, json={"error": {"message": "nope"}})
                return httpx.Response(200, json=completion(content))
        raise AssertionError("unexpected AI call")

    providers = [Provider("https://gemini.test/v1", "gemini-x", "k1"),
                 Provider("https://openai.test/v1", "gpt-x", "k2")]
    client = AIClient(providers, http_client=httpx.Client(transport=httpx.MockTransport(handler)),
                      sleep=lambda s: None, delay=0, retries=1)
    return client, calls


GOOD = json.dumps({"specs": {
    "network": {"nfc": "Yes, two-way satellite messaging"},     # questionable but allowed text
    "battery": {"batteryCapacity": "9999"},                     # already filled -> ignored
    "display": {"brightness": "6000 nits"},                     # number normalised
    "madeUp": {"fooKey": "x"}},                                 # unknown -> dropped
    "unplaced": ["Satellite Messaging"]})


def test_ai_fill_fallback_and_normalisation():
    client, calls = fake_ai([("gemini.test", 429, ""), ("gemini.test", 429, ""),
                             ("openai.test", 200, "```json\n" + GOOD + "\n```")])
    rule = RuleCleaner("mobile")
    res = rule.clean(RAW_91)
    label = ai_fill(res, rule, client, product="vivo X500")
    assert label == "gpt-x@openai.test"
    assert [c[0] for c in calls] == ["gemini.test", "gemini.test", "openai.test"]
    body = calls[-1][1]
    assert body["model"] == "gpt-x" and body["response_format"] == {"type": "json_object"}
    sent = json.loads(body["messages"][1]["content"])
    assert sent["rows_to_place"][0]["label"] == "Satellite Messaging"
    assert "batteryCapacity" not in sent["empty_keys_schema"].get("battery", {})   # only empty keys
    assert res.specs["battery"]["batteryCapacity"]["value"] == "7500"              # rules win
    assert res.specs["display"]["brightness"] == {"value": "6000", "unit": "nits"}
    assert any("madeUp.fooKey" in p for p in res.problems)
    assert [e["label"] for e in res.extras] == ["Satellite Messaging"]
    assert res.unmapped == []


def test_ai_all_fail():
    client, _ = fake_ai([("gemini.test", 401, ""), ("openai.test", 200, "not json at all")])
    rule = RuleCleaner("mobile")
    res = rule.clean(RAW_91)
    with pytest.raises(AIUnavailable):
        ai_fill(res, rule, client, product="vivo X500")


def test_parse_json_variants():
    assert parse_json('```json\n{"a": 1}\n```') == {"a": 1}
    assert parse_json('Sure! {"a": 2} hope that helps') == {"a": 2}
    with pytest.raises(ValueError):
        parse_json("[1, 2]")


def test_no_provider_configured(monkeypatch):
    with pytest.raises(AIUnavailable):
        AIClient([])


# --- pipeline stage -------------------------------------------------------------
@pytest.fixture
def eng(tmp_path):
    e = db.get_engine(f"sqlite:///{tmp_path / 't.db'}")
    db.init_db(e)
    rid, _ = db.upsert_discovered(category="mobile", source="t", brand="vivo", model_name="vivo X500", engine=e)
    db.set_status(rid, db.RAW, raw_data=RAW_91, engine=e)
    return e


def test_clean_stage_with_ai(eng):
    client, _ = fake_ai([("gemini.test", 200, GOOD)])
    rep = pipeline.clean("mobile", ai=client, engine=eng, ai_mode="always")
    assert rep.counts == {"clean": 1} and rep.ai_calls == 1
    row = db.list_by_status("mobile", [db.CLEAN], engine=eng)[0]
    assert row["ai_provider"] == "rules+gemini-x@gemini.test" and row["error_message"] is None
    cd = row["clean_data"]
    assert cd["specs"]["keySpecs"]["battery"] == {"value": 7500, "unit": "mAh"}   # real number
    assert cd["launch_price"] == 119999 and cd["images"] == ["https://img/x500-1.jpg"]


def test_clean_stage_ai_down_keeps_raw(eng):
    client, _ = fake_ai([("gemini.test", 503, ""), ("gemini.test", 503, ""),
                         ("openai.test", 500, ""), ("openai.test", 500, "")])
    rep = pipeline.clean("mobile", ai=client, engine=eng, ai_mode="always")
    assert rep.counts == {"ai_failed": 1}
    row = db.list_by_status("mobile", [db.RAW], engine=eng)[0]
    assert row["error_message"].startswith("ai: all AI providers failed")


def test_clean_stage_without_ai(eng):
    rep = pipeline.clean("mobile", engine=eng, use_ai=False)
    assert rep.counts == {"clean": 1}
    row = db.list_by_status("mobile", [db.CLEAN], engine=eng)[0]
    assert row["ai_provider"] == "rules" and row["error_message"] is None   # no note
    assert "Satellite Messaging" in [e["label"] for e in row["clean_data"]["extras"]]


def test_clean_stage_fallback_skips_ai_on_normal_pages(eng):
    """Default (config spec_ai.mode: fallback): a normal page is cleaned by scripts only;
    leftovers go to extras and the AI is never called."""
    client, calls = fake_ai([("gemini.test", 200, GOOD)])
    rep = pipeline.clean("mobile", ai=client, engine=eng)
    assert rep.counts == {"clean": 1} and rep.ai_calls == 0 and calls == []
    row = db.list_by_status("mobile", [db.CLEAN], engine=eng)[0]
    assert row["ai_provider"] == "rules" and row["error_message"] is None
    assert "Satellite Messaging" in [e["label"] for e in row["clean_data"]["extras"]]


def test_finalize_numbers_and_units():
    from core.cleaner import CleanResult, RuleCleaner
    rc = RuleCleaner("mobile")
    res = CleanResult()
    res.specs = {"display": {"screenSize": {"value": "6.78", "unit": "inch"},
                             "brightness": {"value": "2000", "unit": "nits"}},
                 "performance": {"fabrication": {"value": "2 nm", "unit": ""},
                                 "architecture": {"value": "64 bit", "unit": ""},
                                 "chipset": {"value": "Snapdragon 8 Elite", "unit": ""}}}
    rc.finalize(res)
    assert res.specs["display"]["screenSize"] == {"value": 6.78, "unit": "inch"}
    assert res.specs["display"]["brightness"] == {"value": 2000, "unit": "nits"}
    assert res.specs["performance"]["fabrication"] == {"value": 2, "unit": "nm"}
    assert res.specs["performance"]["architecture"] == {"value": 64, "unit": "bit"}
    assert res.specs["performance"]["chipset"] == {"value": "Snapdragon 8 Elite", "unit": ""}


def test_single_camera_and_mb_sizes():
    from core.cleaner import RuleCleaner, parse_lenses
    assert parse_lenses("Primary: 13 MP")[0]["mp"] == "13 MP"
    raw = {"source": "91mobiles", "sections": [
        {"title": "Rear Camera", "rows": [{"label": "Resolution", "value": "Primary: 0.3 MP"}]},
        {"title": "Performance", "rows": [{"label": "RAM", "value": "512 MB"}]},
        {"title": "Storage", "rows": [{"label": "Internal Storage", "value": "50 MB"}]},
    ]}
    c = RuleCleaner("mobile"); res = c.clean(raw); c.finalize(res)
    assert res.specs["rearCamera"]["rearCameraResolution"] == {"value": 0.3, "unit": "MP"}
    assert res.specs["keySpecs"]["ram"] == {"value": 512, "unit": "MB"}
    assert res.specs["storage"]["internalMemory"] == {"value": 50, "unit": "MB"}


def test_new_cms_keys_from_former_extras():
    """Rows that used to be extras now map to the keys added to the CMS on 2026-12-17."""
    from core.cleaner import RuleCleaner
    raw = {"source": "91mobiles", "sections": [
        {"title": "Performance", "rows": [{"label": "AnTuTu Score", "value": "1,166,097"},
                                          {"label": "Cooling Technology", "value": "Vapor Chamber Cooling"}]},
        {"title": "Display", "rows": [{"label": "Touch Sampling Rate", "value": "300 Hz"},
                                      {"label": "PWM Dimming", "value": "3840 Hz"},
                                      {"label": "HBM Brightness", "value": "2100 nits"},
                                      {"label": "Screen to Body Ratio (claimed by the brand)", "value": "93.0 %"}]},
        {"title": "Battery", "rows": [{"label": "Battery Life (PC Mark)", "value": "16h 09m"},
                                      {"label": "Charging Time (20% to 100%)", "value": "2h 23m 53s"},
                                      {"label": "Reverse Charging", "value": "Yes, 27W Reverse Charging"}]},
    ]}
    c = RuleCleaner("mobile"); res = c.clean(raw); c.finalize(res)
    s = res.specs
    assert s["performance"]["antutuScore"] == {"value": 1166097, "unit": ""}
    assert s["performance"]["coolingTechnology"]["value"] == "Vapor Chamber Cooling"
    assert s["display"]["touchSamplingRate"] == {"value": 300, "unit": "Hz"}
    assert s["display"]["pwmDimming"] == {"value": 3840, "unit": "Hz"}
    assert s["display"]["hbmBrightness"] == {"value": 2100, "unit": "nits"}
    assert s["display"]["screenToBodyRatioClaimedByTheBrand"] == {"value": 93, "unit": "percent"}
    assert s["battery"]["batteryLifePcMark"] == {"value": 16.15, "unit": "hours"}
    assert s["battery"]["chargingTime"] == {"value": 144, "unit": "minutes"}
    assert s["battery"]["reverseCharging"]["value"] == "Yes, 27W Reverse Charging"
    assert res.extras == [] and res.unmapped == []


def test_special_features_key():
    from core.cleaner import RuleCleaner
    raw = {"source": "91mobiles", "sections": [
        {"title": "Multimedia", "rows": [{"label": "Special Features", "value": "Torch Light, Auto Call Recording"}]}]}
    c = RuleCleaner("mobile"); res = c.clean(raw); c.finalize(res)
    assert res.specs["multimedia"]["specialFeatures"]["value"] == "Torch Light, Auto Call Recording"
    assert res.extras == []
