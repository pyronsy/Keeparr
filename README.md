# Keeparr

A small companion app for Sonarr that checks the technical metadata of every episode file (**audio languages, subtitle languages, resolution**) against rules you set. Files that meet your rules are marked in Sonarr so they stop being upgraded. Files that don't are flagged as needing to be reacquired.

- Lists every file, with filters for series, result, resolution, audio language, subtitle language, monitored state and failure reason
- Two metadata sources: Sonarr's stored media info (no mounts needed) or **ffprobe** on the real files (reads forced flags and sidecar `.srt/.ass` files)
- Previews every Sonarr change before it's made, logs each change, and can undo any of them
- Optional series tag and quality-profile switch when every file in a series passes
- **Sonarr quality profiles**: the Library shows each file's Sonarr quality, custom format (CF) score and whether it's below the profile's cutoff, with filters such as *Passes Keeparr, Sonarr still upgrading*. Downloads can be compared by quality and CF score too.
- **Download folder check**: marks downloads that miss your minimums or are worse than the library copy (for example, a dual-audio episode replaced by a release without the dub). Deletes only after you confirm.
- Optional Sonarr webhook so new downloads are checked right away, plus scheduled full scans
- No Python dependencies (stdlib only). Settings live in `/config/keeparr.db` and are edited in the web UI.

## How "don't upgrade" works

Sonarr has no per-file "upgrade allowed" flag. Upgrade rules live on the quality profile, and that applies to a whole series. What Sonarr *does* respect per episode is **monitoring**: it never searches for or grabs releases for an unmonitored episode, upgrades included. So Keeparr:

1. **Unmonitors** episodes whose file meets your criteria.
2. **Re-monitors** episodes it unmonitored if they stop passing (for example, after you tighten your rules).
3. Optionally **tags** a series and/or **moves it to a quality profile** (such as one with *Upgrades Allowed* off) once every file in it passes.

Episodes that fail are left monitored, so Sonarr keeps looking for a better release. If you re-monitor something by hand and want Keeparr to leave it alone, add the series under **Skip these series**.

## Run it

```yaml
services:
  keeparr:
    image: ghcr.io/pyronsy/keeparr:latest
    container_name: keeparr
    restart: unless-stopped
    ports:
      - "4949:4949"
    volumes:
      - ./config:/config
      - /volume1/media/tv:/tv:ro   # only needed for ffprobe / auto mode
    environment:
      - TZ=America/New_York
```

Open `http://<host>:4949`, then:

1. **Settings → Sonarr**: enter the URL and API key, click *Test connection*, then save.
2. Set your rules (audio/subtitle languages, "any" vs "all", minimum resolution).
3. **Library → Scan library**.
4. **Preview Sonarr changes**, check the list, then click *Apply now*. Or tick individual rows and use *Apply to selected files*.

### Metadata source

| Source | Needs media mounted | Notes |
|---|---|---|
| Sonarr media info | No | Fast. Relies on Sonarr's stored info; external subs come from Sonarr's extra-files list. Forced flags aren't available. |
| ffprobe | Yes | Reads the file itself, including forced flags and sidecar subtitles. Results are cached until the file's size or mtime changes. |
| Auto | Optional | Uses ffprobe when the file is reachable, otherwise Sonarr. |

If Keeparr sees the media at a different path than Sonarr does, add a **path mapping** (Sonarr path → Keeparr path). If you mount it at the same path, you don't need one. **+ Add mapping…** walks you through it in two steps: first pick the folder as Sonarr sees it (browsed through Sonarr's API, with your Sonarr root folders as shortcuts), then the same folder inside Keeparr.

### Rule details

- **Untagged audio counts as**: many older rips leave audio tracks untagged (`und`). Pick a language here to treat those tracks as that language.
- **Original-language audio**: also require audio in the series' original language (from Sonarr v4). Useful for anime that needs both dub and original audio.
- **Forced subtitles**: forced-only tracks (signs and songs) don't count toward a subtitle requirement unless you untick this.
- **Undubbed anime**: series that Sonarr marks as anime (Series Type set to *Anime*, **or** a Sonarr tag listed under Settings → Anime tags, `anime` by default) get an **Anime** tag in the Library and a **Mark undubbed** button (also under Settings → Undubbed anime). Use it for titles that were never made with a dub. For undubbed series the audio language rules (and the original-language rule) are skipped, so a file stops needing reacquiring as soon as it reaches your minimum resolution. Subtitle rules are skipped too, unless you tick *Still apply the subtitle rules to undubbed series*. Series info is re-synced from Sonarr on startup, before every scan, and when you change these settings, so changing a series' type or tags in Sonarr is picked up without a full rescan. The flag can't be set on non-anime series, and the Library has a series-type filter (Anime / Undubbed / Not anime). On the Downloads tab, undubbed series get the same relaxed minimums, but a download that drops a language your library copy actually has is still marked.
- **Resolution** is classed by width *or* height, so a letterboxed 1920×800 encode counts as 1080p.

### Sonarr quality profiles

Keeparr reads your Sonarr quality profiles on every scan.

**Library tab**: the *Sonarr quality* column shows each file's quality (e.g. WEBDL-1080p), its custom format score (hover for the format names), and its status under the series' profile:
- **Cutoff met**: Sonarr won't look for upgrades.
- **Below cutoff · Sonarr upgrading**: the profile allows upgrades and the episode is monitored, so Sonarr keeps searching.
- **Below cutoff · unmonitored** / **Upgrades off in profile**: Sonarr won't upgrade it.

Sonarr's own "cutoff not met" flag is used when it's reported; otherwise Keeparr works it out from the profile (quality below the cutoff, or CF score below the cutoff score). The *Sonarr status* filter has four views: *Sonarr will keep upgrading*, *Sonarr cutoff met*, *Passes Keeparr, Sonarr still upgrading* (the files Keeparr's Apply would unmonitor) and *Fails Keeparr, Sonarr won't upgrade* (files that need a manual search).

**Downloads tab**: a *Quality* column on the Download and Library lines shows the quality and CF score Sonarr gives each. The download's chips turn red when they rank lower than the library copy and green when higher, ranked by the series' quality profile the way Sonarr does it: quality order first, then CF score. Under Settings → Download folder check → *Quality profile*:
- **Show for comparison only** (default): quality doesn't affect the result.
- **Also use them to decide**: a download with lower quality, or the same quality and a lower CF score, is marked for removal; higher quality or a higher CF score counts as an upgrade, like a higher resolution does.

Sonarr works out quality and custom formats from the release name, not the file itself, so a badly named download can rank lower than it deserves. Resolution, audio and subtitles are always read from the file.

### Download folder check

Keeparr can also check files waiting in your download folders, before or alongside Sonarr's import. Add the folders under **Settings → Download folder check** (paths inside the container). Each video file is:

1. **Matched** to its series and episodes with Sonarr's own parser (`/api/v3/parse`), so anime absolute numbering and odd release names work like they do in Sonarr.
2. **Probed with ffprobe** for audio and subtitle languages and resolution.
3. **Checked against your minimum requirements**: the same rules used for the library.
4. **Compared with the library copy** of the same episode. A download is marked if it *drops* an English or native-language audio track, or an English subtitle track, that the library copy has, or if it has a lower resolution. The native language is the series' original language in Sonarr. Dropping any other language is ignored: a release without the library copy's German audio or Spanish subtitles isn't marked. For example, if the library copy of an anime is dual audio (jpn + eng) and a new release has only the Japanese track, it's marked for removal even though it meets your minimums. Whenever a download is compared with a library copy, only English and the native language are considered for **audio**, and only **English** for **subtitles**: other languages, even ones your rules require (such as Spanish subtitles), don't affect the result for that file, including its minimum-requirement checks. New episodes and unmatched files have no library copy to compare against, so the full rules still apply to them and are shown as notes. Set *Languages to compare* to "Only languages listed in my rules" to compare by your rules' languages instead.

Use **+ Add folder…** or **Browse…** to pick folders in a folder browser instead of typing paths. It shows the folders inside the Keeparr container, has shortcuts for common mount points, and warns you if a folder is read-only (meaning files there can be checked but not deleted).

How a download is judged:

| Situation | Result |
|---|---|
| Any covered episode has no file in the library yet | **New episode**: never marked. Any shortfalls against your minimums are shown as notes. |
| Can't be matched to a Sonarr series/episode | **Not matched**: never marked. Shortfalls are shown as notes. |
| Worse than the library copy (drops English/native-language audio or English subtitles, or lower resolution) | **Marked for removal** |
| **Higher resolution** than the library copy, and every required audio/subtitle language it lacks is lacking from the library copy too (e.g. neither copy has English subtitles) | **OK** (resolution upgrade). The shared gap is shown as a note. |
| Higher resolution, but missing a required language that the library copy has | **Marked for removal** |
| Otherwise fails your minimums | **Marked for removal** |
| Otherwise | **OK** |

**Duplicates**: downloads that cover the same episode, including a multi-episode pack overlapping a single episode, get a *Duplicate ×N* badge. The *Duplicate episodes* card and the *Duplicates only* filter list them grouped together, so you can compare them and delete the ones you don't want.

Files are only **marked**. On the **Downloads** tab you can filter by result or reason, use *Select all marked for removal*, untick anything you want to keep, then click **Delete selected…** and confirm. You can also **Keep** a file to take it off the removal list.

Safety rules for deletion:
- Nothing is deleted by scans, schedules, webhooks or *Apply automatically*. Only the confirm dialog can delete.
- Only files Keeparr has checked, strictly inside a configured download folder, can be deleted (paths are resolved, so `..` tricks are refused). A download folder itself is never deleted.
- If a file changed after it was checked (different size or modified time), it's refused until you rescan.
- Folders that contain a partial file (`.part`, `.!qB`…) and files modified within the last few minutes (configurable) are skipped while they're still being written.
- With *Clean up* on, a release folder is removed once its last real video is deleted (leftover `.nfo`, samples and so on). Parent folders are only removed if they're completely empty.
- Every deletion is recorded under Activity.

Notes: if your torrent client is still seeding a file, deleting it on disk will make the torrent show an error, so remove the torrent in the client as well. And if Sonarr's completed download handling imports a file before you review it, Keeparr can't stop that import.

### Webhook

Sonarr → Settings → Connect → **+ Webhook**: enable *On Import*, *On Upgrade*, *On Rename* and *On Episode File Delete*, and paste the URL shown in Keeparr's settings (it includes a secret token). With **Apply automatically** turned on, new downloads are checked and Sonarr is updated without you doing anything.

## Publishing to GHCR

`.github/workflows/docker.yml` builds amd64 and arm64 images and pushes them to `ghcr.io/<owner>/keeparr` on every push to `main` and on `v*` tags. The compose file pulls `ghcr.io/pyronsy/keeparr:latest`.

## Development

```bash
python tests/mock_sonarr.py 8990 &                    # fake Sonarr, API key "testkey"
KEEPARR_CONFIG=./config python -m app.main            # http://localhost:4949
```

API endpoints (JSON): `GET /api/files`, `GET /api/status`, `GET|POST /api/settings`, `POST /api/scan`, `POST /api/apply {"dry_run":true|false,"file_ids":[…]}`, `GET /api/actions`, `POST /api/undo {"action_id":n}`, `POST /api/webhook?token=…`, `GET /api/browse?source=local|sonarr&path=…`, `GET /api/downloads`, `POST /api/downloads/scan`, `POST /api/downloads/dismiss {"paths":[…],"dismissed":true}`, `POST /api/downloads/delete {"paths":[…],"confirm":"DELETE"}`.
