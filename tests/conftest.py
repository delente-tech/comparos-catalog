"""Tests never talk to a real API: .env may hold the UAT URL and token, so blank them."""
import dataclasses

import pytest


@pytest.fixture(autouse=True)
def _no_real_api(monkeypatch):
    import core.cms
    import core.config
    import core.publisher
    blank = dataclasses.replace(core.config.settings, api_base_url="", api_token="")
    for mod in (core.config, core.cms, core.publisher):
        monkeypatch.setattr(mod, "settings", blank)
    for k in ("API_BASE_URL", "API_TOKEN", "IMAGEKIT_GALLERY_URL", "IMAGEKIT_GALLERY_TOKEN"):
        monkeypatch.delenv(k, raising=False)
