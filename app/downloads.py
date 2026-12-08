"""Download-folder check.

Scans configured folders for video files, matches each to Sonarr episodes, and
compares it against (a) the user's minimum requirements and (b) the file that is
already in the library. Files that fall short are *marked* for removal only;
deletion happens solely through an explicit, user-confirmed request.
"""
import os
import re
import time

from . import scanner
from .rules import evaluate, lang_name, norm_lang, res_tier, tier_rank
from .sonarr import SonarrError

VIDEO_EXTS = {".mkv", ".mp4", ".m4v", ".avi", ".ts", ".m2ts", ".mov", ".wmv", ".webm"}
PARTIAL_EXTS = {".part", ".!qb", ".!ut", ".crdownload", ".tmp", ".partial"}
SAMPLE_RE = re.compile(r"(^|[ ._\-\[(])sample([ ._\-\])]|$)", re.I)


def _real(p):
    return os.path.realpath(os.path.abspath(p))


def roots(settings):
    return [_real(r) for r in (settings.get("download_folders") or []) if r and os.path.isdir(r)]


def inside_root(path, root_list):
    """True if path is strictly inside one of the roots (never the root itself)."""
    rp = _real(path)
    for r in root_list:
        if rp != r and rp.startswith(r.rstrip(os.sep) + os.sep):
            return r
    return None


def file_sig(path):
    st = os.stat(path)
    return "%d:%d" % (st.st_size, int(st.st_mtime)), st


def find_videos(settings):
    min_age = float(settings.get("download_min_age_minutes") or 0) * 60
    now = time.time()
    found, skipped = [], 0
    for root in roots(settings):
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            if any(os.path.splitext(f)[1].lower() in PARTIAL_EXTS for f in filenames):
                skipped += 1        # something in this folder is still downloading
                continue
            for f in filenames:
                ext = os.path.splitext(f)[1].lower()
                if ext not in VIDEO_EXTS or SAMPLE_RE.search(os.path.splitext(f)[0]):
                    continue
                p = os.path.join(dirpath, f)
                try:
                    if now - os.stat(p).st_mtime < min_age:
                        skipped += 1
                        continue
                except OSError:
                    continue
                found.append((root, p))
    return found, skipped


# ------------------------------------------------------------------ matching
def match(sonarr, path, root):
    """Use Sonarr's own parser so naming quirks/absolute numbering are handled."""
    candidates = [os.path.basename(path)]
    parent = os.path.dirname(path)
    if _real(parent) != root:
        candidates.append(os.path.basename(parent) + " " + os.path.splitext(os.path.basename(path))[0])
        candidates.append(os.path.basename(parent))
    for title in candidates:
        try:
            r = sonarr.parse(title)
        except SonarrError:
            continue
        if r and r.get("series") and r.get("episodes"):
            return r
    return None


# ---------------------------------------------------------------- comparison
def _lang_sets(meta, crit):
    und_as = norm_lang(crit.get("undetermined_audio_as")) if crit.get("undetermined_audio_as") else None
    audio = set()
    for a in meta.get("audio", []):
        l = a["lang"]
        audio.add(und_as if (l == "und" and und_as) else l)
    subs = set()
    for s in meta.get("subs", []):
        if crit.get("ignore_forced_subs", True) and s.get("forced"):
            continue
        if not crit.get("count_external_subs", True) and s.get("external"):
            continue
        subs.add(s["lang"])
    ignore = {"und", "zxx"}
    return audio - ignore, subs - ignore


def _rank(meta):
    label, rank = res_tier(meta.get("width"), meta.get("height"))
    if not label and meta.get("quality_resolution"):
        rank = int(meta["quality_resolution"])
        label = "%dp" % rank
    return label, rank


def regressions(dl_meta, lib_meta, settings):
    crit = settings["criteria"]
    checks = settings.get("download_regression") or {}
    scope = settings.get("download_regression_scope", "all")
    da, ds = _lang_sets(dl_meta, crit)
    la, ls = _lang_sets(lib_meta, crit)
    if scope == "criteria":
        la &= {norm_lang(x) for x in crit.get("audio_languages", [])}
        ls &= {norm_lang(x) for x in crit.get("subtitle_languages", [])}
    out = []
    if checks.get("audio", True) and (la - da):
        out.append("Drops audio the library copy has: " + ", ".join(lang_name(x) for x in sorted(la - da)))
    if checks.get("subtitles", True) and (ls - ds):
        out.append("Drops subtitles the library copy has: " + ", ".join(lang_name(x) for x in sorted(ls - ds)))
    if checks.get("resolution", True):
        dl_label, dl_rank = _rank(dl_meta)
        lib_label, lib_rank = _rank(lib_meta)
        if dl_rank and lib_rank and dl_rank < lib_rank:
            out.append("Lower resolution than library copy (%s vs %s)" % (dl_label, lib_label))
    return out


def summarize(meta):
    label, _ = _rank(meta)
    return {"resolution": label or "?",
            "audio": [a["lang"] for a in meta.get("audio", [])],
            "subs": [s["lang"] + ("*" if s.get("forced") else "") + ("+" if s.get("external") else "")
                     for s in meta.get("subs", [])]}


# ---------------------------------------------------------------------- scan
def scan(db, sonarr, settings, status):
    crit = settings["criteria"]
    videos, skipped = find_videos(settings)
    status.update(total=len(videos), done=0)
    seen = set()
    lib_cache = {}
    counts = {"files": 0, "remove": 0, "skipped_in_progress": skipped}
    for root, path in videos:
        status["message"] = "Checking " + os.path.basename(path)
        seen.add(path)
        try:
            sig, st = file_sig(path)
        except OSError:
            continue
        prev = db.get_download(path)
        rec = {"path": path, "root": root, "rel": os.path.relpath(path, root), "size": st.st_size,
               "sig": sig, "dismissed": bool(prev and prev["dismissed"] and prev["sig"] == sig),
               "series_id": None, "series_title": None, "episode_label": None, "error": None}
        # metadata (cached while unchanged)
        if prev and prev["sig"] == sig and prev["meta"]:
            meta = prev["meta"]
        else:
            try:
                meta = scanner.probe_file(path)
            except Exception as e:
                rec.update(meta={}, verdict="error", reasons=[], error=str(e), library=[])
                db.upsert_download(rec)
                status["done"] += 1
                continue
        rec["meta"] = meta
        reasons = []
        if settings.get("download_check_criteria", True):
            ok, why = evaluate(meta, crit)
            reasons += ["Below minimum: " + r for r in why]
        # match + compare with library
        library = []
        m = None
        try:
            m = match(sonarr, path, root)
        except Exception as e:
            rec["error"] = "Match failed: %s" % e
        if m:
            s = m["series"]
            eps = sorted(m["episodes"], key=lambda e: (e.get("seasonNumber", 0), e.get("episodeNumber", 0)))
            rec["series_id"], rec["series_title"] = s.get("id"), s.get("title")
            lab = "S%02dE%02d" % (eps[0].get("seasonNumber", 0), eps[0].get("episodeNumber", 0))
            if len(eps) > 1:
                lab += "-E%02d" % eps[-1].get("episodeNumber", 0)
            rec["episode_label"] = lab
            ol = s.get("originalLanguage")
            if settings.get("download_check_criteria", True) and crit.get("require_original_audio"):
                ok, why = evaluate(meta, {**crit, "audio_languages": [], "subtitle_languages": [],
                                          "min_resolution": ""}, ol.get("name") if isinstance(ol, dict) else ol)
                reasons += ["Below minimum: " + r for r in why]
            for fid in sorted({e.get("episodeFileId") for e in eps if e.get("episodeFileId")}):
                lib = lib_cache.get(fid)
                if lib is None:
                    row = db.get_file(fid)
                    if row:
                        lib = {"meta": row["meta"], "label": row["episode_label"]}
                    else:
                        try:
                            ef = sonarr.episode_file(fid)
                            lib = {"meta": scanner.from_sonarr(ef, sonarr.extra_files(s["id"])), "label": ""}
                        except SonarrError:
                            lib = {}
                    lib_cache[fid] = lib
                if lib.get("meta"):
                    library.append({"file_id": fid, **summarize(lib["meta"])})
                    if settings.get("download_check_regression", True):
                        reasons += [r for r in regressions(meta, lib["meta"], settings) if r not in reasons]
        rec["library"] = library
        rec["matched"] = bool(m)
        rec["reasons"] = reasons
        rec["verdict"] = "remove" if reasons else ("keep" if m else "unmatched")
        db.upsert_download(rec)
        counts["files"] += 1
        counts["remove"] += int(rec["verdict"] == "remove" and not rec["dismissed"])
        status["done"] += 1
    db.prune_downloads(seen)
    return counts


# -------------------------------------------------------------------- delete
def delete(db, settings, paths, log):
    """Delete user-confirmed files. Refuses anything outside the configured
    download folders, or any file that changed since it was checked."""
    root_list = roots(settings)
    deleted, refused = [], []
    for p in paths:
        rec = db.get_download(p)
        root = inside_root(p, root_list)
        if not rec or not root:
            refused.append({"path": p, "why": "Not a checked file inside a download folder"})
            continue
        try:
            sig, _ = file_sig(p)
        except OSError:
            db.delete_download(p)
            refused.append({"path": p, "why": "File no longer exists"})
            continue
        if sig != rec["sig"]:
            refused.append({"path": p, "why": "File changed since it was checked; rescan first"})
            continue
        try:
            os.remove(p)
        except OSError as e:
            refused.append({"path": p, "why": str(e)})
            continue
        stem = os.path.splitext(os.path.basename(p))[0]
        folder = os.path.dirname(p)
        for f in os.listdir(folder):          # matching sidecar subtitles
            if f.startswith(stem + ".") and os.path.splitext(f)[1].lower() in scanner.SUB_EXTS:
                try:
                    os.remove(os.path.join(folder, f))
                except OSError:
                    pass
        db.delete_download(p)
        deleted.append({"path": p, "rel": rec["rel"], "size": rec["size"]})
        if settings.get("download_remove_empty_folders", True):
            _prune_folder(folder, root)
    if deleted:
        db.log_action("delete", "Deleted %d downloaded file(s)" % len(deleted),
                      payload={"items": [d["rel"] for d in deleted][:200],
                               "bytes": sum(d["size"] for d in deleted)})
        log("Deleted %d download(s): %s" % (len(deleted), ", ".join(d["rel"] for d in deleted)[:500]))
    return {"deleted": deleted, "refused": refused}


def _prune_folder(folder, root):
    """Remove the deleted file's own release folder (never the download root) once
    it holds no video and nothing still downloading; then remove parents only if
    they are completely empty."""
    folder = _real(folder)
    inside = lambda f: f != root and f.startswith(root.rstrip(os.sep) + os.sep)
    if not inside(folder):
        return
    for _, _, files in os.walk(folder):
        for f in files:
            ext = os.path.splitext(f)[1].lower()
            if ext in PARTIAL_EXTS or (ext in VIDEO_EXTS and not SAMPLE_RE.search(os.path.splitext(f)[0])):
                return
    for dp, dn, fn in os.walk(folder, topdown=False):   # leftovers: .nfo, .jpg, .txt, sample dirs…
        for f in fn:
            os.remove(os.path.join(dp, f))
        for d in dn:
            os.rmdir(os.path.join(dp, d))
    os.rmdir(folder)
    parent = os.path.dirname(folder)
    while inside(parent):
        try:
            os.rmdir(parent)            # only succeeds if empty
        except OSError:
            return
        parent = os.path.dirname(parent)
