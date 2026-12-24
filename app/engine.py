"""Scanning, evaluation and Sonarr actions."""
import threading
import time
import traceback

from . import downloads, profiles, scanner
from .rules import effective_criteria, evaluate, is_undubbed, res_tier, series_kind
from .sonarr import Sonarr, SonarrError


def _ep_label(eps):
    if not eps:
        return ""
    eps = sorted(eps, key=lambda e: (e.get("seasonNumber", 0), e.get("episodeNumber", 0)))
    s = eps[0].get("seasonNumber", 0)
    first, last = eps[0].get("episodeNumber", 0), eps[-1].get("episodeNumber", 0)
    lab = "S%02dE%02d" % (s, first)
    if last != first:
        lab += "-E%02d" % last
    return lab


def _chunks(seq, n):
    seq = list(seq)
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


class Engine:
    def __init__(self, db, log):
        self.db = db
        self.log = log
        self.lock = threading.Lock()
        self.status = {"running": False, "kind": None, "done": 0, "total": 0, "message": "Idle",
                       "last_scan": None, "last_result": None, "errors": []}

    def client(self, settings=None):
        s = settings or self.db.get_settings()
        return Sonarr(s["sonarr_url"], s["sonarr_api_key"])

    # ---------------------------------------------------------------- jobs
    def start(self, kind, fn, *args):
        if not self.lock.acquire(blocking=False):
            return False
        self.status.update(running=True, kind=kind, done=0, total=0, message="Starting...", errors=[])

        def run():
            try:
                result = fn(*args)
                self.status["last_result"] = result
                self.status["message"] = "Finished"
            except Exception as e:
                self.log("Job %s failed: %s\n%s" % (kind, e, traceback.format_exc()))
                self.status["message"] = "Failed: %s" % e
                self.status["errors"].append(str(e))
            finally:
                self.status["running"] = False
                self.lock.release()

        threading.Thread(target=run, daemon=True).start()
        return True

    # ---------------------------------------------------------------- scan
    def scan(self, series_ids=None, then_apply=None):
        settings = self.db.get_settings()
        sonarr = self.client(settings)
        all_series = sonarr.series()
        labels = sonarr.tag_labels()
        for s in all_series:
            s["_kind"] = series_kind(s, labels, settings)
        self._store_series_info(all_series)
        try:
            self._profiles = profiles.by_id(sonarr.quality_profiles())
        except SonarrError:
            self._profiles = {}
        if series_ids is None:
            self.db.prune_missing_series({s["id"] for s in all_series})
        targets = [s for s in all_series
                   if (series_ids is None or s["id"] in series_ids)
                   and s["id"] not in set(settings.get("excluded_series") or [])]
        self.status.update(total=len(targets), done=0)
        scanned = 0
        for s in targets:
            self.status["message"] = "Scanning %s" % s.get("title")
            try:
                scanned += self.scan_series(sonarr, s, settings)
            except SonarrError as e:
                self.status["errors"].append("%s: %s" % (s.get("title"), e))
            self.status["done"] += 1
        self.status["last_scan"] = time.time()
        result = {"series": len(targets), "files": scanned}
        apply = settings.get("auto_apply") if then_apply is None else then_apply
        if apply:
            self.status["message"] = "Applying to Sonarr"
            result["apply"] = self.apply(dry_run=False, series_ids=series_ids)
        return result

    def scheduled(self):
        result = self.scan()
        s = self.db.get_settings()
        if s.get("download_folders") and s.get("download_scheduled", True):
            result["downloads"] = self.scan_downloads()   # marks only; never deletes
        return result

    # ----------------------------------------------------------- downloads
    def scan_downloads(self):
        settings = self.db.get_settings()
        if not downloads.roots(settings):
            raise ValueError("No download folders configured (or none exist inside the container)")
        self.status["message"] = "Checking download folders"
        res = downloads.scan(self.db, self.client(settings), settings, self.status)
        self.status["last_downloads_scan"] = time.time()
        return {"downloads": res}

    @staticmethod
    def download_view(d):
        m = d["meta"] or {}
        return {"path": d["path"], "rel": d["rel"], "root": d["root"], "size": d["size"],
                **downloads.summarize(m), "dims": "%sx%s" % (m.get("width") or "?", m.get("height") or "?"),
                "matched": d["matched"], "series": d["series_title"], "series_id": d["series_id"],
                "episode": d["episode_label"], "library": d["library"], "verdict": d["verdict"],
                "reasons": d["reasons"], "notes": d["notes"], "error": d["error"], "extra": d.get("extra") or {}, "dismissed": d["dismissed"],
                "scanned_at": d["scanned_at"]}

    def scan_series(self, sonarr, series, settings):
        sid = series["id"]
        files = sonarr.episode_files(sid) or []
        episodes = sonarr.episodes(sid) or []
        extras = sonarr.extra_files(sid) if settings.get("scan_mode") != "ffprobe" else []
        by_file = {}
        for e in episodes:
            if e.get("episodeFileId"):
                by_file.setdefault(e["episodeFileId"], []).append(e)
        ol = series.get("originalLanguage")
        original_language = ol.get("name") if isinstance(ol, dict) else ol
        stype = series.get("_kind") or series_kind(series, sonarr.tag_labels(), settings)
        crit = effective_criteria(settings, sid, stype)
        for f in files:
            cached = self.db.get_file(f["id"])
            cache = {"source": cached["source"], "sig": cached["sig"], "meta": cached["meta"]} if cached else None
            meta, source, err, sig = scanner.scan_episode_file(f, extras, settings, cache)
            passed, reasons = evaluate(meta, crit, original_language)
            eps = by_file.get(f["id"], [])
            q = ((f.get("quality") or {}).get("quality") or {}).get("name")
            prof = getattr(self, "_profiles", {}).get(series.get("qualityProfileId"))
            son = profiles.file_info(f, prof)
            self.db.upsert_file({
                "id": f["id"], "series_id": sid, "series_title": series.get("title"),
                "season": f.get("seasonNumber"), "episode_label": _ep_label(eps),
                "episode_ids": [e["id"] for e in eps],
                "monitored": any(e.get("monitored") for e in eps),
                "path": f.get("path") or f.get("relativePath"), "size": f.get("size") or 0,
                "quality": q, "original_language": original_language,
                "meta": meta, "source": source, "sig": sig, "scan_error": err,
                "passed": passed, "reasons": reasons, "series_type": stype, "sonarr": son,
            })
        self.db.prune_series(sid, {f["id"] for f in files})
        return len(files)

    def _store_series_info(self, all_series):
        for s in all_series:
            self.db.update_series_info(s["id"], s.get("title"), s.get("_kind"))

    def sync_series(self):
        """Refresh series type (anime or not) and titles for already-scanned files
        straight from Sonarr, without rescanning media. Returns {series_id: kind}."""
        settings = self.db.get_settings()
        sonarr = self.client(settings)
        all_series = sonarr.series()
        labels = sonarr.tag_labels()
        for s in all_series:
            s["_kind"] = series_kind(s, labels, settings)
        self._store_series_info(all_series)
        self.reevaluate()
        return {s["id"]: s["_kind"] for s in all_series}

    def reevaluate(self):
        settings = self.db.get_settings()
        n = 0
        for f in self.db.all_files():
            crit = effective_criteria(settings, f["series_id"], f.get("series_type"))
            passed, reasons = evaluate(f["meta"], crit, f["original_language"])
            if passed != f["passed"] or reasons != f["reasons"]:
                self.db.update_eval(f["id"], passed, reasons)
                n += 1
        return n

    # --------------------------------------------------------------- apply
    def plan(self, series_ids=None, file_ids=None, settings=None):
        s = settings or self.db.get_settings()
        excluded = set(s.get("excluded_series") or [])
        files = [f for f in self.db.all_files() if f["series_id"] not in excluded
                 and (series_ids is None or f["series_id"] in series_ids)]
        chosen = set(file_ids) if file_ids else None
        plan = {"unmonitor": [], "remonitor": [], "series": []}
        for f in files:
            if chosen is not None and f["id"] not in chosen:
                continue
            item = {"id": f["id"], "series": f["series_title"], "episode": f["episode_label"],
                    "episode_ids": f["episode_ids"]}
            if s.get("action_unmonitor") and f["passed"] and f["monitored"] and f["episode_ids"]:
                plan["unmonitor"].append(item)
            elif (s.get("action_remonitor") and not f["passed"] and f["keeparr_unmonitored"]
                  and not f["monitored"]):
                plan["remonitor"].append(item)
        if (s.get("series_tag") or s.get("series_profile_id")) and chosen is None:
            per = {}
            for f in files:
                per.setdefault((f["series_id"], f["series_title"]), []).append(f["passed"])
            for (sid, title), results in per.items():
                if results and all(results):
                    plan["series"].append({"id": sid, "series": title})
        return plan

    def apply(self, dry_run=True, series_ids=None, file_ids=None):
        settings = self.db.get_settings()
        plan = self.plan(series_ids, file_ids, settings)
        if dry_run:
            return {"dry_run": True, **plan}
        sonarr = self.client(settings)
        summary = {"unmonitored": 0, "remonitored": 0, "series_tagged": 0, "series_profiled": 0}

        if plan["unmonitor"]:
            ep_ids = [e for it in plan["unmonitor"] for e in it["episode_ids"]]
            for chunk in _chunks(ep_ids, 500):
                sonarr.set_monitored(chunk, False)
            for it in plan["unmonitor"]:
                self.db.set_monitor_state(it["id"], False, by_keeparr=True)
            self.db.log_action("unmonitor", "Unmonitored %d file(s) that meet criteria" % len(plan["unmonitor"]),
                               payload={"files": [it["id"] for it in plan["unmonitor"]], "episode_ids": ep_ids,
                                        "items": [it["series"] + " " + it["episode"] for it in plan["unmonitor"]][:200]})
            summary["unmonitored"] = len(plan["unmonitor"])

        if plan["remonitor"]:
            ep_ids = [e for it in plan["remonitor"] for e in it["episode_ids"]]
            for chunk in _chunks(ep_ids, 500):
                sonarr.set_monitored(chunk, True)
            for it in plan["remonitor"]:
                self.db.set_monitor_state(it["id"], True, by_keeparr=False)
            self.db.log_action("remonitor", "Re-monitored %d file(s) that no longer meet criteria" % len(plan["remonitor"]),
                               payload={"files": [it["id"] for it in plan["remonitor"]], "episode_ids": ep_ids,
                                        "items": [it["series"] + " " + it["episode"] for it in plan["remonitor"]][:200]})
            summary["remonitored"] = len(plan["remonitor"])

        if plan["series"]:
            current = {x["id"]: x for x in sonarr.series()}
            ids = [it["id"] for it in plan["series"] if it["id"] in current]
            if settings.get("series_tag"):
                tag_id = sonarr.ensure_tag(settings["series_tag"])
                need = [i for i in ids if tag_id not in (current[i].get("tags") or [])]
                if need:
                    sonarr.edit_series(need, tag_ids=[tag_id], apply_tags="add")
                    self.db.log_action("tag", "Tagged %d series '%s'" % (len(need), settings["series_tag"]),
                                       payload={"series_ids": need, "tag_id": tag_id,
                                                "items": [current[i]["title"] for i in need]})
                    summary["series_tagged"] = len(need)
            pid = int(settings.get("series_profile_id") or 0)
            if pid:
                need = [i for i in ids if current[i].get("qualityProfileId") != pid]
                if need:
                    prev = {str(i): current[i].get("qualityProfileId") for i in need}
                    sonarr.edit_series(need, quality_profile_id=pid)
                    self.db.log_action("profile", "Moved %d series to quality profile %d" % (len(need), pid),
                                       payload={"series_ids": need, "previous": prev,
                                                "items": [current[i]["title"] for i in need]})
                    summary["series_profiled"] = len(need)
        return summary

    def undo(self, action_id):
        a = self.db.get_action(action_id)
        if not a or a["undone"]:
            raise ValueError("Action not found or already undone")
        sonarr = self.client()
        p = a["payload"]
        if a["kind"] in ("unmonitor", "remonitor"):
            restore = a["kind"] == "unmonitor"  # undoing an unmonitor re-monitors
            for chunk in _chunks(p.get("episode_ids", []), 500):
                sonarr.set_monitored(chunk, restore)
            for fid in p.get("files", []):
                self.db.set_monitor_state(fid, restore, by_keeparr=not restore)
        elif a["kind"] == "tag":
            sonarr.edit_series(p["series_ids"], tag_ids=[p["tag_id"]], apply_tags="remove")
        elif a["kind"] == "profile":
            by_prev = {}
            for sid, prev in p.get("previous", {}).items():
                by_prev.setdefault(prev, []).append(int(sid))
            for prev, sids in by_prev.items():
                sonarr.edit_series(sids, quality_profile_id=prev)
        self.db.mark_undone(action_id)
        self.db.log_action("undo", "Undid: " + a["label"], payload={"action_id": action_id})
        return True

    # ------------------------------------------------------------ summary
    @staticmethod
    def file_view(f, settings=None):
        m = f["meta"] or {}
        label, _ = res_tier(m.get("width"), m.get("height"))
        if not label and m.get("quality_resolution"):
            label = "%dp" % int(m["quality_resolution"])
        return {
            "id": f["id"], "series_id": f["series_id"], "series": f["series_title"],
            "season": f["season"], "episode": f["episode_label"], "path": f["path"],
            "size": f["size"], "quality": f["quality"],
            "resolution": label or "?", "dims": "%sx%s" % (m.get("width") or "?", m.get("height") or "?"),
            "video_codec": m.get("video_codec"),
            "audio": [a["lang"] for a in m.get("audio", [])],
            "subs": [s["lang"] + ("*" if s.get("forced") else "") + ("+" if s.get("external") else "")
                     for s in m.get("subs", [])],
            "passed": f["passed"], "reasons": f["reasons"], "monitored": f["monitored"],
            "keeparr_unmonitored": f["keeparr_unmonitored"], "source": f["source"],
            "scan_error": f["scan_error"], "scanned_at": f["scanned_at"],
            "anime": str(f.get("series_type") or "").lower() == "anime",
            "sonarr": f.get("sonarr") or {},
            # Sonarr will keep searching for upgrades to this file
            "sonarr_upgrading": bool((f.get("sonarr") or {}).get("upgrade_allowed")
                                     and (f.get("sonarr") or {}).get("cutoff_not_met") and f["monitored"]),
            "undubbed": bool(settings) and is_undubbed(settings, f["series_id"], f.get("series_type")),
        }
