"""Dashboard pages per category (/mobiles) and their JSON."""
import http.client
import json
import threading
from http.server import ThreadingHTTPServer

import pytest

from core import db
from jobs import dashboard


@pytest.fixture
def server(tmp_path, monkeypatch):
    eng = db.get_engine(f"sqlite:///{tmp_path / 't.db'}")
    db.init_db(eng)
    real = db.get_engine
    monkeypatch.setattr(db, "get_engine", lambda url=None, **k: eng if url is None else real(url, **k))
    db.upsert_discovered(category="mobile", source="91mobiles_latest", brand="oneplus",
                         model_name="OnePlus 16", launch_status="launched",
                         source_url="https://www.91mobiles.com/oneplus-16-price-in-india")
    srv = ThreadingHTTPServer(("127.0.0.1", 0), dashboard.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1]
    srv.shutdown()


def get(port, path):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    c.request("GET", path)
    r = c.getresponse()
    return r.status, dict(r.getheaders()), r.read()


def test_category_pages_from_config():
    assert {"name": "mobile", "path": "mobiles", "title": "Mobiles"} in dashboard.category_pages()


def test_routes(server):
    code, headers, _ = get(server, "/")
    assert code == 302 and headers["Location"] == "/mobiles"      # only one category today
    for path in ("/mobiles", "/mobiles/"):
        code, headers, body = get(server, path)
        assert code == 200 and headers["Content-Type"].startswith("text/html")
        assert b"Waiting for an editor" in body
    assert get(server, "/tvs")[0] == 404
    code, _, body = get(server, "/api/categories")
    assert json.loads(body) == [{"name": "mobile", "path": "mobiles", "title": "Mobiles"}]


def test_summary_for_one_category(server):
    code, _, body = get(server, "/api/summary?category=mobile")
    d = json.loads(body)
    assert code == 200 and [c["name"] for c in d["categories"]] == ["mobile"]
    assert d["categories"][0]["counts"] == {"discovered": 1}
    assert json.loads(get(server, "/api/summary?category=tv")[2])["categories"] == []
    code, _, body = get(server, "/api/products?category=mobile")
    assert [p["model_name"] for p in json.loads(body)] == ["OnePlus 16"]


def test_home_lists_categories_when_several(server, monkeypatch):
    monkeypatch.setattr(dashboard, "category_pages", lambda: [
        {"name": "mobile", "path": "mobiles", "title": "Mobiles"},
        {"name": "tv", "path": "tvs", "title": "TVs"}])
    code, _, body = get(server, "/")
    assert code == 200 and b'href="/mobiles"' in body and b'href="/tvs"' in body
    assert get(server, "/tvs")[0] == 200


def test_start_in_background_serves_and_reports_busy_port():
    import socket, urllib.request
    from jobs import dashboard
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    url, started = dashboard.start_in_background(port=port)
    assert started and url.startswith(f"http://127.0.0.1:{port}/")
    assert urllib.request.urlopen(url, timeout=5).status == 200
    url2, started2 = dashboard.start_in_background(port=port)      # port now busy
    assert not started2 and url2 == url
