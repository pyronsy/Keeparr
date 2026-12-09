"""Keeparr web server (stdlib only)."""
import json
import os
import secrets
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import downloads, scanner
from .db import DB
from .engine import Engine
from .rules import RES_TIERS, all_languages, series_kind
from .sonarr import SonarrError

VERSION = "0.1.0"
CONFIG_DIR = os.environ.get("KEEPARR_CONFIG", "/config")
PORT = int(os.environ.get("KEEPARR_PORT", "4949"))
STATIC = os.path.join(os.path.dirname(__file__), "static")


def log(msg):
    sys.stdout.write("[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    sys.stdout.flush()


db = DB(os.path.join(CONFIG_DIR, "keeparr.db"))
engine = Engine(db, log)
if not db.get_settings().get("webhook_token"):
    db.save_settings({"webhook_token": secrets.token_urlsafe(16)})


def scheduler():
    last = time.time()
    while True:
        time.sleep(60)
        try:
            hours = float(db.get_settings().get("scan_interval_hours") or 0)
            if hours > 0 and time.time() - last >= hours * 3600:
                last = time.time()
                if engine.start("scheduled-scan", engine.scheduled):
                    log("Scheduled scan started")
        except Exception as e:
            log("Scheduler error: %s" % e)


SHORTCUTS = ["/downloads", "/data", "/media", "/mnt", "/tv", "/anime", "/volume1"]
HIDDEN_ROOT = {"proc", "sys", "dev", "run", "boot", "etc", "bin", "sbin", "lib", "lib32", "lib64",
               "libx32", "usr", "var", "srv", "opt", "root", "tmp", "lost+found"}


def browse_local(path):
    """List sub-folders of a folder inside the Keeparr container."""
    path = os.path.realpath(path or "/")
    if not os.path.isdir(path):
        path = os.path.dirname(path) if os.path.isdir(os.path.dirname(path)) else "/"
    dirs, error = [], None
    try:
        with os.scandir(path) as it:
            for e in it:
                try:
                    if not e.is_dir() or e.name.startswith("."):
                        continue
                except OSError:
                    continue
                if path == "/" and (e.name in HIDDEN_ROOT or e.name.endswith(".usr-is-merged")):
                    continue  # system folders: still reachable by typing the path
                dirs.append({"name": e.name, "path": e.path})
    except OSError as e:
        error = e.strerror or str(e)
    dirs.sort(key=lambda d: d["name"].lower())
    return {"path": path, "parent": None if path == "/" else os.path.dirname(path), "dirs": dirs,
            "writable": os.access(path, os.W_OK), "error": error,
            "shortcuts": [s for s in SHORTCUTS if os.path.isdir(s)]}


def browse_sonarr(path):
    """List folders as Sonarr sees them (for the Sonarr side of path mappings)."""
    r = engine.client()._req("GET", "filesystem", {"path": path or "", "includeFiles": "false",
                                                    "allowFoldersWithoutTrailingSlashes": "true"})
    dirs = [{"name": d.get("name"), "path": d.get("path", "").rstrip("/\\") or d.get("path")}
            for d in (r or {}).get("directories", []) if not str(d.get("name", "")).startswith(".")]
    roots = []
    try:
        roots = sorted({f["path"].rstrip("/\\") for f in engine.client()._req("GET", "rootfolder") or []})
    except SonarrError:
        pass
    def trim(x):
        return x if not x or len(x) <= 3 else x.rstrip("/\\")   # keep "/", "C:\\"
    return {"path": trim(path or ""), "parent": trim((r or {}).get("parent")),
            "dirs": dirs, "writable": None, "error": None, "shortcuts": roots}


class Handler(BaseHTTPRequestHandler):
    server_version = "Keeparr/" + VERSION

    def log_message(self, fmt, *args):
        pass

    # ------------------------------------------------------------ helpers
    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return {}

    def _err(self, code, msg):
        self._send(code, {"error": msg})

    # -------------------------------------------------------------- GET
    def do_GET(self):
        u = urlparse(self.path)
        p = u.path.rstrip("/") or "/"
        try:
            if p in ("/", "/index.html"):
                with open(os.path.join(STATIC, "index.html"), "rb") as fh:
                    return self._send(200, fh.read(), "text/html; charset=utf-8")
            if p == "/api/settings":
                return self._send(200, db.get_settings())
            if p == "/api/meta":
                return self._send(200, {"version": VERSION, "languages": all_languages(),
                                        "resolutions": [r[0] for r in RES_TIERS],
                                        "ffprobe": scanner.ffprobe_available()})
            if p == "/api/status":
                return self._send(200, engine.status)
            if p == "/api/files":
                st = db.get_settings()
                return self._send(200, [engine.file_view(f, st) for f in db.all_files()])
            if p == "/api/browse":
                q = parse_qs(u.query)
                path = q.get("path", [""])[0]
                if q.get("source", ["local"])[0] == "sonarr":
                    return self._send(200, browse_sonarr(path))
                return self._send(200, browse_local(path))
            if p == "/api/downloads":
                return self._send(200, [engine.download_view(d) for d in db.all_downloads()])
            if p == "/api/actions":
                return self._send(200, db.actions())
            if p == "/api/plan":
                return self._send(200, engine.apply(dry_run=True))
            if p == "/api/sonarr/tags":
                return self._send(200, engine.client().tags())
            if p == "/api/sonarr/profiles":
                return self._send(200, engine.client().quality_profiles())
            if p == "/api/sonarr/series":
                c = engine.client()
                labels, st = c.tag_labels(), db.get_settings()
                return self._send(200, [{"id": s["id"], "title": s["title"], "seriesType": s.get("seriesType"),
                                         "kind": series_kind(s, labels, st)}
                                        for s in sorted(engine.client().series(), key=lambda s: s.get("sortTitle", ""))])
            return self._err(404, "Not found")
        except SonarrError as e:
            return self._err(502, str(e))
        except Exception as e:
            log("GET %s failed: %s" % (p, e))
            return self._err(500, str(e))

    # ------------------------------------------------------------- POST
    def do_POST(self):
        u = urlparse(self.path)
        p = u.path.rstrip("/")
        body = self._body()
        try:
            if p == "/api/settings":
                old = db.get_settings()
                s = db.save_settings(body)
                if s.get("sonarr_url") and (s["anime_tags"] != old.get("anime_tags") or not old.get("sonarr_url")):
                    try:
                        engine.sync_series()
                    except SonarrError as e:
                        log("Series sync failed: %s" % e)
                eval_keys = ["criteria", "undubbed_series", "undubbed_require_subs", "anime_tags"]
                changed = engine.reevaluate() if any(s[k] != old.get(k) for k in eval_keys) else 0
                dl_keys = [k for k in s if k.startswith("download_")] + eval_keys
                if downloads.roots(s) and any(s[k] != old.get(k) for k in dl_keys):
                    engine.start("downloads-scan", engine.scan_downloads)   # re-check, never deletes
                return self._send(200, {"settings": s, "reevaluated": changed})
            if p == "/api/test":
                s = db.get_settings()
                url = body.get("sonarr_url", s["sonarr_url"])
                key = body.get("sonarr_api_key", s["sonarr_api_key"])
                from .sonarr import Sonarr
                st = Sonarr(url, key, timeout=15).status()
                return self._send(200, {"ok": True, "version": st.get("version"), "appName": st.get("appName")})
            if p == "/api/undubbed":
                # Toggle one series from the Library tab; only anime series qualify.
                sid, on = int(body["series_id"]), bool(body.get("undubbed", True))
                kinds = engine.sync_series()          # check Sonarr live, not stale scan data
                if on and kinds.get(sid) != "anime":
                    return self._err(400, "Only series Sonarr marks as anime (Series Type or an anime tag) can be flagged Undubbed")
                ids = [i for i in db.get_settings()["undubbed_series"] if i != sid] + ([sid] if on else [])
                old = db.get_settings()
                s = db.save_settings({"undubbed_series": ids})
                changed = engine.reevaluate()
                if downloads.roots(s):
                    engine.start("downloads-scan", engine.scan_downloads)
                return self._send(200, {"settings": s, "reevaluated": changed})
            if p == "/api/scan":
                ids = body.get("series_ids")
                ok = engine.start("scan", engine.scan, ids)
                return self._send(202 if ok else 409, {"started": ok})
            if p == "/api/apply":
                if body.get("dry_run", True):
                    return self._send(200, engine.apply(True, file_ids=body.get("file_ids")))
                ok = engine.start("apply", engine.apply, False, None, body.get("file_ids"))
                return self._send(202 if ok else 409, {"started": ok})
            if p == "/api/downloads/scan":
                ok = engine.start("downloads-scan", engine.scan_downloads)
                return self._send(202 if ok else 409, {"started": ok})
            if p == "/api/downloads/dismiss":
                for path in body.get("paths", []):
                    db.set_dismissed(path, bool(body.get("dismissed", True)))
                return self._send(200, {"ok": True})
            if p == "/api/downloads/delete":
                # Only ever reached from the confirmation dialog in the UI.
                if body.get("confirm") != "DELETE":
                    return self._err(400, "Deletion must be confirmed")
                paths = body.get("paths") or []
                if not paths:
                    return self._err(400, "No files selected")
                return self._send(200, downloads.delete(db, db.get_settings(), paths, log))
            if p == "/api/undo":
                engine.undo(int(body["action_id"]))
                return self._send(200, {"ok": True})
            if p == "/api/webhook":
                return self._webhook(u, body)
            return self._err(404, "Not found")
        except SonarrError as e:
            return self._err(502, str(e))
        except (ValueError, KeyError) as e:
            return self._err(400, str(e))
        except Exception as e:
            log("POST %s failed: %s" % (p, e))
            return self._err(500, str(e))

    def _webhook(self, u, body):
        token = parse_qs(u.query).get("token", [""])[0]
        if token != db.get_settings().get("webhook_token"):
            return self._err(403, "Bad token")
        event = body.get("eventType", "")
        sid = (body.get("series") or {}).get("id")
        log("Webhook: %s (series %s)" % (event, sid))
        if event == "Test":
            return self._send(200, {"ok": True})
        if sid and event in ("Download", "EpisodeFileDelete", "Rename", "SeriesAdd"):
            def later():
                # Sonarr may still be importing; wait for the job lock briefly.
                for _ in range(60):
                    if engine.start("webhook-scan", engine.scan, [sid]):
                        return
                    time.sleep(10)
            threading.Thread(target=later, daemon=True).start()
        return self._send(200, {"ok": True})


def startup_sync():
    """Fill in anime/series info for files scanned by older versions."""
    if not db.get_settings().get("sonarr_url"):
        return
    try:
        engine.sync_series()
        log("Synced series info from Sonarr")
    except Exception as e:
        log("Startup series sync skipped: %s" % e)


def main():
    threading.Thread(target=scheduler, daemon=True).start()
    threading.Thread(target=startup_sync, daemon=True).start()
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    log("Keeparr %s listening on :%d (config: %s)" % (VERSION, PORT, CONFIG_DIR))
    srv.serve_forever()


if __name__ == "__main__":
    main()
