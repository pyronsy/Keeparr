"""Extract technical metadata for an episode file.

Two sources:
  * Sonarr's own mediaInfo (no file access needed)
  * ffprobe run directly on the file (needs the media mounted into the container)
"""
import json
import os
import shutil
import subprocess

from .rules import norm_lang, parse_res_string, split_lang_string

SUB_EXTS = {".srt", ".ass", ".ssa", ".sub", ".idx", ".sup", ".vtt", ".smi"}
FLAG_TOKENS = {"forced", "sdh", "cc", "hi", "default", "full", "signs", "songs"}


def ffprobe_available():
    return shutil.which("ffprobe") is not None


def map_path(sonarr_path, mappings):
    """Translate a path as Sonarr sees it to a path inside this container."""
    if not sonarr_path:
        return None
    best = None
    for m in mappings or []:
        src = (m.get("sonarr") or "").rstrip("/\\")
        if src and (sonarr_path == src or sonarr_path.startswith(src + "/") or sonarr_path.startswith(src + "\\")):
            if best is None or len(src) > len(best[0]):
                best = (src, m.get("local") or "")
    if best:
        rest = sonarr_path[len(best[0]):].replace("\\", "/")
        return best[1].rstrip("/") + rest
    return sonarr_path


def parse_sidecar_tokens(tokens):
    """['en', 'forced'] -> ('eng', True). Unknown language -> 'und'."""
    lang, forced = "und", False
    for t in tokens:
        tl = t.lower()
        if tl == "forced":
            forced = True
        elif tl in FLAG_TOKENS:
            continue
        else:
            n = norm_lang(tl)
            if len(n) == 3 and lang == "und":
                lang = n
    return lang, forced


def sidecar_subs(video_path):
    folder = os.path.dirname(video_path)
    stem = os.path.splitext(os.path.basename(video_path))[0]
    out = []
    try:
        names = os.listdir(folder)
    except OSError:
        return out
    for name in names:
        base, ext = os.path.splitext(name)
        if ext.lower() not in SUB_EXTS or not base.startswith(stem):
            continue
        rest = base[len(stem):]
        if rest and not rest.startswith("."):
            continue
        tokens = [t for t in rest.split(".") if t]
        lang, forced = parse_sidecar_tokens(tokens)
        out.append({"lang": lang, "forced": forced, "external": True, "file": name})
    return out


def probe_file(path, timeout=120):
    cmd = ["ffprobe", "-v", "error", "-of", "json",
           "-show_entries",
           "stream=index,codec_type,codec_name,width,height,channels"
           ":stream_tags=language,title:stream_disposition=forced,default",
           path]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if res.returncode != 0:
        raise RuntimeError("ffprobe failed: " + (res.stderr.strip()[:200] or "unknown error"))
    data = json.loads(res.stdout or "{}")
    meta = {"audio": [], "subs": [], "width": 0, "height": 0, "video_codec": None}
    for s in data.get("streams", []):
        tags = {k.lower(): v for k, v in (s.get("tags") or {}).items()}
        disp = s.get("disposition") or {}
        kind = s.get("codec_type")
        if kind == "video" and not meta["width"] and s.get("codec_name") not in ("mjpeg", "png", "bmp"):
            meta["width"], meta["height"] = s.get("width") or 0, s.get("height") or 0
            meta["video_codec"] = s.get("codec_name")
        elif kind == "audio":
            meta["audio"].append({"lang": norm_lang(tags.get("language")),
                                  "codec": s.get("codec_name"), "channels": s.get("channels"),
                                  "title": tags.get("title")})
        elif kind == "subtitle":
            title = (tags.get("title") or "").lower()
            meta["subs"].append({"lang": norm_lang(tags.get("language")),
                                 "forced": bool(disp.get("forced")) or "forced" in title,
                                 "external": False, "codec": s.get("codec_name")})
    meta["subs"].extend(sidecar_subs(path))
    return meta


def from_sonarr(ep_file, extra_files):
    mi = ep_file.get("mediaInfo") or {}
    w, h = parse_res_string(mi.get("resolution"))
    q = ((ep_file.get("quality") or {}).get("quality") or {})
    meta = {
        "audio": [{"lang": l} for l in split_lang_string(mi.get("audioLanguages"))],
        "subs": [{"lang": l, "forced": False, "external": False} for l in split_lang_string(mi.get("subtitles"))],
        "width": w, "height": h,
        "video_codec": mi.get("videoCodec"),
        "quality_resolution": q.get("resolution"),
    }
    stem = os.path.splitext(os.path.basename(ep_file.get("relativePath") or ""))[0]
    for x in extra_files:
        if x.get("episodeFileId") != ep_file.get("id") or str(x.get("type", "")).lower() != "subtitle":
            continue
        name = os.path.basename(x.get("relativePath") or "")
        base = os.path.splitext(name)[0]
        tokens = [t for t in (base[len(stem):] if base.startswith(stem) else base).split(".") if t]
        lang, forced = parse_sidecar_tokens(tokens)
        if lang == "und" and x.get("language"):
            l = x["language"]
            lang = norm_lang(l.get("name") if isinstance(l, dict) else l)
        tags = [str(t).lower() for t in (x.get("languageTags") or [])]
        meta["subs"].append({"lang": lang, "forced": forced or "forced" in tags,
                             "external": True, "file": name})
    return meta


def scan_episode_file(ep_file, extra_files, settings, cached=None):
    """Return (meta, source, error). Uses the cache when the file hasn't changed."""
    mode = settings.get("scan_mode", "sonarr")
    err = None
    if mode == "ffprobe" and not ffprobe_available():
        err = "ffprobe is not installed in this container"
    if mode in ("ffprobe", "auto") and ffprobe_available():
        local = map_path(ep_file.get("path"), settings.get("path_mappings"))
        if local and os.path.isfile(local):
            st = os.stat(local)
            sig = "%d:%d" % (st.st_size, int(st.st_mtime))
            if cached and cached.get("source") == "ffprobe" and cached.get("sig") == sig:
                return cached["meta"], "ffprobe", None, sig
            try:
                meta = probe_file(local)
                meta["quality_resolution"] = (((ep_file.get("quality") or {}).get("quality") or {})
                                              .get("resolution"))
                return meta, "ffprobe", None, sig
            except Exception as e:  # fall back to Sonarr's data
                err = str(e)
        else:
            err = "File not found at mapped path: %s" % local
    # Fallback: Sonarr's own mediaInfo. In "auto" mode a missing mount is expected,
    # so only surface the error when ffprobe was explicitly requested.
    return from_sonarr(ep_file, extra_files), "sonarr", (err if mode == "ffprobe" else None), None
