import argparse
import json
import os
import re
import time
import unicodedata
from urllib.parse import quote

import requests

SESSION = requests.Session()
SESSION.headers.update({
    "User-Agent": "MusicLibraryOrganizer/1.0 (https://github.com/)"
})

LIVE_KEYWORDS = ("live", "לייב", "בהופעה", "הופעה חיה", "מנורה", "קיסריה", "פארק הירקון", "זאפה")
REMIX_KEYWORDS = ("remix", "רמיקס", "רמיקסים", "remixes")
COMPILATION_KEYWORDS = ("various artists", "אמנים שונים", "האוסף", "מיטב", "greatest hits")


def normalize_text(text: str) -> str:
    if not text:
        return ""
    text = unicodedata.normalize("NFKC", text)
    # Remove Hebrew niqqud
    text = re.sub(r"[\u0591-\u05C7]", "", text)
    # Strip Apple Music suffixes
    text = re.sub(r"\s*-\s*(Single|EP)\s*$", "", text, flags=re.IGNORECASE)
    # Unify Hebrew quotes/geresh
    text = text.replace("׳", "'").replace("״", '"').replace("’", "'").replace("“", '"').replace("”", '"')
    # Normalize whitespace and punctuation for matching
    text = re.sub(r"\s+", " ", text).strip().lower()
    return text


def normalize_key(text: str) -> str:
    base = normalize_text(text)
    base = re.sub(r"[^\w\s\u0590-\u05FF]", "", base)
    return re.sub(r"\s+", " ", base).strip()


def request_json(url: str, params: dict | None = None, delay: float = 0.0, max_retries: int = 5) -> dict | None:
    for attempt in range(max_retries):
        if delay > 0:
            time.sleep(delay)
        try:
            resp = SESSION.get(url, params=params, timeout=25)
            if resp.status_code in (403, 429, 503):
                wait = (2 ** attempt) * 2
                print(f"[WARN] HTTP {resp.status_code} on {url}. Waiting {wait}s...")
                time.sleep(wait)
                continue
            resp.raise_for_status()
            data = resp.json()
            # Handle Deezer quota error (HTTP 200 with error.code == 4)
            if isinstance(data, dict) and isinstance(data.get("error"), dict):
                code = data["error"].get("code")
                if code == 4:
                    wait = (2 ** attempt) * 1.5
                    print(f"[WARN] Deezer quota limit. Waiting {wait}s...")
                    time.sleep(wait)
                    continue
                print(f"[WARN] API error from {url}: {data['error']}")
                return None
            return data
        except requests.RequestException as exc:
            wait = (2 ** attempt) * 1.5
            print(f"[WARN] Request failed ({exc}). Retrying in {wait}s...")
            time.sleep(wait)
    return None


def classify_release(title: str, raw_type: str, track_count: int, artist_name: str = "") -> str:
    t_lower = title.lower()
    a_lower = artist_name.lower()

    if any(k in a_lower for k in ("various artists", "אמנים שונים")) or raw_type == "compile":
        return "compilation"
    if any(k in t_lower for k in LIVE_KEYWORDS):
        return "live_album"
    if any(k in t_lower for k in REMIX_KEYWORDS) and track_count > 2:
        return "remix_album"
    if raw_type == "single" or re.search(r"\s-\s*Single\s*$", title, re.IGNORECASE):
        return "single"
    if raw_type == "ep" or re.search(r"\s-\s*EP\s*$", title, re.IGNORECASE):
        return "ep"
    if track_count == 1:
        return "single"
    if 2 <= track_count <= 6 and raw_type != "album":
        return "ep"
    if any(k in t_lower for k in COMPILATION_KEYWORDS):
        return "compilation"
    return "album"


def fetch_itunes(artist_name: str, country: str) -> tuple[dict, list[dict]]:
    print(f"[iTunes] Searching artist '{artist_name}' in store '{country}'...")
    search_data = request_json(
        "https://itunes.apple.com/search",
        params={"term": artist_name, "country": country, "entity": "musicArtist", "limit": 10},
        delay=1.0,
    )
    if not search_data or not search_data.get("results"):
        print("[iTunes] Artist not found.")
        return {}, []

    results = search_data["results"]
    target_key = normalize_key(artist_name)
    chosen = next((r for r in results if normalize_key(r.get("artistName", "")) == target_key), results[0])
    artist_id = chosen["artistId"]
    artist_info = {
        "name": chosen.get("artistName"),
        "itunes_id": artist_id,
        "itunes_url": chosen.get("artistLinkUrl"),
    }
    print(f"[iTunes] Found: {artist_info['name']} (ID: {artist_id})")

    albums_data = request_json(
        "https://itunes.apple.com/lookup",
        params={"id": artist_id, "entity": "album", "country": country, "limit": 200},
        delay=3.2,
    )
    if not albums_data:
        return artist_info, []

    collections = [
        item for item in albums_data.get("results", [])
        if item.get("wrapperType") == "collection"
    ]
    print(f"[iTunes] Found {len(collections)} collections. Fetching tracklists in batches...")

    # Batch lookup to stay well below 20 calls/min and limit=200 items/call
    tracks_by_collection: dict[int, list[dict]] = {}
    batch_ids: list[str] = []
    est_rows = 0

    def flush_batch(ids: list[str]):
        if not ids:
            return
        data = request_json(
            "https://itunes.apple.com/lookup",
            params={"id": ",".join(ids), "entity": "song", "country": country, "limit": 200},
            delay=3.3,
        )
        if not data:
            return
        for row in data.get("results", []):
            if row.get("wrapperType") == "track" and row.get("kind") == "song":
                cid = row.get("collectionId")
                tracks_by_collection.setdefault(cid, []).append({
                    "disc_number": row.get("discNumber", 1),
                    "track_number": row.get("trackNumber", 0),
                    "title": row.get("trackName", "").strip(),
                    "artist": row.get("artistName", "").strip(),
                    "duration_sec": round((row.get("trackTimeMillis") or 0) / 1000),
                })

    for col in collections:
        cid = col["collectionId"]
        tc = col.get("trackCount", 1) + 1
        if batch_ids and (est_rows + tc > 160 or len(batch_ids) >= 15):
            flush_batch(batch_ids)
            batch_ids = []
            est_rows = 0
        batch_ids.append(str(cid))
        est_rows += tc
    flush_batch(batch_ids)

    releases = []
    for col in collections:
        cid = col["collectionId"]
        raw_title = col.get("collectionName", "").strip()
        clean_title = re.sub(r"\s*-\s*(Single|EP)\s*$", "", raw_title, flags=re.IGNORECASE).strip()
        rel_date = (col.get("releaseDate") or "")[:10]
        year = int(rel_date[:4]) if len(rel_date) >= 4 and rel_date[:4].isdigit() else None
        tracks = sorted(
            tracks_by_collection.get(cid, []),
            key=lambda t: (t["disc_number"], t["track_number"]),
        )
        col_artist = col.get("artistName", "")
        rel_type = classify_release(raw_title, "", col.get("trackCount", len(tracks)), col_artist)

        releases.append({
            "source": "apple_music",
            "title": clean_title,
            "raw_title": raw_title,
            "artist": col_artist,
            "type": rel_type,
            "release_date": rel_date,
            "year": year,
            "track_count": len(tracks) or col.get("trackCount", 0),
            "tracks": tracks,
            "url": col.get("collectionViewUrl"),
        })

    return artist_info, releases


def fetch_deezer(artist_name: str) -> tuple[dict, list[dict]]:
    print(f"[Deezer] Searching artist '{artist_name}'...")
    search_data = request_json(
        "https://api.deezer.com/search/artist",
        params={"q": artist_name, "limit": 10},
        delay=0.2,
    )
    if not search_data or not search_data.get("data"):
        print("[Deezer] Artist not found.")
        return {}, []

    results = search_data["data"]
    target_key = normalize_key(artist_name)
    exact = [r for r in results if normalize_key(r.get("name", "")) == target_key]
    chosen = max(exact or results, key=lambda r: r.get("nb_fan", 0))

    artist_id = chosen["id"]
    artist_info = {
        "name": chosen.get("name"),
        "deezer_id": artist_id,
        "deezer_url": chosen.get("link"),
    }
    print(f"[Deezer] Found: {artist_info['name']} (ID: {artist_id})")

    raw_albums = []
    next_url = f"https://api.deezer.com/artist/{artist_id}/albums?limit=100"
    while next_url:
        page = request_json(next_url, delay=0.25)
        if not page:
            break
        raw_albums.extend(page.get("data", []))
        next_url = page.get("next")

    print(f"[Deezer] Found {len(raw_albums)} releases. Fetching tracklists...")
    releases = []
    for item in raw_albums:
        alb_id = item["id"]
        detail = request_json(f"https://api.deezer.com/album/{alb_id}", delay=0.22)
        if not detail:
            continue

        raw_title = detail.get("title", "").strip()
        clean_title = re.sub(r"\s*-\s*(Single|EP)\s*$", "", raw_title, flags=re.IGNORECASE).strip()
        rel_date = detail.get("release_date", "")
        year = int(rel_date[:4]) if len(rel_date) >= 4 and rel_date[:4].isdigit() else None
        alb_artist = (detail.get("artist") or {}).get("name", "")
        tracks_raw = (detail.get("tracks") or {}).get("data", [])

        tracks = []
        for idx, tr in enumerate(tracks_raw, start=1):
            tracks.append({
                "disc_number": tr.get("disk_number", 1),
                "track_number": tr.get("track_position") or idx,
                "title": tr.get("title", "").strip(),
                "artist": (tr.get("artist") or {}).get("name", "").strip(),
                "duration_sec": tr.get("duration", 0),
            })

        rel_type = classify_release(
            raw_title,
            detail.get("record_type", ""),
            len(tracks) or detail.get("nb_tracks", 0),
            alb_artist,
        )

        releases.append({
            "source": "deezer",
            "title": clean_title,
            "raw_title": raw_title,
            "artist": alb_artist,
            "type": rel_type,
            "release_date": rel_date,
            "year": year,
            "track_count": len(tracks),
            "tracks": tracks,
            "url": detail.get("link"),
        })

    return artist_info, releases


def fetch_musicbrainz(artist_name: str) -> list[dict]:
    print(f"[MusicBrainz] Checking release groups for '{artist_name}'...")
    data = request_json(
        "https://musicbrainz.org/ws/2/artist/",
        params={"query": f'artist:"{artist_name}"', "fmt": "json", "limit": 5},
        delay=1.1,
    )
    if not data or not data.get("artists"):
        return []

    mbid = data["artists"][0]["id"]
    rg_data = request_json(
        "https://musicbrainz.org/ws/2/release-group",
        params={"artist": mbid, "fmt": "json", "limit": 100},
        delay=1.1,
    )
    if not rg_data:
        return []

    groups = []
    for rg in rg_data.get("release-groups", []):
        groups.append({
            "title": rg.get("title", ""),
            "primary_type": rg.get("primary-type", ""),
            "secondary_types": rg.get("secondary-types", []),
            "first_release_date": rg.get("first-release-date", ""),
        })
    print(f"[MusicBrainz] Found {len(groups)} release groups.")
    return groups


def merge_releases(itunes_releases: list[dict], deezer_releases: list[dict], mb_groups: list[dict]) -> dict:
    # Build lookup for MusicBrainz secondary types (Live / Remix / Compilation)
    mb_map: dict[str, dict] = {}
    for g in mb_groups:
        mb_map[normalize_key(g["title"])] = g

    merged: dict[tuple[str, str], dict] = {}

    def add_release(rel: dict):
        # Bucket key by (normalized title, broad category)
        broad = "single" if rel["type"] == "single" else "collection"
        key = (normalize_key(rel["title"]), broad)

        # Refine type using MusicBrainz if available
        mb = mb_map.get(normalize_key(rel["title"]))
        if mb:
            sec = [s.lower() for s in mb.get("secondary_types", [])]
            if "live" in sec and rel["type"] == "album":
                rel["type"] = "live_album"
            elif "remix" in sec and rel["type"] == "album":
                rel["type"] = "remix_album"
            elif "compilation" in sec and rel["type"] == "album":
                rel["type"] = "compilation"

        if key not in merged:
            merged[key] = {
                "title": rel["title"],
                "type": rel["type"],
                "year": rel["year"],
                "release_date": rel["release_date"],
                "artist": rel["artist"],
                "track_count": rel["track_count"],
                "tracks": rel["tracks"],
                "sources": [rel["source"]],
                "urls": {rel["source"]: rel["url"]} if rel.get("url") else {},
            }
        else:
            existing = merged[key]
            if rel["source"] not in existing["sources"]:
                existing["sources"].append(rel["source"])
            if rel.get("url"):
                existing["urls"][rel["source"]] = rel["url"]
            # Prefer earlier accurate release date if both exist
            if rel["release_date"] and (not existing["release_date"] or rel["release_date"] < existing["release_date"]):
                existing["release_date"] = rel["release_date"]
                existing["year"] = rel["year"]
            # Prefer fuller tracklist (or Apple Music IL for Hebrew accuracy)
            if len(rel["tracks"]) > len(existing["tracks"]):
                existing["tracks"] = rel["tracks"]
                existing["track_count"] = len(rel["tracks"])
            # Deezer single/ep distinction is often cleaner
            if rel["source"] == "deezer" and existing["type"] == "album" and rel["type"] in ("ep", "single"):
                existing["type"] = rel["type"]

    # Process Apple Music first (best Hebrew titles in IL), then Deezer
    for r in itunes_releases:
        add_release(r)
    for r in deezer_releases:
        add_release(r)

    all_items = list(merged.values())
    all_items.sort(key=lambda x: (x["year"] or 9999, x["release_date"] or "9999-99-99", x["title"]))

    studio_albums = [x for x in all_items if x["type"] == "album"]
    eps = [x for x in all_items if x["type"] == "ep"]
    live_albums = [x for x in all_items if x["type"] == "live_album"]
    remix_albums = [x for x in all_items if x["type"] == "remix_album"]
    compilations = [x for x in all_items if x["type"] == "compilation"]
    singles = [x for x in all_items if x["type"] == "single"]

    # Map every track appearing on a studio album so Claude Code knows if a single belongs to an album
    album_track_index: dict[str, str] = {}
    for alb in studio_albums:
        label = f"{alb['title']} ({alb['year']})" if alb["year"] else alb["title"]
        for tr in alb["tracks"]:
            tkey = normalize_key(tr["title"])
            if tkey and tkey not in album_track_index:
                album_track_index[tkey] = label

    standalone_singles = []
    for s in singles:
        main_title = s["tracks"][0]["title"] if s["tracks"] else s["title"]
        in_album = album_track_index.get(normalize_key(main_title)) or album_track_index.get(normalize_key(s["title"]))
        s["included_in_studio_album"] = in_album
        if not in_album:
            standalone_singles.append(s)

    return {
        "studio_albums": studio_albums,
        "eps": eps,
        "live_albums": live_albums,
        "remix_albums": remix_albums,
        "compilations": compilations,
        "standalone_singles": standalone_singles,
        "all_singles": singles,
    }


def build_markdown(artist_name: str, data: dict) -> str:
    lines = [f"# דיסקוגרפיה: {artist_name}", ""]
    lines.append(f"- נוצר בתאריך: `{data['generated_at_utc']}`")
    lines.append(f"- מקורות: Apple Music (IL), Deezer, MusicBrainz")
    lines.append("")

    def write_album_section(header: str, items: list[dict]):
        lines.append(f"## {header} ({len(items)})")
        lines.append("")
        if not items:
            lines.append("_לא נמצאו פריטים_")
            lines.append("")
            return
        for alb in items:
            yr = alb["year"] or "לא ידוע"
            lines.append(f"### {alb['title']} ({yr})")
            lines.append(f"- תאריך יציאה: `{alb['release_date'] or 'לא ידוע'}` | מקורות: `{', '.join(alb['sources'])}`")
            for tr in alb["tracks"]:
                lines.append(f"  {tr['track_number']}. {tr['title']}")
            lines.append("")

    write_album_section("אלבומי אולפן", data["studio_albums"])
    write_album_section("מיני-אלבומים (EP)", data["eps"])
    write_album_section("אלבומי הופעה חיה (Live)", data["live_albums"])
    write_album_section("אלבומי רמיקסים", data["remix_albums"])

    lines.append(f"## סינגלים עצמאיים (שלא נכללו באלבום אולפן) ({len(data['standalone_singles'])})")
    lines.append("")
    for s in data["standalone_singles"]:
        yr = s["year"] or "לא ידוע"
        lines.append(f"- **{yr}** ({s['release_date'] or '?'}) – {s['title']}")
    lines.append("")

    lines.append(f"## כל הסינגלים (כולל כאלה שנכנסו לאלבום) ({len(data['all_singles'])})")
    lines.append("")
    for s in data["all_singles"]:
        yr = s["year"] or "לא ידוע"
        note = f" *(נכלל באלבום: {s['included_in_studio_album']})*" if s.get("included_in_studio_album") else ""
        lines.append(f"- **{yr}** ({s['release_date'] or '?'}) – {s['title']}{note}")
    lines.append("")

    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description="Fetch reliable artist discography.")
    parser.add_argument("--artist", required=True, help="Artist name")
    parser.add_argument("--country", default="IL", help="Apple Music storefront country code")
    parser.add_argument("--out-dir", default="output", help="Output directory")
    args = parser.parse_args()

    os.makedirs(args.out_dir, exist_ok=True)

    itunes_info, itunes_releases = fetch_itunes(args.artist, args.country)
    deezer_info, deezer_releases = fetch_deezer(args.artist)
    mb_groups = fetch_musicbrainz(args.artist)

    merged = merge_releases(itunes_releases, deezer_releases, mb_groups)

    output_payload = {
        "artist_query": args.artist,
        "country": args.country,
        "generated_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "artist_profiles": {
            "apple_music": itunes_info,
            "deezer": deezer_info,
        },
        **merged,
    }

    json_path = os.path.join(args.out_dir, "discography.json")
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(output_payload, f, ensure_ascii=False, indent=2)

    md_path = os.path.join(args.out_dir, "discography.md")
    with open(md_path, "w", encoding="utf-8") as f:
        f.write(build_markdown(args.artist, output_payload))

    print(f"[DONE] Saved {json_path} and {md_path}")


if __name__ == "__main__":
    main()
