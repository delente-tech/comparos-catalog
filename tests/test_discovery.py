from datetime import date

import httpx
import pytest

from core import db, pipeline
from core.fetcher import Fetcher, FetchError, SourceBlocked
from sources.listing_page import BrandResolver, parse, parse_launch_date

BRANDS = BrandResolver({"Samsung": ["galaxy"], "OnePlus": ["one plus"], "Xiaomi": ["mi"],
                        "Redmi": [], "Apple": ["iphone"]})

HTML = """
<ul>
 <li class="card"><a class="t" href="/p/s26u">Samsung Galaxy S26 Ultra</a>
     <span class="d">Expected launch: 25th Jan 2027</span><b>Coming soon</b></li>
 <li class="card"><a class="t" href="/p/op15s">One Plus 15s 5G</a><span class="d">Dec 2026</span>
     <b>Launched</b></li>
 <li class="card"><a class="t" href="/p/x">Zorblax Z1</a></li>
 <li class="card"><a class="t" href="/p/s26u">Samsung Galaxy S26 Ultra</a></li>
 <li class="card"><a class="t" href="/p/r15">Redmi Note 15 Pro+</a></li>
</ul>"""

SRC = {"name": "test", "url": "https://example.test/upcoming", "launch_status": "upcoming",
       "selectors": {"item": "li.card", "name": "a.t", "link": "a.t", "launch_date": ".d",
                     "status": "b"},
       "status_map": {"coming soon": "upcoming", "launched": "launched"}}


def test_parse_listing():
    items, warns = parse(HTML, SRC, BRANDS)
    assert [(i.brand, i.model_name) for i in items] == [
        ("Samsung", "Samsung Galaxy S26 Ultra"), ("OnePlus", "One Plus 15s 5G"),
        ("Redmi", "Redmi Note 15 Pro+")]
    assert items[0].launch_date == date(2027, 1, 25) and items[0].launch_status == "upcoming"
    assert items[0].source_url == "https://example.test/p/s26u"
    assert items[1].launch_date == date(2026, 12, 1) and items[1].launch_status == "launched"
    assert items[2].launch_status == "upcoming"  # page default
    assert warns == ["unknown brand for 'Zorblax Z1'; add it to brands.yaml"]


@pytest.mark.parametrize("text,expected", [
    ("Launch date: 20 December 2026", date(2026, 12, 20)),
    ("Dec 20, 2026", date(2026, 12, 20)),
    ("2026-12-20", date(2026, 12, 20)),
    ("Expected: March 2027", date(2027, 3, 1)),
    ("Rumoured", None), ("", None), ("31 Feb 2027", None),
])
def test_parse_launch_date(text, expected):
    assert parse_launch_date(text) == expected


def make_fetcher(handler, **kw):
    return Fetcher(transport=httpx.MockTransport(handler), sleep=lambda s: None, delay=0, **kw)


CF = '<html><head><title>Just a moment...</title></head><script src="https://challenges.cloudflare.com/x"></script></html>'


def test_cloudflare_challenge_is_blocked_not_retried():
    calls = []

    def h(req):
        calls.append(req.url.path)
        return httpx.Response(404) if req.url.path == "/robots.txt" else httpx.Response(403, text=CF)
    with make_fetcher(h) as f, pytest.raises(SourceBlocked):
        f.get_text("https://example.test/list")
    assert calls == ["/robots.txt", "/list"]


def test_robots_disallow_and_user_agent():
    seen_ua = []

    def h(req):
        seen_ua.append(req.headers["user-agent"])
        if req.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /private/\n")
        return httpx.Response(200, text="ok")
    with make_fetcher(h, user_agent="TestBot/1") as f:
        assert f.get_text("https://example.test/public") == "ok"
        with pytest.raises(SourceBlocked):
            f.get_text("https://example.test/private/x")
    assert set(seen_ua) == {"TestBot/1"}


def test_retries_5xx_then_gives_up():
    n = {"list": 0}

    def h(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        n["list"] += 1
        return httpx.Response(502)
    with make_fetcher(h, retries=2) as f, pytest.raises(FetchError):
        f.get_text("https://example.test/list")
    assert n["list"] == 3


def test_discover_end_to_end(tmp_path, monkeypatch):
    eng = db.get_engine(f"sqlite:///{tmp_path / 't.db'}")
    db.init_db(eng)
    monkeypatch.setattr(pipeline, "load_yaml", lambda cat, name: {
        "sources.yaml": {"sources": [SRC, {**SRC, "name": "blocked", "url": "https://cf.test/x"},
                                     {**SRC, "name": "off", "enabled": False}]},
        "brands.yaml": {"brands": {"Samsung": ["galaxy"], "OnePlus": ["one plus"], "Redmi": []}},
    }[name])

    def h(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        if req.url.host == "cf.test":
            return httpx.Response(403, text=CF)
        return httpx.Response(200, text=HTML)

    with make_fetcher(h) as f:
        rep = pipeline.discover("mobile", fetcher=f, engine=eng)
        assert [(s.name, s.found, s.new, s.blocked) for s in rep.sources] == [
            ("test", 3, 3, False), ("blocked", 0, 0, True)]
        assert rep.alerts[0].startswith("blocked: BLOCKED")
        # second run: nothing new
        rep2 = pipeline.discover("mobile", fetcher=f, engine=eng, only="test")
        assert rep2.sources[0].new == 0
    assert db.status_counts("mobile", engine=eng) == {"discovered": 3}
