"""Language normalisation, resolution tiers and criteria evaluation."""
import re

# Canonical form is ISO 639-2/B (what Sonarr/MediaInfo/ffprobe mostly emit).
# Each entry: canonical -> (display name, aliases...)
_LANGS = {
    "eng": ("English", "en", "english"),
    "jpn": ("Japanese", "ja", "jp", "japanese"),
    "spa": ("Spanish", "es", "spanish", "español", "espanol", "castilian", "lat", "latino", "es-419"),
    "fre": ("French", "fr", "fra", "french", "français", "francais"),
    "ger": ("German", "de", "deu", "german", "deutsch"),
    "ita": ("Italian", "it", "italian"),
    "por": ("Portuguese", "pt", "portuguese", "pt-br", "brazilian", "pob"),
    "rus": ("Russian", "ru", "russian"),
    "chi": ("Chinese", "zh", "zho", "chinese", "mandarin", "cmn", "cantonese", "yue", "chs", "cht"),
    "kor": ("Korean", "ko", "korean"),
    "ara": ("Arabic", "ar", "arabic"),
    "hin": ("Hindi", "hi", "hindi"),
    "dut": ("Dutch", "nl", "nld", "dutch", "flemish"),
    "swe": ("Swedish", "sv", "swedish"),
    "nor": ("Norwegian", "no", "nb", "nob", "nn", "nno", "norwegian"),
    "dan": ("Danish", "da", "danish"),
    "fin": ("Finnish", "fi", "finnish"),
    "pol": ("Polish", "pl", "polish"),
    "cze": ("Czech", "cs", "ces", "czech"),
    "slo": ("Slovak", "sk", "slk", "slovak"),
    "hun": ("Hungarian", "hu", "hungarian"),
    "gre": ("Greek", "el", "ell", "greek"),
    "tur": ("Turkish", "tr", "turkish"),
    "heb": ("Hebrew", "he", "iw", "hebrew"),
    "tha": ("Thai", "th", "thai"),
    "vie": ("Vietnamese", "vi", "vietnamese"),
    "ind": ("Indonesian", "id", "indonesian"),
    "may": ("Malay", "ms", "msa", "malay"),
    "ukr": ("Ukrainian", "uk", "ukrainian"),
    "rum": ("Romanian", "ro", "ron", "romanian"),
    "bul": ("Bulgarian", "bg", "bulgarian"),
    "hrv": ("Croatian", "hr", "croatian"),
    "srp": ("Serbian", "sr", "serbian"),
    "slv": ("Slovenian", "sl", "slovenian"),
    "est": ("Estonian", "et", "estonian"),
    "lav": ("Latvian", "lv", "latvian"),
    "lit": ("Lithuanian", "lt", "lithuanian"),
    "ice": ("Icelandic", "is", "isl", "icelandic"),
    "per": ("Persian", "fa", "fas", "persian", "farsi"),
    "tam": ("Tamil", "ta", "tamil"),
    "tel": ("Telugu", "te", "telugu"),
    "ben": ("Bengali", "bn", "bengali"),
    "fil": ("Filipino", "tl", "tgl", "tagalog", "filipino"),
    "cat": ("Catalan", "ca", "catalan"),
    "baq": ("Basque", "eu", "eus", "basque"),
    "glg": ("Galician", "gl", "galician"),
    "afr": ("Afrikaans", "af", "afrikaans"),
    "zxx": ("No linguistic content", "zxx"),
    "und": ("Undetermined", "", "und", "unknown", "undetermined", "unk", "mis", "mul"),
}

_ALIAS = {}
for code, (name, *aliases) in _LANGS.items():
    _ALIAS[code] = code
    _ALIAS[name.lower()] = code
    for a in aliases:
        _ALIAS[a.lower()] = code


def norm_lang(value):
    """Return the canonical 3-letter code for a language name/code, or the
    lower-cased input when unknown (so unusual codes still compare equal)."""
    if value is None:
        return "und"
    v = str(value).strip().lower()
    if v in _ALIAS:
        return _ALIAS[v]
    base = re.split(r"[-_ (]", v, maxsplit=1)[0]  # "en-us", "english (sdh)"
    return _ALIAS.get(base, v)


def lang_name(code):
    entry = _LANGS.get(code)
    return entry[0] if entry else code


def all_languages():
    return [{"code": c, "name": v[0]} for c, v in sorted(_LANGS.items(), key=lambda kv: kv[1][0])
            if c not in ("und", "zxx")]


def split_lang_string(s):
    """Sonarr returns e.g. 'eng/jpn' or 'English / Japanese'."""
    if not s:
        return []
    parts = re.split(r"\s*[/,|]\s*", str(s))
    return [norm_lang(p) for p in parts if p.strip()]


# ---------------------------------------------------------------- resolution
RES_TIERS = [  # label, rank, min width, min height
    ("2160p", 2160, 3200, 1800),
    ("1440p", 1440, 2400, 1300),
    ("1080p", 1080, 1700, 900),
    ("720p", 720, 1180, 650),
    ("576p", 576, 900, 540),
    ("480p", 480, 0, 0),
]


def res_tier(width, height):
    """Classify by width OR height so letterboxed scope encodes
    (e.g. 1920x800) still count as 1080p."""
    w, h = int(width or 0), int(height or 0)
    if not w and not h:
        return None, 0
    for label, rank, mw, mh in RES_TIERS:
        if label == "480p" or w >= mw or h >= mh:
            return label, rank
    return "480p", 480


def tier_rank(label):
    for l, rank, *_ in RES_TIERS:
        if l == label:
            return rank
    return 0


def parse_res_string(s):
    m = re.match(r"\s*(\d+)\s*x\s*(\d+)", str(s or ""))
    return (int(m.group(1)), int(m.group(2))) if m else (0, 0)


# ------------------------------------------------------------------ criteria
DEFAULT_CRITERIA = {
    "audio_languages": ["eng"],
    "audio_mode": "any",            # any | all
    "require_original_audio": False,
    "undetermined_audio_as": "",    # treat 'und' audio tracks as this language ("" = don't)
    "subtitle_languages": [],
    "subtitle_mode": "any",
    "count_external_subs": True,
    "ignore_forced_subs": True,     # forced-only tracks don't satisfy a subtitle requirement
    "min_resolution": "1080p",      # "" = any
}


def series_kind(series, tag_labels, settings):
    """'anime' if Sonarr's Series Type is Anime, or the series carries one of the
    tags the user treats as anime (default: a tag named 'anime')."""
    if str(series.get("seriesType") or "").lower() == "anime":
        return "anime"
    wanted = {str(t).strip().lower() for t in (settings.get("anime_tags") or []) if str(t).strip()}
    labels = {str(tag_labels.get(t, "")).lower() for t in (series.get("tags") or [])}
    if wanted & labels:
        return "anime"
    return str(series.get("seriesType") or "standard").lower()


def is_undubbed(settings, series_id, series_type):
    """Undubbed applies only to series Sonarr has typed as anime."""
    return (str(series_type or "").lower() == "anime"
            and series_id in set(settings.get("undubbed_series") or []))


def effective_criteria(settings, series_id=None, series_type=None):
    """Criteria for one series. Undubbed anime never had an English (or any
    other) dub, so audio-language rules are skipped. Subtitle rules are skipped
    too unless the user keeps them for undubbed titles."""
    crit = dict(settings["criteria"])
    if is_undubbed(settings, series_id, series_type):
        crit.update(audio_languages=[], require_original_audio=False)
        if not settings.get("undubbed_require_subs"):
            crit["subtitle_languages"] = []
    return crit


def evaluate(meta, criteria, original_language=None):
    """meta: dict with audio[{lang}], subs[{lang, forced, external}], width, height.
    Returns (passed, [reasons why it failed])."""
    c = {**DEFAULT_CRITERIA, **(criteria or {})}
    reasons = []

    audio = [a["lang"] for a in meta.get("audio", [])]
    und_as = norm_lang(c["undetermined_audio_as"]) if c.get("undetermined_audio_as") else None
    if und_as:
        audio = [und_as if a == "und" else a for a in audio]
    audio_set = set(audio)

    want_audio = [norm_lang(x) for x in c["audio_languages"] if x]
    if want_audio:
        if not audio:
            reasons.append("No audio language info")
        elif c["audio_mode"] == "all":
            missing = [x for x in want_audio if x not in audio_set]
            if missing:
                reasons.append("Missing audio: " + ", ".join(lang_name(x) for x in missing))
        elif not audio_set.intersection(want_audio):
            reasons.append("No audio in: " + ", ".join(lang_name(x) for x in want_audio))

    if c.get("require_original_audio") and original_language:
        ol = norm_lang(original_language)
        if ol not in ("und", "") and ol not in audio_set:
            reasons.append("Missing original-language audio (%s)" % lang_name(ol))

    subs = meta.get("subs", [])
    if not c.get("count_external_subs", True):
        subs = [s for s in subs if not s.get("external")]
    if c.get("ignore_forced_subs", True):
        subs = [s for s in subs if not s.get("forced")]
    sub_set = {s["lang"] for s in subs}
    want_subs = [norm_lang(x) for x in c["subtitle_languages"] if x]
    if want_subs:
        if c["subtitle_mode"] == "all":
            missing = [x for x in want_subs if x not in sub_set]
            if missing:
                reasons.append("Missing subtitles: " + ", ".join(lang_name(x) for x in missing))
        elif not sub_set.intersection(want_subs):
            reasons.append("No subtitles in: " + ", ".join(lang_name(x) for x in want_subs))

    min_res = c.get("min_resolution")
    if min_res:
        label, rank = res_tier(meta.get("width"), meta.get("height"))
        if not label and meta.get("quality_resolution"):
            rank = int(meta["quality_resolution"])
            label = "%dp" % rank
        if not label:
            reasons.append("Resolution unknown")
        elif rank < tier_rank(min_res):
            reasons.append("Resolution %s below %s" % (label, min_res))

    return (not reasons), reasons
