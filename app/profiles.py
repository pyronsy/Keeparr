"""Sonarr quality profiles: ranking qualities, cutoff and custom format scores.

A profile's `items` are ordered lowest -> highest. An item is either a single
quality or a named group of qualities; every quality in a group shares the
group's rank. `cutoff` is the id of the quality (or group) at which Sonarr
stops upgrading, and `cutoffFormatScore` is the custom format score it also
needs to reach.
"""


def by_id(profiles):
    return {p["id"]: p for p in (profiles or []) if "id" in p}


def _items(profile):
    return (profile or {}).get("items") or []


def rank_table(profile):
    """quality id -> (rank, allowed); also keyed by lower-cased quality name."""
    out = {}
    for i, it in enumerate(_items(profile)):
        members = it.get("items") or [it]
        for sub in members:
            q = sub.get("quality") or {}
            allowed = bool(it.get("allowed")) if it.get("items") else bool(sub.get("allowed"))
            if q.get("id") is not None:
                out[q["id"]] = (i, allowed)
            if q.get("name"):
                out[str(q["name"]).lower()] = (i, allowed)
    return out


def cutoff_rank(profile):
    cut = (profile or {}).get("cutoff")
    for i, it in enumerate(_items(profile)):
        if it.get("items"):
            if it.get("id") == cut:
                return i, it.get("name")
        elif (it.get("quality") or {}).get("id") == cut:
            return i, (it.get("quality") or {}).get("name")
    return None, None


def quality_of(obj):
    """Quality {id, name} from an episode file or a parse result."""
    q = ((obj or {}).get("quality") or {}).get("quality") or {}
    return {"id": q.get("id"), "name": q.get("name")}


def rank_of(profile, quality):
    t = rank_table(profile)
    hit = t.get(quality.get("id"))
    if hit is None and quality.get("name"):
        hit = t.get(str(quality["name"]).lower())
    return hit  # (rank, allowed) or None


def format_names(obj):
    return [c.get("name") for c in ((obj or {}).get("customFormats") or []) if c.get("name")]


def file_info(ep_file, profile):
    """What Sonarr thinks of a library file under its series' profile."""
    q = quality_of(ep_file)
    score = ep_file.get("customFormatScore")
    score = int(score) if isinstance(score, (int, float)) else 0
    r = rank_of(profile, q) if profile else None
    crank, cname = cutoff_rank(profile) if profile else (None, None)
    cut_score = int((profile or {}).get("cutoffFormatScore") or 0)
    upgrade_allowed = bool((profile or {}).get("upgradeAllowed", True))
    if "qualityCutoffNotMet" in ep_file:          # Sonarr's own verdict wins
        not_met = bool(ep_file["qualityCutoffNotMet"])
    elif r is not None and crank is not None:
        not_met = r[0] < crank or score < cut_score
    else:
        not_met = None
    return {
        "quality": q.get("name"), "quality_id": q.get("id"),
        "rank": r[0] if r else None, "allowed": r[1] if r else None,
        "cf_score": score, "custom_formats": format_names(ep_file),
        "profile_id": (profile or {}).get("id"), "profile": (profile or {}).get("name"),
        "cutoff": cname, "cutoff_score": cut_score, "upgrade_allowed": upgrade_allowed,
        "cutoff_not_met": not_met,
    }


def compare(dl_quality, dl_score, lib_info, profile):
    """-1 / 0 / 1 for quality rank and custom format score (download vs library).
    None when either side can't be ranked in this profile."""
    q_cmp = cf_cmp = None
    d = rank_of(profile, dl_quality) if profile and dl_quality.get("name") else None
    l = rank_of(profile, {"id": lib_info.get("quality_id"), "name": lib_info.get("quality")}) if profile else None
    if d and l:
        q_cmp = (d[0] > l[0]) - (d[0] < l[0])
    if dl_score is not None and lib_info.get("cf_score") is not None:
        cf_cmp = (dl_score > lib_info["cf_score"]) - (dl_score < lib_info["cf_score"])
    return q_cmp, cf_cmp
