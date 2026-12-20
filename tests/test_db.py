from datetime import date

import pytest

from core import db
from core.normalize import normalize_model


@pytest.fixture
def engine(tmp_path):
    eng = db.get_engine(f"sqlite:///{tmp_path / 't.db'}")
    db.init_db(eng)
    return eng


def test_insert_then_dedupe(engine):
    rid, created = db.upsert_discovered(category="mobile", source="91mobiles_upcoming",
                                        brand="Samsung", model_name="Samsung Galaxy S26 Ultra 5G",
                                        launch_status="upcoming", engine=engine)
    assert created
    # Same phone, different spelling/variant -> same row, launch info refreshed
    rid2, created2 = db.upsert_discovered(category="mobile", source="91mobiles_latest",
                                          brand="samsung", model_name="Galaxy S26 Ultra (12GB RAM + 256GB)",
                                          launch_status="launched", launch_date=date(2027, 2, 1),
                                          engine=engine)
    assert (rid2, created2) == (rid, False)
    row = db.get(rid, engine=engine)
    assert row["launch_status"] == "launched"
    assert row["launch_date"] == date(2027, 2, 1)
    assert row["status"] == db.DISCOVERED


def test_status_updates(engine):
    rid, _ = db.upsert_discovered(category="mobile", source="x", brand="OnePlus",
                                  model_name="OnePlus 15", engine=engine)
    db.set_status(rid, db.RAW, raw_data={"Battery": "6000 mAh"}, engine=engine)
    db.set_status(rid, db.CLEAN, clean_data={"battery": {"capacity": 6000}},
                  ai_provider="gemini/gemini-2.5-flash", engine=engine)
    db.mark_failed(rid, "image 404", engine=engine)
    row = db.get(rid, engine=engine)
    assert row["status"] == db.FAILED and row["error_message"] == "image 404"
    assert row["raw_data"] == {"Battery": "6000 mAh"}
    assert db.status_counts("mobile", engine=engine) == {"failed": 1}
    assert [r["id"] for r in db.list_by_status("mobile", [db.FAILED], engine=engine)] == [rid]
    with pytest.raises(ValueError):
        db.set_status(rid, "bogus", engine=engine)
    with pytest.raises(KeyError):
        db.set_status(9999, db.RAW, engine=engine)


@pytest.mark.parametrize("raw,brand,expected", [
    ("Samsung Galaxy S26 Ultra 5G", "Samsung", "galaxy s26 ultra"),
    ("Redmi Note 14 Pro + 5G (8GB/256GB, Phantom Black)", "Xiaomi", "redmi note 14 pro+"),
    ("iPhone 17 Pro Max 256GB", "Apple", "iphone 17 pro max"),
    ("Galaxy S25 FE", "Samsung", "galaxy s25 fe"),
    ("Moto G85 8GB RAM 128GB Blue", "Motorola", "moto g85"),
    ("Pixel 10a", "Google", "pixel 10a"),
    ("Tecno Phantom V Fold 2 Karst Green", "Tecno", "phantom v fold 2 karst"),
    ("Nothing Phone (3)", "Nothing", "phone 3"),
    ("Nothing Phone (3a) Pro 5G", "Nothing", "phone 3a pro"),
])
def test_normalize(raw, brand, expected):
    assert normalize_model(raw, brand) == expected


def test_renormalize_after_rule_change(tmp_path):
    from sqlalchemy import update
    e = db.get_engine(f"sqlite:///{tmp_path / 'n.db'}")
    db.init_db(e)
    rid, _ = db.upsert_discovered(category="mobile", source="t", brand="Xiaomi",
                                  model_name="Xiaomi Redmi Note 17 4G", engine=e)
    with e.begin() as c:   # as saved under the old rule (4g dropped)
        c.execute(update(db.product_ingest).values(normalized_name="redmi note 17"))
    assert db.renormalize("mobile", engine=e, dry_run=True)["changed"]
    assert db.get(rid, engine=e)["normalized_name"] == "redmi note 17"
    out = db.renormalize("mobile", engine=e)
    assert out == {"changed": [("Xiaomi Redmi Note 17 4G", "redmi note 17", "redmi note 17 4g")], "collisions": []}
    # now the 5G version is a separate product
    _, created = db.upsert_discovered(category="mobile", source="t", brand="Xiaomi",
                                      model_name="Xiaomi Redmi Note 17 5G", engine=e)
    assert created
