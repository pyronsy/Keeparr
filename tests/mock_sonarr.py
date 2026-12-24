"""Tiny in-memory Sonarr API used for testing Keeparr. Run: python tests/mock_sonarr.py 8990"""
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

KEY = "testkey"
SERIES = [
    {"id": 1, "title": "Test Show", "sortTitle": "test show", "path": "/tv/Test Show", "tags": [],
     "qualityProfileId": 1, "originalLanguage": {"id": 1, "name": "English"}, "seriesType": "standard"},
    {"id": 2, "title": "Anime Show", "sortTitle": "anime show", "path": "/tv/Anime Show", "tags": [],
     "qualityProfileId": 1, "originalLanguage": {"id": 8, "name": "Japanese"}, "seriesType": "anime"},
    # anime only by tag (Series Type left at Standard)
    {"id": 3, "title": "Tagged Anime", "sortTitle": "tagged anime", "path": "/tv/Tagged Anime", "tags": [5],
     "qualityProfileId": 1, "originalLanguage": {"id": 8, "name": "Japanese"}, "seriesType": "standard"},
]


# Sonarr quality ids (subset)
QUALITIES = {"HDTV-720p": 4, "WEBDL-720p": 5, "WEBRip-720p": 14, "Bluray-720p": 6, "HDTV-1080p": 9,
             "WEBDL-1080p": 3, "WEBRip-1080p": 15, "Bluray-1080p": 7, "WEBDL-2160p": 18, "Bluray-2160p": 19}


def qual(name):
    return {"quality": {"id": QUALITIES[name], "name": name, "resolution": int(name.split("-")[1][:-1])}}


def ef(i, sid, season, rel, res, audio, subs, qres, qname=None, cf=None, cutoff_not_met="omit"):
    s = next(x for x in SERIES if x["id"] == sid)
    f = {"id": i, "seriesId": sid, "seasonNumber": season, "relativePath": rel,
         "path": s["path"] + "/" + rel, "size": 123456789,
         "quality": qual(qname or "WEBDL-%dp" % qres),
         "customFormats": [{"id": n, "name": nm} for n, nm in enumerate((cf or {}).get("names", []))],
         "customFormatScore": (cf or {}).get("score", 0),
         "mediaInfo": {"resolution": res, "audioLanguages": audio, "subtitles": subs, "videoCodec": "x264"}}
    if cutoff_not_met != "omit":
        f["qualityCutoffNotMet"] = cutoff_not_met
    return f


FILES = [
    ef(101, 1, 1, "Season 01/Test Show - S01E01.mkv", "1920x1080", "eng", "eng", 1080, cutoff_not_met=True),
    ef(102, 1, 1, "Season 01/Test Show - S01E02.mkv", "1280x720", "eng", "", 720),
    ef(103, 1, 1, "Season 01/Test Show - S01E03.mkv", "1920x800", "jpn", "eng", 1080,
       cf={"names": ["Good Group"], "score": 100}),          # no qualityCutoffNotMet: Keeparr works it out
    ef(201, 2, 1, "Season 01/Anime Show - S01E01.mkv", "1920x1080", "eng/jpn/ger", "eng/spa/fre", 1080,
       qname="Bluray-1080p", cf={"names": ["Good Group"], "score": 100}, cutoff_not_met=False),
    ef(301, 3, 1, "Season 01/Tagged Anime - S01E01.mkv", "1920x1080", "jpn", "eng", 1080),
    ef(202, 2, 1, "Season 01/Anime Show - S01E02-E03.mkv", "1920x1080", "Japanese", "", 1080),
]
EPISODES = [
    {"id": 1001, "seriesId": 1, "seasonNumber": 1, "episodeNumber": 1, "episodeFileId": 101, "monitored": True},
    {"id": 1002, "seriesId": 1, "seasonNumber": 1, "episodeNumber": 2, "episodeFileId": 102, "monitored": True},
    {"id": 1003, "seriesId": 1, "seasonNumber": 1, "episodeNumber": 3, "episodeFileId": 103, "monitored": True},
    {"id": 1004, "seriesId": 1, "seasonNumber": 1, "episodeNumber": 4, "episodeFileId": 0, "monitored": True},
    {"id": 2001, "seriesId": 2, "seasonNumber": 1, "episodeNumber": 1, "episodeFileId": 201, "monitored": True},
    {"id": 2002, "seriesId": 2, "seasonNumber": 1, "episodeNumber": 2, "episodeFileId": 202, "monitored": True},
    {"id": 3001, "seriesId": 3, "seasonNumber": 1, "episodeNumber": 1, "episodeFileId": 301, "monitored": True},
    {"id": 2003, "seriesId": 2, "seasonNumber": 1, "episodeNumber": 3, "episodeFileId": 202, "monitored": True},
]
EXTRAS = [
    {"id": 9, "seriesId": 2, "episodeFileId": 202, "seasonNumber": 1, "type": "subtitle",
     "relativePath": "Season 01/Anime Show - S01E02-E03.en.srt", "extension": ".srt"},
]
TAGS = [{"id": 5, "label": "Anime"}]
def _item(name):
    return {"quality": qual(name)["quality"], "items": [], "allowed": True}


def _group(gid, name, members):
    return {"id": gid, "name": name, "allowed": True, "items": [_item(m) for m in members]}


_ITEMS = [_item("HDTV-720p"), _group(1001, "WEB 720p", ["WEBRip-720p", "WEBDL-720p"]), _item("Bluray-720p"),
          _item("HDTV-1080p"), _group(1002, "WEB 1080p", ["WEBRip-1080p", "WEBDL-1080p"]), _item("Bluray-1080p"),
          _item("WEBDL-2160p"), _item("Bluray-2160p")]
PROFILES = [
    {"id": 1, "name": "HD-1080p", "upgradeAllowed": True, "cutoff": 7, "items": _ITEMS,
     "minFormatScore": 0, "cutoffFormatScore": 100,
     "formatItems": [{"format": 1, "name": "Good Group", "score": 100}, {"format": 2, "name": "AMZN", "score": 50}]},
    {"id": 7, "name": "Keep (no upgrades)", "upgradeAllowed": False, "cutoff": 3, "items": _ITEMS,
     "minFormatScore": 0, "cutoffFormatScore": 0, "formatItems": []},
]


def parse_release(t):
    """Very small stand-in for Sonarr's release parser: quality + custom formats."""
    tl = t.lower()
    res = "2160p" if "2160p" in tl else "720p" if "720p" in tl else "1080p"
    src = "Bluray" if ("bluray" in tl or "bdrip" in tl) else "HDTV" if "hdtv" in tl else "WEBDL"
    name = "%s-%s" % (src, res)
    if name not in QUALITIES:
        name = "WEBDL-%s" % res
    cfs, score = [], 0
    if "-grp" in tl:
        cfs.append({"id": 1, "name": "Good Group"}); score += 100
    if "amzn" in tl:
        cfs.append({"id": 2, "name": "AMZN"}); score += 50
    return {"quality": qual(name)}, cfs, score
LOG = []


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, obj, code=200):
        d = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(d)))
        self.end_headers()
        self.wfile.write(d)

    def auth(self):
        if self.headers.get("X-Api-Key") != KEY:
            self.send({"message": "Unauthorized"}, 401)
            return False
        return True

    def do_GET(self):
        if not self.auth():
            return
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        p = u.path.replace("/api/v3/", "")
        sid = int(q.get("seriesId", 0))
        if p == "system/status":
            return self.send({"appName": "Sonarr", "version": "4.0.mock"})
        if p == "series":
            return self.send(SERIES)
        if p.startswith("episodefile/"):
            fid = int(p.split("/")[1])
            return self.send(next(f for f in FILES if f["id"] == fid))
        if p == "parse":
            import re
            t = q.get("title", "")
            norm = lambda x: re.sub(r"[^a-z0-9]", "", x.lower())
            series = next((s for s in SERIES if norm(s["title"]) in norm(t)), None)
            m = re.search(r"S(\d+)E(\d+)(?:-?E(\d+))?", t, re.I)
            eps = []
            if series and m:
                se, a = int(m.group(1)), int(m.group(2))
                b = int(m.group(3) or a)
                eps = [e for e in EPISODES if e["seriesId"] == series["id"] and e["seasonNumber"] == se
                       and a <= e["episodeNumber"] <= b]
            pinfo, cfs, score = parse_release(t)
            return self.send({"title": t, "series": series, "episodes": eps, "parsedEpisodeInfo": pinfo,
                              "customFormats": cfs, "customFormatScore": score})
        if p == "episodefile":
            return self.send([f for f in FILES if f["seriesId"] == sid])
        if p == "episode":
            return self.send([e for e in EPISODES if e["seriesId"] == sid])
        if p == "extrafile":
            return self.send([x for x in EXTRAS if x["seriesId"] == sid])
        if p == "tag":
            return self.send(TAGS)
        if p == "rootfolder":
            return self.send([{"id": 1, "path": "/tv/"}])
        if p == "filesystem":
            import os
            base = "/tmp/media"                       # pretend Sonarr's "/" is /tmp/media
            want = q.get("path", "") or "/"
            real = os.path.join(base, want.lstrip("/"))
            dirs = [{"type": "folder", "name": n, "path": os.path.join(want, n) + "/"}
                    for n in sorted(os.listdir(real)) if os.path.isdir(os.path.join(real, n))]
            parent = (os.path.dirname(want.rstrip("/")).rstrip("/") + "/") if want not in ("", "/") else None
            return self.send({"parent": parent, "directories": dirs, "files": []})
        if p == "qualityprofile":
            return self.send(PROFILES)
        if p == "_log":
            return self.send({"log": LOG, "episodes": EPISODES, "series": SERIES})
        self.send({"message": "nf"}, 404)

    def body(self):
        return json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")

    def do_POST(self):
        if not self.auth():
            return
        p = urlparse(self.path).path.replace("/api/v3/", "")
        b = self.body()
        if p == "tag":
            t = {"id": len(TAGS) + 1, "label": b["label"]}
            TAGS.append(t)
            LOG.append(("POST tag", b))
            return self.send(t, 201)
        self.send({}, 404)

    def do_PUT(self):
        if not self.auth():
            return
        p = urlparse(self.path).path.replace("/api/v3/", "")
        b = self.body()
        LOG.append(("PUT " + p, b))
        if p == "episode/monitor":
            for e in EPISODES:
                if e["id"] in b["episodeIds"]:
                    e["monitored"] = b["monitored"]
            return self.send([e for e in EPISODES if e["id"] in b["episodeIds"]], 202)
        if p == "series/editor":
            for s in SERIES:
                if s["id"] in b["seriesIds"]:
                    if "tags" in b:
                        if b.get("applyTags") == "remove":
                            s["tags"] = [t for t in s["tags"] if t not in b["tags"]]
                        else:
                            s["tags"] = sorted(set(s["tags"]) | set(b["tags"]))
                    if b.get("qualityProfileId"):
                        s["qualityProfileId"] = b["qualityProfileId"]
            return self.send([s for s in SERIES if s["id"] in b["seriesIds"]], 202)
        self.send({}, 404)


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1]) if len(sys.argv) > 1 else 8990), H).serve_forever()
