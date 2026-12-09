"""Minimal Sonarr v3/v4 API client (stdlib only)."""
import json
import urllib.error
import urllib.parse
import urllib.request


class SonarrError(Exception):
    pass


class Sonarr:
    def __init__(self, url, api_key, timeout=60):
        if not url or not api_key:
            raise SonarrError("Sonarr URL and API key are not configured")
        self.base = url.rstrip("/")
        self.key = api_key
        self.timeout = timeout

    def _req(self, method, path, params=None, body=None):
        url = "%s/api/v3/%s" % (self.base, path.lstrip("/"))
        if params:
            url += "?" + urllib.parse.urlencode(params, doseq=True)
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("X-Api-Key", self.key)
        req.add_header("Accept", "application/json")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                raw = r.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:300]
            raise SonarrError("Sonarr %s %s -> HTTP %s: %s" % (method, path, e.code, detail))
        except urllib.error.URLError as e:
            raise SonarrError("Cannot reach Sonarr at %s: %s" % (self.base, e.reason))

    # ---- reads
    def status(self):
        return self._req("GET", "system/status")

    def series(self):
        return self._req("GET", "series")

    def series_one(self, series_id):
        return self._req("GET", "series/%d" % series_id)

    def episode_files(self, series_id):
        return self._req("GET", "episodefile", {"seriesId": series_id})

    def episodes(self, series_id):
        return self._req("GET", "episode", {"seriesId": series_id})

    def extra_files(self, series_id):
        try:
            return self._req("GET", "extrafile", {"seriesId": series_id}) or []
        except SonarrError:
            return []

    def episode_file(self, file_id):
        return self._req("GET", "episodefile/%d" % file_id)

    def parse(self, title):
        return self._req("GET", "parse", {"title": title})

    def quality_profiles(self):
        return self._req("GET", "qualityprofile")

    def tags(self):
        return self._req("GET", "tag")

    def tag_labels(self):
        try:
            return {t["id"]: t["label"] for t in self.tags() or []}
        except SonarrError:
            return {}

    # ---- writes
    def set_monitored(self, episode_ids, monitored):
        if not episode_ids:
            return None
        return self._req("PUT", "episode/monitor",
                         body={"episodeIds": list(episode_ids), "monitored": bool(monitored)})

    def ensure_tag(self, label):
        label = label.strip().lower()
        for t in self.tags():
            if t["label"].lower() == label:
                return t["id"]
        return self._req("POST", "tag", body={"label": label})["id"]

    def edit_series(self, series_ids, tag_ids=None, apply_tags="add", quality_profile_id=None):
        body = {"seriesIds": list(series_ids)}
        if tag_ids is not None:
            body["tags"] = list(tag_ids)
            body["applyTags"] = apply_tags
        if quality_profile_id:
            body["qualityProfileId"] = int(quality_profile_id)
        return self._req("PUT", "series/editor", body=body)
