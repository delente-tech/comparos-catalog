"""Remembers which files were already uploaded to which gallery, so nothing is uploaded twice.

Keyed by (gallery key, sha256 of the file bytes): the same photo reused by another product,
or a retried run, gets the existing gallery id back. A small SQLite file by default
(IMAGEKIT_STORE, default ./imagekit.db); ":memory:" for tests.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional


@dataclass(frozen=True)
class StoredUpload:
    gallery_id: str
    url: str
    filename: str
    alt: str
    annotations: dict


class UploadStore:
    def __init__(self, path: Optional[str] = None) -> None:
        self.path = path or os.getenv("IMAGEKIT_STORE", "").strip() or "imagekit.db"
        self._lock = threading.Lock()
        self._db = sqlite3.connect(self.path, check_same_thread=False)
        self._db.execute("""CREATE TABLE IF NOT EXISTS uploads (
            gallery TEXT NOT NULL, sha256 TEXT NOT NULL, gallery_id TEXT NOT NULL,
            url TEXT, filename TEXT, alt TEXT, annotations TEXT, created_at TEXT,
            PRIMARY KEY (gallery, sha256))""")
        self._db.commit()

    def get(self, gallery: str, sha256: str) -> Optional[StoredUpload]:
        row = self._db.execute(
            "SELECT gallery_id, url, filename, alt, annotations FROM uploads "
            "WHERE gallery = ? AND sha256 = ?", (gallery, sha256)).fetchone()
        if not row:
            return None
        return StoredUpload(row[0], row[1] or "", row[2] or "", row[3] or "",
                            json.loads(row[4] or "{}"))

    def put(self, gallery: str, sha256: str, gallery_id: str, url: str, filename: str,
            alt: str) -> None:
        with self._lock:
            self._db.execute(
                "INSERT OR REPLACE INTO uploads VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (gallery, sha256, gallery_id, url, filename, alt, "{}",
                 datetime.now(timezone.utc).isoformat()))
            self._db.commit()

    def set_annotations(self, gallery: str, sha256: str, annotations: dict) -> None:
        with self._lock:
            self._db.execute("UPDATE uploads SET annotations = ? WHERE gallery = ? AND sha256 = ?",
                             (json.dumps(annotations, sort_keys=True), gallery, sha256))
            self._db.commit()

    def close(self) -> None:
        self._db.close()
