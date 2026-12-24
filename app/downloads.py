"""Download-folder check.

Scans configured folders for video files, matches each to Sonarr episodes, and
compares it against (a) the user's minimum requirements and (b) the file that is
already in the library. Files that fall short are *marked* for removal only;
deletion happens solely through an explicit, user-confirmed request.
"""
import os
import re
import time

from . import profiles, scanner
from .rules import effective_criteria, evaluate, is_undubbed, lang_name, norm_lang, res_tier, series_kind, tier_rank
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


def missing_required(meta, crit, native=None):
    """Required audio / subtitle languages this file doesn't satisfy, as sets.
    'any' mode: the whole required list counts as missing when none is present."""
    a, s = _lang_sets(meta, crit)
    out = {}
    for kind, have, req, mode in (("audio", a, crit.get("audio_languages"), crit.get("audio_mode", "any")),
                                  ("subtitles", s, crit.get("subtitle_languages"), crit.get("subtitle_mode", "any"))):
        req = {norm_lang(x) for x in (req or []) if x}
        if not req:
            out[kind] = set()
        elif mode == "all":
            out[kind] = req - have
        else:
            out[kind] = set() if have & req else req
    if crit.get("require_original_audio") and native:
        n = norm_lang(native)
        if n not in ("und", "zxx", "") and n not in a:
            out["audio"] = out["audio"] | {n}
    return out


def _fmt_missing(kind, langs):
    return "%s %s" % (" / ".join(lang_name(x) for x in sorted(langs)), "audio" if kind == "audio" else "subtitles")


def _rank(meta):
    label, rank = res_tier(meta.get("width"), meta.get("height"))
    if not label and meta.get("quality_resolution"):
        rank = int(meta["quality_resolution"])
        label = "%dp" % rank
    return label, rank


def compare_languages(settings, native=None):
    """Which languages a dropped track has to be in to count against a download.
    'key' (default): audio = English plus the series' native/original language;
                     subtitles = English only.
    'criteria': only the languages listed in the user's rules.
    Returns (audio_set, subtitle_set)."""
    crit = settings["criteria"]
    if settings.get("download_regression_scope") == "criteria":
        return ({norm_lang(x) for x in crit.get("audio_languages", [])},
                {norm_lang(x) for x in crit.get("subtitle_languages", [])})
    audio = {"eng"}
    n = norm_lang(native) if native else "und"
    if n not in ("und", "zxx", ""):
        audio.add(n)
    return audio, {"eng"}


def compare(dl_meta, lib_meta, settings, native=None):
    """How a download differs from the library copy of the same episode."""
    crit = settings["criteria"]
    da, ds = _lang_sets(dl_meta, crit)
    la, ls = _lang_sets(lib_meta, crit)
    keep_a, keep_s = compare_languages(settings, native)
    la &= keep_a          # drops of any other language are ignored
    ls &= keep_s
    dl_label, dl_rank = _rank(dl_meta)
    lib_label, lib_rank = _rank(lib_meta)
    return {"drops_audio": sorted(la - da), "drops_subs": sorted(ls - ds),
            "dl_label": dl_label, "dl_rank": dl_rank, "lib_label": lib_label, "lib_rank": lib_rank}


def regressions(c, settings):
    checks = settings.get("download_regression") or {}
    out = []
    if checks.get("audio", True) and c["drops_audio"]:
        out.append("Drops audio the library copy has: " + ", ".join(lang_name(x) for x in c["drops_audio"]))
    if checks.get("subtitles", True) and c["drops_subs"]:
        out.append("Drops subtitles the library copy has: " + ", ".join(lang_name(x) for x in c["drops_subs"]))
    if checks.get("resolution", True) and c["dl_rank"] and c["lib_rank"] and c["dl_rank"] < c["lib_rank"]:
        out.append("Lower resolution than library copy (%s vs %s)" % (c["dl_label"], c["lib_label"]))
    return out


def is_resolution_upgrade(c):
    """Same (or more) languages as the library copy, at a higher resolution."""
    return (not c["drops_audio"] and not c["drops_subs"]
            and c["dl_rank"] and c["lib_rank"] and c["dl_rank"] > c["lib_rank"])


def _score(n):
    return "%+d" % n if isinstance(n, int) else "?"


def quality_regression(c):
    """Sonarr-style: quality rank first; at equal quality, custom format score."""
    if c.get("q_cmp") == -1:
        return "Lower quality than library copy (%s vs %s)" % (c["dl_q"], c["lib_q"])
    if c.get("q_cmp") in (0, None) and c.get("cf_cmp") == -1:
        return "Lower custom format score than library copy (%s vs %s)" % (_score(c["dl_cf"]), _score(c["lib_cf"]))
    return None


def upgrade_note(c, decide):
    """Why this download beats the library copy, or None if it doesn't."""
    if c["dl_rank"] and c["lib_rank"] and c["dl_rank"] > c["lib_rank"]:
        return "Resolution upgrade over library copy (%s → %s)" % (c["lib_label"], c["dl_label"])
    if decide and c.get("q_cmp") == 1:
        return "Quality upgrade over library copy (%s → %s)" % (c["lib_q"], c["dl_q"])
    if decide and c.get("q_cmp") in (0, None) and c.get("cf_cmp") == 1:
        return "Higher custom format score than library copy (%s → %s)" % (_score(c["lib_cf"]), _score(c["dl_cf"]))
    return None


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
    labels = sonarr.tag_labels()
    try:
        profs = profiles.by_id(sonarr.quality_profiles())
    except SonarrError:
        profs = {}
    decide = settings.get("download_quality_mode") == "decide"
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
        below = []      # shortfalls against the user's minimum requirements
        undubbed = False
        # match + compare with library
        library = []
        extra = {}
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
            kind = series_kind(s, labels, settings)
            crit_s = effective_criteria(settings, s.get("id"), kind)
            native = ol.get("name") if isinstance(ol, dict) else ol
            # When compared with a library copy, only English + native languages count
            # (or the rules' languages, if "Languages to compare" is set that way).
            ka, ks = compare_languages(settings, native)
            crit_key = {**crit_s,
                        "audio_languages": [x for x in crit_s.get("audio_languages", []) if norm_lang(x) in ka],
                        "subtitle_languages": [x for x in crit_s.get("subtitle_languages", []) if norm_lang(x) in ks]}
            below_key = []
            if settings.get("download_check_criteria", True):
                ok, why = evaluate(meta, crit_s, native)
                below += ["Below minimum: " + r for r in why]
                ok, why = evaluate(meta, crit_key, native)
                below_key = ["Below minimum: " + r for r in why]
            undubbed = is_undubbed(settings, s.get("id"), kind)
            # Sonarr's view of the release: quality and custom formats from its parser
            prof = profs.get(s.get("qualityProfileId"))
            dl_q = profiles.quality_of(m.get("parsedEpisodeInfo") or {})
            dl_cf = m.get("customFormatScore")
            dl_cf = int(dl_cf) if isinstance(dl_cf, (int, float)) else None
            r = profiles.rank_of(prof, dl_q) if prof and dl_q.get("name") else None
            extra = {"episode_ids": [e.get("id") for e in eps if e.get("id") is not None],
                     "quality": dl_q.get("name"), "cf_score": dl_cf,
                     "custom_formats": profiles.format_names(m),
                     "profile": (prof or {}).get("name"), "allowed": r[1] if r else None}
        elif settings.get("download_check_criteria", True):
            ok, why = evaluate(meta, crit)
            below += ["Below minimum: " + r for r in why]
        if m:
            missing_eps = [e for e in eps if not e.get("episodeFileId")]
            comparisons = []
            for fid in sorted({e.get("episodeFileId") for e in eps if e.get("episodeFileId")}):
                lib = lib_cache.get(fid)
                if lib is None:
                    row = db.get_file(fid)
                    if row:
                        lib = {"meta": row["meta"], "label": row["episode_label"], "sonarr": row.get("sonarr") or {}}
                        if not lib["sonarr"].get("quality"):
                            try:
                                lib["sonarr"] = profiles.file_info(sonarr.episode_file(fid), prof)
                            except SonarrError:
                                pass
                    else:
                        try:
                            ef = sonarr.episode_file(fid)
                            lib = {"meta": scanner.from_sonarr(ef, sonarr.extra_files(s["id"])), "label": "",
                                   "sonarr": profiles.file_info(ef, prof)}
                        except SonarrError:
                            lib = {}
                    lib_cache[fid] = lib
                if lib.get("meta"):
                    c = compare(meta, lib["meta"], settings, native)
                    c["dl_missing"] = missing_required(meta, crit_key, native)
                    c["lib_missing"] = missing_required(lib["meta"], crit_key, native)
                    ls = lib.get("sonarr") or {}
                    c["q_cmp"], c["cf_cmp"] = profiles.compare(dl_q, dl_cf, ls, prof)
                    c["dl_q"], c["lib_q"] = dl_q.get("name"), ls.get("quality")
                    c["dl_cf"], c["lib_cf"] = dl_cf, ls.get("cf_score")
                    comparisons.append(c)
                    # drops_* = dropped languages that count (English / native); shown highlighted
                    library.append({"file_id": fid, **summarize(lib["meta"]), "label": lib.get("label") or "",
                                    "drops_audio": c["drops_audio"], "drops_subs": c["drops_subs"],
                                    "lower_res": bool(c["dl_rank"] and c["lib_rank"] and c["dl_rank"] < c["lib_rank"]),
                                    "higher_res": bool(c["dl_rank"] and c["lib_rank"] and c["dl_rank"] > c["lib_rank"]),
                                    "quality": ls.get("quality"), "cf_score": ls.get("cf_score"),
                                    "custom_formats": ls.get("custom_formats") or [],
                                    "q_cmp": c["q_cmp"], "cf_cmp": c["cf_cmp"]})
                else:
                    missing_eps.append({"episodeFileId": fid})   # library copy unreadable: treat as missing
        reasons, notes = [], []
        if not m:
            # Can't tell whether the episode is in the library, so never mark it.
            verdict, notes = "unmatched", below
        elif missing_eps or not comparisons:
            # Covers at least one episode the library doesn't have yet: always keep.
            verdict, notes = "new", below
        else:
            below = below_key   # compared with the library: other languages are not considered
            regs = []
            if settings.get("download_check_regression", True):
                for c in comparisons:
                    regs += [r for r in regressions(c, settings) if r not in regs]
                    if decide:   # quality profile used as a deciding factor
                        r = quality_regression(c)
                        if r and r not in regs:
                            regs.append(r)
            if regs:
                verdict, reasons = "remove", regs + below
            elif all(upgrade_note(c, decide) for c in comparisons):
                # Better than the library copy (higher resolution; or, when the quality profile
                # decides, higher quality / custom format score). Keep it as long as every
                # required audio/subtitle it lacks is lacking from the library copy too.
                c = comparisons[0]
                unshared, shared = [], []
                for kind in ("audio", "subtitles"):
                    for cc in comparisons:
                        only_dl = cc["dl_missing"][kind] - cc["lib_missing"][kind]
                        both = cc["dl_missing"][kind] & cc["lib_missing"][kind]
                        if only_dl:
                            r = "Missing required %s that the library copy has" % _fmt_missing(kind, only_dl)
                            if r not in unshared:
                                unshared.append(r)
                        if both:
                            r = "Both copies are missing %s" % _fmt_missing(kind, both)
                            if r not in shared:
                                shared.append(r)
                res_note = [r for r in below if r.startswith("Below minimum: Resolution")]
                if unshared and settings.get("download_check_criteria", True):
                    verdict, reasons = "remove", unshared + res_note
                    notes = ["Would otherwise be an upgrade: " + upgrade_note(c, decide)]
                else:
                    verdict = "keep"
                    notes = ([upgrade_note(c, decide)]
                             + (["Kept: " + r for r in shared] if settings.get("download_check_criteria", True) else [])
                             + res_note)
            elif below:
                verdict, reasons = "remove", below
            else:
                verdict = "keep"
        if undubbed:
            notes.append("Undubbed series: audio language rules skipped")
        rec["library"] = library
        rec["extra"] = extra
        rec["matched"] = bool(m)
        rec["reasons"] = reasons
        rec["notes"] = notes
        rec["verdict"] = verdict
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
