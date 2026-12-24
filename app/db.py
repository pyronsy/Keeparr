"""SQLite persistence: settings, scanned files, action log."""
import json
import os
import sqlite3
import threading
import time

from .rules import DEFAULT_CRITERIA

DEFAULT_SETTINGS = {
    "sonarr_url": "",
    "sonarr_api_key": "",
    "scan_mode": "sonarr",          # sonarr | ffprobe | auto
    "path_mappings": [],            # [{"sonarr": "/tv", "local": "/media/tv"}]
    "criteria": DEFAULT_CRITERIA,
    "action_unmonitor": True,       # unmonitor episodes whose file meets criteria
    "action_remonitor": True,       # re-monitor files Keeparr unmonitored that no longer pass
    "series_tag": "",               # tag series where every file passes ("" = off)
    "series_profile_id": 0,         # switch fully-passing series to this quality profile (0 = off)
    "auto_apply": False,            # apply actions automatically after scans/webhooks
    "scan_interval_hours": 0,       # scheduled full scan (0 = off)
    "webhook_token": "",
    "excluded_series": [],          # series ids to ignore
    "anime_tags": ["anime"],        # Sonarr tag labels that also mean "anime"
    "undubbed_series": [],          # anime series ids never made with a dub: audio rules skipped
    "undubbed_require_subs": False, # keep subtitle rules for undubbed series
    # ---- download-folder check (never deletes on its own)
    "download_folders": [],         # paths inside the container, e.g. /downloads/tv
    "download_check_criteria": True,    # must meet the minimum requirements above
    "download_check_regression": True,  # must not be worse than the library copy
    "download_regression": {"audio": True, "subtitles": True, "resolution": True},
    "download_regression_scope": "key",  # key = English + native language | criteria = languages in the rules
    "download_min_age_minutes": 5,  # ignore files modified more recently than this
    "download_remove_empty_folders": True,
    "download_scheduled": True,     # include in scheduled scans
    "download_quality_mode": "info",  # info = show quality/CF comparison only; decide = also use it to mark
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY,           -- Sonarr episodeFileId
    series_id INTEGER, series_title TEXT, season INTEGER, episode_label TEXT,
    episode_ids TEXT, monitored INTEGER, path TEXT, size INTEGER,
    quality TEXT, original_language TEXT, series_type TEXT, sonarr TEXT,
    meta TEXT, source TEXT, sig TEXT, scan_error TEXT, scanned_at REAL,
    passed INTEGER, reasons TEXT, keeparr_unmonitored INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS files_series ON files(series_id);
CREATE TABLE IF NOT EXISTS downloads (
    path TEXT PRIMARY KEY, root TEXT, rel TEXT, size INTEGER, sig TEXT, meta TEXT,
    matched INTEGER, series_id INTEGER, series_title TEXT, episode_label TEXT,
    library TEXT, verdict TEXT, reasons TEXT, notes TEXT, error TEXT, dismissed INTEGER DEFAULT 0, scanned_at REAL,
    extra TEXT
);
CREATE TABLE IF NOT EXISTS actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, kind TEXT,
    file_id INTEGER, series_id INTEGER, label TEXT, payload TEXT, undone INTEGER DEFAULT 0
);
"""


class DB:
    def __init__(self, path):
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        with self.lock:
            self.conn.executescript(SCHEMA)
            cols = {r[1] for r in self.conn.execute("PRAGMA table_info(downloads)")}
            if "notes" not in cols:   # upgrade databases from earlier versions
                self.conn.execute("ALTER TABLE downloads ADD COLUMN notes TEXT")
            fcols = {r[1] for r in self.conn.execute("PRAGMA table_info(files)")}
            if "series_type" not in fcols:
                self.conn.execute("ALTER TABLE files ADD COLUMN series_type TEXT")
            if "sonarr" not in fcols:      # quality / custom formats / cutoff status from Sonarr
                self.conn.execute("ALTER TABLE files ADD COLUMN sonarr TEXT")
            if "extra" not in cols:        # downloads: parsed quality, custom formats, episode ids
                self.conn.execute("ALTER TABLE downloads ADD COLUMN extra TEXT")
            self.conn.commit()

    # ---------------------------------------------------------- settings
    def get_settings(self):
        with self.lock:
            rows = self.conn.execute("SELECT k, v FROM settings").fetchall()
        s = json.loads(json.dumps(DEFAULT_SETTINGS))
        for r in rows:
            s[r["k"]] = json.loads(r["v"])
        s["criteria"] = {**DEFAULT_CRITERIA, **(s.get("criteria") or {})}
        if s.get("download_regression_scope") not in ("key", "criteria"):
            s["download_regression_scope"] = "key"   # older "all" setting
        return s

    def save_settings(self, updates):
        allowed = set(DEFAULT_SETTINGS)
        with self.lock:
            for k, v in updates.items():
                if k in allowed:
                    self.conn.execute("INSERT OR REPLACE INTO settings (k, v) VALUES (?, ?)",
                                      (k, json.dumps(v)))
            self.conn.commit()
        return self.get_settings()

    # ------------------------------------------------------------- files
    def get_file(self, file_id):
        with self.lock:
            r = self.conn.execute("SELECT * FROM files WHERE id=?", (file_id,)).fetchone()
        return self._row(r) if r else None

    def files_for_series(self, series_id):
        with self.lock:
            rows = self.conn.execute("SELECT * FROM files WHERE series_id=?", (series_id,)).fetchall()
        return [self._row(r) for r in rows]

    def all_files(self):
        with self.lock:
            rows = self.conn.execute(
                "SELECT * FROM files ORDER BY series_title COLLATE NOCASE, season, episode_label").fetchall()
        return [self._row(r) for r in rows]

    def upsert_file(self, f):
        with self.lock:
            prev = self.conn.execute("SELECT keeparr_unmonitored FROM files WHERE id=?", (f["id"],)).fetchone()
            ku = prev["keeparr_unmonitored"] if prev else 0
            self.conn.execute(
                """INSERT OR REPLACE INTO files (id, series_id, series_title, season, episode_label,
                   episode_ids, monitored, path, size, quality, original_language, meta, source, sig,
                   scan_error, scanned_at, passed, reasons, keeparr_unmonitored, series_type, sonarr)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (f["id"], f["series_id"], f["series_title"], f["season"], f["episode_label"],
                 json.dumps(f["episode_ids"]), int(f["monitored"]), f["path"], f["size"],
                 f["quality"], f["original_language"], json.dumps(f["meta"]), f["source"], f["sig"],
                 f["scan_error"], time.time(), int(f["passed"]), json.dumps(f["reasons"]), ku,
                 f.get("series_type"), json.dumps(f.get("sonarr") or {})))
            self.conn.commit()

    def update_series_info(self, series_id, title, series_type):
        with self.lock:
            cur = self.conn.execute("UPDATE files SET series_title=?, series_type=? WHERE series_id=?",
                                    (title, series_type, series_id))
            self.conn.commit()
            return cur.rowcount

    def update_eval(self, file_id, passed, reasons):
        with self.lock:
            self.conn.execute("UPDATE files SET passed=?, reasons=? WHERE id=?",
                              (int(passed), json.dumps(reasons), file_id))
            self.conn.commit()

    def set_monitor_state(self, file_id, monitored, by_keeparr=None):
        with self.lock:
            if by_keeparr is None:
                self.conn.execute("UPDATE files SET monitored=? WHERE id=?", (int(monitored), file_id))
            else:
                self.conn.execute("UPDATE files SET monitored=?, keeparr_unmonitored=? WHERE id=?",
                                  (int(monitored), int(by_keeparr), file_id))
            self.conn.commit()

    def prune_series(self, series_id, keep_ids):
        with self.lock:
            rows = self.conn.execute("SELECT id FROM files WHERE series_id=?", (series_id,)).fetchall()
            gone = [r["id"] for r in rows if r["id"] not in keep_ids]
            for i in gone:
                self.conn.execute("DELETE FROM files WHERE id=?", (i,))
            self.conn.commit()
        return gone

    def prune_missing_series(self, keep_series_ids):
        with self.lock:
            rows = self.conn.execute("SELECT DISTINCT series_id FROM files").fetchall()
            for r in rows:
                if r["series_id"] not in keep_series_ids:
                    self.conn.execute("DELETE FROM files WHERE series_id=?", (r["series_id"],))
            self.conn.commit()

    @staticmethod
    def _row(r):
        d = dict(r)
        for k in ("episode_ids", "meta", "reasons"):
            d[k] = json.loads(d[k]) if d[k] else ([] if k != "meta" else {})
        d["sonarr"] = json.loads(d["sonarr"]) if d.get("sonarr") else {}
        d["monitored"] = bool(d["monitored"])
        d["passed"] = bool(d["passed"])
        d["keeparr_unmonitored"] = bool(d["keeparr_unmonitored"])
        return d

    # --------------------------------------------------------- downloads
    def get_download(self, path):
        with self.lock:
            r = self.conn.execute("SELECT * FROM downloads WHERE path=?", (path,)).fetchone()
        return self._dl(r) if r else None

    def all_downloads(self):
        with self.lock:
            rows = self.conn.execute("SELECT * FROM downloads ORDER BY rel COLLATE NOCASE").fetchall()
        return [self._dl(r) for r in rows]

    def upsert_download(self, d):
        with self.lock:
            self.conn.execute(
                """INSERT OR REPLACE INTO downloads (path, root, rel, size, sig, meta, matched, series_id,
                   series_title, episode_label, library, verdict, reasons, notes, error, dismissed, scanned_at, extra)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (d["path"], d["root"], d["rel"], d["size"], d["sig"], json.dumps(d.get("meta") or {}),
                 int(bool(d.get("matched"))), d.get("series_id"), d.get("series_title"),
                 d.get("episode_label"), json.dumps(d.get("library") or []), d["verdict"],
                 json.dumps(d.get("reasons") or []), json.dumps(d.get("notes") or []), d.get("error"), int(bool(d.get("dismissed"))), time.time(),
                 json.dumps(d.get("extra") or {})))
            self.conn.commit()

    def set_dismissed(self, path, dismissed):
        with self.lock:
            self.conn.execute("UPDATE downloads SET dismissed=? WHERE path=?", (int(dismissed), path))
            self.conn.commit()

    def delete_download(self, path):
        with self.lock:
            self.conn.execute("DELETE FROM downloads WHERE path=?", (path,))
            self.conn.commit()

    def prune_downloads(self, keep_paths):
        with self.lock:
            for r in self.conn.execute("SELECT path FROM downloads").fetchall():
                if r["path"] not in keep_paths:
                    self.conn.execute("DELETE FROM downloads WHERE path=?", (r["path"],))
            self.conn.commit()

    @staticmethod
    def _dl(r):
        d = dict(r)
        for k, default in (("meta", {}), ("library", []), ("reasons", []), ("notes", []), ("extra", {})):
            d[k] = json.loads(d[k]) if d[k] else default
        d["matched"] = bool(d["matched"])
        d["dismissed"] = bool(d["dismissed"])
        return d

    # ----------------------------------------------------------- actions
    def log_action(self, kind, label, file_id=None, series_id=None, payload=None):
        with self.lock:
            cur = self.conn.execute(
                "INSERT INTO actions (ts, kind, file_id, series_id, label, payload) VALUES (?,?,?,?,?,?)",
                (time.time(), kind, file_id, series_id, label, json.dumps(payload or {})))
            self.conn.commit()
            return cur.lastrowid

    def actions(self, limit=500):
        with self.lock:
            rows = self.conn.execute("SELECT * FROM actions ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["payload"] = json.loads(d["payload"] or "{}")
            d["undone"] = bool(d["undone"])
            out.append(d)
        return out

    def get_action(self, action_id):
        with self.lock:
            r = self.conn.execute("SELECT * FROM actions WHERE id=?", (action_id,)).fetchone()
        if not r:
            return None
        d = dict(r)
        d["payload"] = json.loads(d["payload"] or "{}")
        return d

    def mark_undone(self, action_id):
        with self.lock:
            self.conn.execute("UPDATE actions SET undone=1 WHERE id=?", (action_id,))
            self.conn.commit()
