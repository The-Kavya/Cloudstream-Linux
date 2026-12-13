import os
import re
import threading
import urllib.parse
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
import requests

OPENSUBTITLES_API_KEY = "uyBLgFD17MgrYmA0gSXoKllMJBelOYj2"
OPENSUBTITLES_UA = "Cloudstream3 v0.2"
OPENSUBTITLES_HOST = "https://api.opensubtitles.com/api/v1"

_META_CACHE = OrderedDict()
_META_LOCK = threading.Lock()
_PERSON_IMG_CACHE = {}
_SKIP_CACHE = OrderedDict()
_SKIP_LOCK = threading.Lock()
_SUGGEST_CACHE = OrderedDict()
_SUGGEST_LOCK = threading.Lock()


def fetch_search_suggestions(query: str, limit: int = 8) -> list:
    """Fetch fast autocomplete suggestions concurrently from Cinemeta, AniList, Google Suggest, and IMDb."""
    q = (query or "").strip()
    if len(q) < 2:
        return []
    key = q.lower()
    with _SUGGEST_LOCK:
        if key in _SUGGEST_CACHE:
            _SUGGEST_CACHE.move_to_end(key)
            return list(_SUGGEST_CACHE[key])[:limit]

    ff_ua = "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0"
    encoded_q = urllib.parse.quote(q)

    def fetch_cinemeta() -> list:
        out = []
        for kind, kind_lbl in (("movie", "Movie"), ("series", "Series")):
            try:
                r = requests.get(
                    f"https://v3-cinemeta.strem.io/catalog/{kind}/top/search={encoded_q}.json",
                    headers={"User-Agent": ff_ua},
                    timeout=2.8,
                )
                if r.status_code == 200:
                    for item in (r.json().get("metas") or [])[:4]:
                        title = (item.get("name") or "").strip()
                        yr = str(item.get("releaseInfo") or "").split("-")[0].strip()
                        if title:
                            meta = f"{yr} • {kind_lbl}" if yr else kind_lbl
                            out.append({"title": title, "meta": meta, "source": "suggest"})
            except Exception:
                pass
        return out

    def fetch_anilist_fast() -> list:
        out = []
        try:
            gql = """
            query ($search: String) {
              Page(page: 1, perPage: 5) {
                media(search: $search, sort: POPULARITY_DESC) {
                  title { userPreferred english romaji }
                  seasonYear
                  format
                }
              }
            }
            """
            r = requests.post(
                "https://graphql.anilist.co",
                json={"query": gql, "variables": {"search": q}},
                headers={"User-Agent": ff_ua},
                timeout=2.8,
            )
            if r.status_code == 200:
                for m in (r.json().get("data", {}).get("Page", {}).get("media") or []):
                    t_obj = m.get("title") or {}
                    title = (t_obj.get("english") or t_obj.get("userPreferred") or t_obj.get("romaji") or "").strip()
                    if title:
                        parts = []
                        if m.get("seasonYear"):
                            parts.append(str(m["seasonYear"]))
                        if m.get("format"):
                            parts.append(str(m["format"]).replace("_", " ").title())
                        out.append({"title": title, "meta": " • ".join(parts), "source": "suggest"})
        except Exception:
            pass
        return out

    def fetch_google_suggest() -> list:
        out = []
        try:
            r = requests.get(
                "https://suggestqueries.google.com/complete/search",
                params={"client": "firefox", "q": q},
                headers={"User-Agent": ff_ua},
                timeout=2.5,
            )
            if r.status_code == 200:
                arr = r.json()
                if isinstance(arr, list) and len(arr) > 1 and isinstance(arr[1], list):
                    for term in arr[1]:
                        t = str(term or "").strip()
                        if t and t.lower() != key:
                            out.append({"title": t, "meta": "", "source": "suggest"})
        except Exception:
            pass
        return out

    def fetch_imdb() -> list:
        out = []
        first = key[0] if ("a" <= key[0] <= "z" or "0" <= key[0] <= "9") else "x"
        imdb_q = urllib.parse.quote(key.replace(" ", "_"))
        qid_labels = {"movie": "Movie", "tvSeries": "Series", "tvMiniSeries": "Mini Series", "tvMovie": "TV Movie"}
        try:
            r = requests.get(
                f"https://v3.sg.media-imdb.com/suggestion/{first}/{imdb_q}.json",
                headers={"User-Agent": ff_ua},
                timeout=2.5,
            )
            if r.status_code == 200:
                for item in (r.json().get("d") or [])[:5]:
                    title = (item.get("l") or "").strip()
                    item_id = str(item.get("id") or "")
                    qid = str(item.get("qid") or "")
                    if title and item_id.startswith("tt"):
                        parts = [str(item["y"])] if item.get("y") else []
                        if qid in qid_labels:
                            parts.append(qid_labels[qid])
                        out.append({"title": title, "meta": " • ".join(parts), "source": "suggest"})
        except Exception:
            pass
        return out

    with ThreadPoolExecutor(max_workers=4) as pool:
        f_cm = pool.submit(fetch_cinemeta)
        f_al = pool.submit(fetch_anilist_fast)
        f_gs = pool.submit(fetch_google_suggest)
        f_im = pool.submit(fetch_imdb)
        combined = f_im.result()[:3] + f_cm.result()[:4] + f_al.result()[:3] + f_gs.result()[:6]

    results = []
    seen = set()
    for it in combined:
        tl = it["title"].lower()
        if tl not in seen:
            seen.add(tl)
            results.append(it)
            if len(results) >= limit:
                break

    if results:
        with _SUGGEST_LOCK:
            _SUGGEST_CACHE[key] = list(results)
            while len(_SUGGEST_CACHE) > 120:
                _SUGGEST_CACHE.popitem(last=False)
    return results[:limit]


def search_opensubtitles(query: str, lang: str = "en", season: int = None, episode: int = None, year: int = None):
    headers = {"User-Agent": OPENSUBTITLES_UA, "Api-Key": OPENSUBTITLES_API_KEY}
    params = {"query": query}
    if lang:
        params["languages"] = lang
    if season:
        params["season_number"] = int(season)
    if episode:
        params["episode_number"] = int(episode)
    if year:
        params["year"] = int(year)

    r = requests.get(f"{OPENSUBTITLES_HOST}/subtitles", headers=headers, params=params, timeout=15)
    r.raise_for_status()
    out = []
    for item in r.json().get("data", []):
        attr = item.get("attributes") or {}
        files = attr.get("files") or []
        if not files:
            continue
        f0 = files[0]
        out.append(
            {
                "id": f0.get("file_id"),
                "name": attr.get("release") or f0.get("file_name") or query,
                "lang": attr.get("language") or lang,
                "downloads": attr.get("download_count") or 0,
            }
        )
    return out


def download_opensubtitle(file_id: int, dest_path: str, token: str = "") -> str:
    headers = {
        "User-Agent": OPENSUBTITLES_UA,
        "Api-Key": OPENSUBTITLES_API_KEY,
        "Content-Type": "application/json",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    r = requests.post(f"{OPENSUBTITLES_HOST}/download", headers=headers, json={"file_id": file_id}, timeout=15)
    r.raise_for_status()
    link = r.json().get("link")
    if not link:
        raise RuntimeError("No download link returned from OpenSubtitles")
    sub_r = requests.get(link, timeout=20)
    sub_r.raise_for_status()
    os.makedirs(os.path.dirname(dest_path), exist_ok=True)
    with open(dest_path, "wb") as f:
        f.write(sub_r.content)
    return dest_path


def search_anilist(query: str):
    gql = """
    query ($search: String) {
      Page(page: 1, perPage: 15) {
        media(search: $search, type: ANIME) {
          id
          title { romaji english userPreferred }
          episodes
          averageScore
          seasonYear
          status
          coverImage { large }
          description(asHtml: false)
        }
      }
    }
    """
    r = requests.post("https://graphql.anilist.co", json={"query": gql, "variables": {"search": query}}, timeout=15)
    r.raise_for_status()
    return r.json().get("data", {}).get("Page", {}).get("media", [])


def anilist_viewer(token: str):
    gql = "query { Viewer { id name avatar { medium } } }"
    r = requests.post(
        "https://graphql.anilist.co",
        headers={"Authorization": f"Bearer {token}"},
        json={"query": gql},
        timeout=15,
    )
    r.raise_for_status()
    return r.json().get("data", {}).get("Viewer")


def anilist_user_list(token: str, user_id: int):
    gql = """
    query ($userId: Int) {
      MediaListCollection(userId: $userId, type: ANIME) {
        lists {
          name
          status
          entries {
            progress
            score
            status
            media {
              id
              title { userPreferred romaji english }
              episodes
              coverImage { large }
            }
          }
        }
      }
    }
    """
    r = requests.post(
        "https://graphql.anilist.co",
        headers={"Authorization": f"Bearer {token}"},
        json={"query": gql, "variables": {"userId": user_id}},
        timeout=15,
    )
    r.raise_for_status()
    return r.json().get("data", {}).get("MediaListCollection", {}).get("lists", [])


def anilist_update_progress(token: str, media_id: int, status: str = "CURRENT", progress: int = 0):
    gql = """
    mutation ($mediaId: Int, $status: MediaListStatus, $progress: Int) {
      SaveMediaListEntry(mediaId: $mediaId, status: $status, progress: $progress) {
        id
        status
        progress
      }
    }
    """
    r = requests.post(
        "https://graphql.anilist.co",
        headers={"Authorization": f"Bearer {token}"},
        json={"query": gql, "variables": {"mediaId": media_id, "status": status, "progress": progress}},
        timeout=15,
    )
    r.raise_for_status()
    return r.json().get("data", {}).get("SaveMediaListEntry")


_ANILIST_ID_CACHE = {}


def sync_episode_to_anilist(token: str, meta: dict) -> bool:
    """Resolve AniList media id from metadata and update episode watch progress."""
    tok = (token or "").strip()
    if not tok or not isinstance(meta, dict):
        return False
    ep_raw = meta.get("episode")
    if ep_raw is None:
        return False
    try:
        ep_num = int(ep_raw)
    except Exception:
        return False
    if ep_num <= 0:
        return False

    media_id = None
    sync_data = meta.get("sync_data") or {}
    if isinstance(sync_data, dict):
        for k, v in sync_data.items():
            kl = str(k).lower()
            if "anilist" in kl and v is not None:
                m = re.search(r"(\d+)", str(v))
                if m:
                    media_id = int(m.group(1))
                    break

    title = (meta.get("title") or "").strip()
    if media_id is None and title:
        clean_t = _clean_search_title(title)
        ck = clean_t.lower()
        if ck in _ANILIST_ID_CACHE:
            media_id = _ANILIST_ID_CACHE[ck]
        else:
            try:
                hits = search_anilist(clean_t)
                for h in (hits or []):
                    t_obj = h.get("title") or {}
                    cands = [str(t_obj.get(x) or "").lower() for x in ("english", "userPreferred", "romaji")]
                    if any(ck == c or ck in c for c in cands if c):
                        media_id = int(h["id"])
                        _ANILIST_ID_CACHE[ck] = media_id
                        break
            except Exception:
                return False

    if not media_id:
        return False
    try:
        anilist_update_progress(tok, media_id=int(media_id), status="CURRENT", progress=ep_num)
        return True
    except Exception:
        return False



def _extract_imdb_id(sync_data: dict) -> str:
    if not isinstance(sync_data, dict):
        return ""
    for val in sync_data.values():
        if isinstance(val, str):
            m = re.search(r"(tt\d{6,})", val)
            if m:
                return m.group(1)
    return ""


def _clean_search_title(name: str) -> str:
    txt = re.sub(r"\((?:19|20)\d{2}\)|\[(?:sub|dub|hd|cam|hindi|eng|dual).*?\]", "", name or "", flags=re.I)
    txt = re.sub(r"\b(?:season|part|vol)\s*\d+\b", "", txt, flags=re.I)
    return re.sub(r"\s+", " ", txt).strip(" -:")


def _parse_year(val) -> int:
    if isinstance(val, int) and 1900 <= val <= 2100:
        return val
    m = re.search(r"(19\d{2}|20\d{2})", str(val or ""))
    return int(m.group(1)) if m else 0


def _merge_actors(existing: list, additions: list) -> list:
    out = []
    by_name = {}
    for item in (existing or []):
        nm = (item.get("name") or "").strip()
        if not nm:
            continue
        copy = dict(item)
        out.append(copy)
        by_name[nm.lower()] = copy

    for add in (additions or []):
        nm = (add.get("name") or "").strip()
        if not nm:
            continue
        key = nm.lower()
        if key in by_name:
            cur = by_name[key]
            if not cur.get("image") and add.get("image"):
                cur["image"] = add["image"]
            if not cur.get("role") and add.get("role"):
                cur["role"] = add["role"]
            if not cur.get("voiceActor") and add.get("voiceActor"):
                cur["voiceActor"] = add["voiceActor"]
        else:
            copy = dict(add)
            out.append(copy)
            by_name[key] = copy
    return out


def _fetch_cinemeta_meta(imdb_id: str, kind: str, title: str, year: int) -> dict:
    meta_type = "movie" if kind == "movie" else "series"
    cand_id = imdb_id
    if not cand_id and title:
        q = urllib.parse.quote(_clean_search_title(title))
        types = ["movie", "series"] if meta_type == "movie" else ["series", "movie"]
        for t in types:
            r = requests.get(f"https://v3-cinemeta.strem.io/catalog/{t}/top/search={q}.json", timeout=5)
            if not r.ok:
                continue
            metas = r.json().get("metas") or []
            if not metas:
                continue
            pick = metas[0]
            if year:
                for m in metas[:6]:
                    if _parse_year(m.get("releaseInfo") or m.get("year")) == year:
                        pick = m
                        break
            cand_id = pick.get("imdb_id") or pick.get("id") or ""
            meta_type = t
            if cand_id:
                break
    if not cand_id:
        return {}
    r = requests.get(f"https://v3-cinemeta.strem.io/meta/{meta_type}/{cand_id}.json", timeout=5)
    if not r.ok:
        return {}
    m = r.json().get("meta") or {}
    actors = []
    for d in (m.get("director") or [])[:4]:
        actors.append({"name": d, "image": None, "role": "Director", "voiceActor": None})
    for w in (m.get("writer") or [])[:2]:
        actors.append({"name": w, "image": None, "role": "Writer", "voiceActor": None})
    for c in (m.get("cast") or [])[:12]:
        actors.append({"name": c, "image": None, "role": "Cast", "voiceActor": None})

    ep_dates = {}
    for v in (m.get("videos") or []):
        s = v.get("season")
        e = v.get("episode") or v.get("number")
        rel = v.get("released") or v.get("firstAired")
        if e is not None and rel:
            ep_dates[(int(s) if s is not None else 1, int(e))] = rel
            ep_dates.setdefault((0, int(e)), rel)

    rating = None
    try:
        if m.get("imdbRating"):
            rating = float(m["imdbRating"])
    except Exception:
        pass

    trailers = []
    for tr in (m.get("trailers") or []):
        yt = (tr.get("source") or "").strip() if isinstance(tr, dict) else ""
        if yt:
            trailers.append({"url": f"https://www.youtube.com/watch?v={yt}", "referer": "https://www.youtube.com/", "headers": {}, "raw": False})
    for ts in (m.get("trailerStreams") or []):
        yt = (ts.get("ytId") or "").strip() if isinstance(ts, dict) else ""
        if yt:
            trailers.append({"url": f"https://www.youtube.com/watch?v={yt}", "referer": "https://www.youtube.com/", "headers": {}, "raw": False})

    return {
        "backgroundPosterUrl": m.get("background") or "",
        "imdbRating": rating,
        "year": _parse_year(m.get("releaseInfo") or m.get("year")),
        "tags": m.get("genres") or [],
        "actors": actors,
        "ep_dates": ep_dates,
        "trailers": trailers,
    }


def _fetch_tvmaze_meta(title: str) -> dict:
    q = urllib.parse.quote(_clean_search_title(title))
    r = requests.get(
        f"https://api.tvmaze.com/singlesearch/shows?q={q}&embed[]=cast&embed[]=crew&embed[]=episodes",
        timeout=5,
    )
    if not r.ok:
        return {}
    s = r.json() or {}
    emb = s.get("_embedded") or {}
    actors = []
    for cw in (emb.get("crew") or [])[:8]:
        person = cw.get("person") or {}
        if person.get("name"):
            actors.append(
                {
                    "name": person["name"],
                    "image": (person.get("image") or {}).get("medium"),
                    "role": cw.get("type") or "Crew",
                    "voiceActor": None,
                }
            )
    for cs in (emb.get("cast") or [])[:14]:
        person = cs.get("person") or {}
        char = cs.get("character") or {}
        if person.get("name"):
            actors.append(
                {
                    "name": person["name"],
                    "image": (person.get("image") or {}).get("medium"),
                    "role": char.get("name") or "Cast",
                    "voiceActor": None,
                }
            )
    ep_dates = {}
    for ep in (emb.get("episodes") or []):
        se = ep.get("season")
        nm = ep.get("number")
        ad = ep.get("airdate")
        if nm is not None and ad:
            ep_dates[(int(se) if se is not None else 1, int(nm))] = ad
            ep_dates.setdefault((0, int(nm)), ad)
    return {
        "backgroundPosterUrl": (s.get("image") or {}).get("original") or "",
        "score": (s.get("rating") or {}).get("average"),
        "year": _parse_year(s.get("premiered")),
        "tags": s.get("genres") or [],
        "actors": actors,
        "ep_dates": ep_dates,
    }


def _fetch_anilist_meta(title: str, year: int = 0) -> dict:
    gql = """
    query ($search: String) {
      Media(search: $search, type: ANIME) {
        bannerImage
        genres
        averageScore
        startDate { year }
        trailer { id site }
        characters(sort: ROLE, perPage: 12) {
          edges {
            role
            node { name { full } image { medium } }
            voiceActors(language: JAPANESE, sort: RELEVANCE) {
              name { full }
              image { medium }
            }
          }
        }
        staff(sort: RELEVANCE, perPage: 8) {
          edges {
            role
            node { name { full } image { medium } }
          }
        }
      }
    }
    """
    r = requests.post(
        "https://graphql.anilist.co",
        json={"query": gql, "variables": {"search": _clean_search_title(title)}},
        timeout=5,
    )
    if not r.ok:
        return {}
    m = (r.json().get("data") or {}).get("Media") or {}
    actors = []
    for edge in (m.get("staff") or {}).get("edges") or []:
        node = edge.get("node") or {}
        nm = (node.get("name") or {}).get("full")
        if nm:
            actors.append(
                {
                    "name": nm,
                    "image": (node.get("image") or {}).get("medium"),
                    "role": edge.get("role") or "Crew",
                    "voiceActor": None,
                }
            )
    for edge in (m.get("characters") or {}).get("edges") or []:
        node = edge.get("node") or {}
        vas = edge.get("voiceActors") or []
        va = vas[0] if vas else {}
        nm = (node.get("name") or {}).get("full")
        if nm:
            actors.append(
                {
                    "name": nm,
                    "image": (va.get("image") or {}).get("medium") or (node.get("image") or {}).get("medium"),
                    "role": (edge.get("role") or "Character").title(),
                    "voiceActor": (va.get("name") or {}).get("full"),
                }
            )
    avg = m.get("averageScore")
    tr_obj = m.get("trailer") or {}
    tr_list = []
    if tr_obj.get("id") and str(tr_obj.get("site") or "").lower() == "youtube":
        tr_list.append({"url": f"https://www.youtube.com/watch?v={tr_obj['id']}", "referer": "https://www.youtube.com/", "headers": {}, "raw": False})
    return {
        "backgroundPosterUrl": m.get("bannerImage") or "",
        "score": (float(avg) / 10.0) if avg else None,
        "year": (m.get("startDate") or {}).get("year") or 0,
        "tags": m.get("genres") or [],
        "actors": actors,
        "ep_dates": {},
        "trailers": tr_list,
    }


def _fetch_person_image(name: str) -> str:
    clean = (name or "").strip()
    if not clean:
        return ""
    key = clean.lower()
    with _META_LOCK:
        if key in _PERSON_IMG_CACHE:
            return _PERSON_IMG_CACHE[key]
    img_url = ""
    try:
        ch = key[0] if key[0].isalnum() else "x"
        q = urllib.parse.quote(clean)
        r = requests.get(
            f"https://v3.sg.media-imdb.com/suggestion/{ch}/{q}.json",
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=4,
        )
        if r.ok:
            for item in (r.json().get("d") or []):
                if str(item.get("id") or "").startswith("nm") and (item.get("i") or {}).get("imageUrl"):
                    img_url = item["i"]["imageUrl"]
                    break
    except Exception:
        pass
    if not img_url:
        try:
            slug = urllib.parse.quote(clean.replace(" ", "_"))
            r = requests.get(
                f"https://en.wikipedia.org/api/rest_v1/page/summary/{slug}",
                headers={"User-Agent": "CloudStreamLinux/1.0"},
                timeout=4,
            )
            if r.ok:
                img_url = (r.json().get("thumbnail") or {}).get("source") or ""
        except Exception:
            pass
    with _META_LOCK:
        if len(_PERSON_IMG_CACHE) > 250:
            _PERSON_IMG_CACHE.clear()
        _PERSON_IMG_CACHE[key] = img_url
    return img_url


def _fill_missing_person_images(actors: list) -> None:
    targets = [a for a in (actors or [])[:12] if a.get("name") and not a.get("image")]
    if not targets:
        return
    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = [(a, pool.submit(_fetch_person_image, a["name"])) for a in targets]
        for a, fut in futs:
            try:
                url = fut.result(timeout=5)
                if url:
                    a["image"] = url
            except Exception:
                pass


def enrich_media_metadata(data: dict) -> bool:
    """Fill missing backdrop, IMDb rating, categories, crew/cast photos, and episode air dates."""
    if not isinstance(data, dict) or not data.get("name"):
        return False

    cache_key = data.get("uniqueUrl") or f"{data.get('apiName')}:{data.get('name')}"
    with _META_LOCK:
        cached = _META_CACHE.get(cache_key)
        if cached is not None:
            _META_CACHE.move_to_end(cache_key)
            return _apply_enriched(data, cached)

    eps = data.get("episodes") or []
    needs_dates = any(not ep.get("date") for ep in eps)
    actors = data.get("actors") or []
    needs_actors = (not actors) or any(not a.get("image") for a in actors[:8])
    needs_any = (
        not data.get("backgroundPosterUrl")
        or not data.get("imdbRating")
        or not data.get("tags")
        or not data.get("year")
        or not data.get("trailers")
        or needs_actors
        or needs_dates
    )
    if not needs_any:
        return False

    kind = data.get("kind") or ("anime" if "anime" in (data.get("type") or "").lower() else "series")
    title = data.get("engName") or data.get("name") or ""
    year = _parse_year(data.get("year"))
    imdb_id = _extract_imdb_id(data.get("syncData"))
    merged = {}

    if kind == "anime":
        try:
            merged = _fetch_anilist_meta(title, year)
        except Exception:
            merged = {}

    if (
        not merged.get("imdbRating")
        or not merged.get("backgroundPosterUrl")
        or not merged.get("tags")
        or not merged.get("trailers")
        or (needs_dates and not merged.get("ep_dates"))
    ):
        try:
            cm = _fetch_cinemeta_meta(imdb_id, kind, title, year)
            for k, v in cm.items():
                if not merged.get(k) and v:
                    merged[k] = v
                elif k == "actors" and v:
                    merged["actors"] = _merge_actors(merged.get("actors"), v)
                elif k == "tags" and v and not merged.get("tags"):
                    merged["tags"] = v
        except Exception:
            pass

    if kind in ("series", "anime") and (needs_dates or any(not a.get("image") for a in (merged.get("actors") or [])[:6]) or not merged.get("actors")):
        try:
            tv = _fetch_tvmaze_meta(title)
            if tv:
                if not merged.get("backgroundPosterUrl") and tv.get("backgroundPosterUrl"):
                    merged["backgroundPosterUrl"] = tv["backgroundPosterUrl"]
                if not merged.get("tags") and tv.get("tags"):
                    merged["tags"] = tv["tags"]
                if not merged.get("score") and tv.get("score"):
                    merged["score"] = tv["score"]
                if not merged.get("year") and tv.get("year"):
                    merged["year"] = tv["year"]
                if tv.get("actors"):
                    merged["actors"] = _merge_actors(merged.get("actors"), tv["actors"])
                if tv.get("ep_dates"):
                    merged.setdefault("ep_dates", {}).update({k: v for k, v in tv["ep_dates"].items() if k not in merged.get("ep_dates", {})})
        except Exception:
            pass

    combined_actors = _merge_actors(data.get("actors"), merged.get("actors"))
    if combined_actors:
        _fill_missing_person_images(combined_actors)
        merged["actors"] = combined_actors

    with _META_LOCK:
        _META_CACHE[cache_key] = merged
        while len(_META_CACHE) > 80:
            _META_CACHE.popitem(last=False)

    return _apply_enriched(data, merged)


def _apply_enriched(data: dict, meta: dict) -> bool:
    if not meta:
        return False
    changed = False
    if not data.get("backgroundPosterUrl") and meta.get("backgroundPosterUrl"):
        data["backgroundPosterUrl"] = meta["backgroundPosterUrl"]
        changed = True
    if not data.get("imdbRating") and meta.get("imdbRating"):
        data["imdbRating"] = meta["imdbRating"]
        changed = True
    if not data.get("score") and (meta.get("imdbRating") or meta.get("score")):
        data["score"] = meta.get("imdbRating") or meta.get("score")
        changed = True
    if not data.get("year") and meta.get("year"):
        data["year"] = meta["year"]
        changed = True
    if not data.get("tags") and meta.get("tags"):
        data["tags"] = list(meta["tags"])
        changed = True
    if not data.get("trailers") and meta.get("trailers"):
        data["trailers"] = list(meta["trailers"])
        changed = True
    if meta.get("actors"):
        merged_actors = _merge_actors(data.get("actors"), meta["actors"])
        if merged_actors != (data.get("actors") or []):
            data["actors"] = merged_actors
            changed = True
    ep_dates = meta.get("ep_dates") or {}
    if ep_dates and data.get("episodes"):
        for idx, ep in enumerate(data["episodes"]):
            if not ep.get("date"):
                s = ep.get("season")
                e = ep.get("episode") if ep.get("episode") is not None else (idx + 1)
                found = ep_dates.get((int(s) if s is not None else 1, int(e))) or ep_dates.get((0, int(e)))
                if found:
                    ep["date"] = found
                    changed = True
    return changed


def _lookup_ids_for_skip(title: str, kind: str, media_type: str, year: int, sync_data: dict) -> tuple:
    imdb_id = _extract_imdb_id(sync_data)
    tmdb_id = ""
    mal_id = ""
    if isinstance(sync_data, dict):
        for k, v in sync_data.items():
            kl = str(k).lower()
            sval = str(v or "")
            if not mal_id and "mal" in kl:
                m = re.search(r"(\d+)", sval)
                if m:
                    mal_id = m.group(1)
            elif not mal_id and isinstance(v, str) and "myanimelist.net/anime/" in v:
                m = re.search(r"anime/(\d+)", v)
                if m:
                    mal_id = m.group(1)
            if not tmdb_id and "tmdb" in kl:
                m = re.search(r"(\d+)", sval)
                if m:
                    tmdb_id = m.group(1)

    is_anime = (kind == "anime") or ("anime" in (media_type or "").lower())
    clean_t = _clean_search_title(title)

    # Check AniList for MAL ID even when imdb_id is present (e.g. Naruto played on MovieBox/HDHub4u)
    if not mal_id and clean_t:
        try:
            gql = """
            query ($search: String) {
              Page(page: 1, perPage: 6) {
                media(search: $search, type: ANIME, sort: POPULARITY_DESC) {
                  idMal
                  format
                  title { romaji english userPreferred }
                }
              }
            }
            """
            r = requests.post("https://graphql.anilist.co", json={"query": gql, "variables": {"search": clean_t}}, timeout=5)
            if r.ok:
                items = (r.json().get("data") or {}).get("Page", {}).get("media") or []
                c_low = clean_t.lower()
                best_mal = None
                for media in items:
                    id_mal = media.get("idMal")
                    if not id_mal:
                        continue
                    titles = [str(t).lower() for t in (media.get("title") or {}).values() if t]
                    exact = any(t == c_low for t in titles)
                    close = any(c_low in t or t in c_low for t in titles)
                    is_tv = str(media.get("format") or "").upper() in ("TV", "TV_SHORT", "OVA", "ONA")
                    if exact and is_tv:
                        best_mal = str(id_mal)
                        break
                    if best_mal is None and (close if is_anime else exact):
                        best_mal = str(id_mal)
                if best_mal:
                    mal_id = best_mal
        except Exception:
            pass

    if not imdb_id and clean_t:
        try:
            q = urllib.parse.quote(clean_t)
            cat_types = ["movie", "series"] if kind == "movie" else ["series", "movie"]
            for t in cat_types:
                r = requests.get(f"https://v3-cinemeta.strem.io/catalog/{t}/top/search={q}.json", timeout=5)
                if not r.ok:
                    continue
                metas = r.json().get("metas") or []
                if not metas:
                    continue
                pick = metas[0]
                if year:
                    for m in metas[:6]:
                        if _parse_year(m.get("releaseInfo") or m.get("year")) == year:
                            pick = m
                            break
                cand = pick.get("imdb_id") or pick.get("id") or ""
                if str(cand).startswith("tt"):
                    imdb_id = str(cand)
                    break
        except Exception:
            pass

    return imdb_id, tmdb_id, mal_id


def fetch_skip_stamps(meta: dict, duration_sec: float = 0.0) -> list:
    """Query AniSkip, IntroDB, and TheIntroDB for Intro/Outro/Recap timestamps."""
    if not isinstance(meta, dict):
        return []
    title = (meta.get("title") or "").strip()
    if not title:
        return []
    kind = (meta.get("kind") or "").lower()
    media_type = (meta.get("media_type") or "").lower()
    season = meta.get("season")
    episode = meta.get("episode")
    ep_num = int(episode) if episode is not None else None
    season_num = int(season) if season is not None else (1 if ep_num is not None else None)
    year = _parse_year(meta.get("year"))

    cache_key = (title.lower(), season_num, ep_num, int(duration_sec // 60) if duration_sec else 0)
    with _SKIP_LOCK:
        if cache_key in _SKIP_CACHE:
            _SKIP_CACHE.move_to_end(cache_key)
            return list(_SKIP_CACHE[cache_key])

    imdb_id = meta.get("imdb_id") or ""
    tmdb_id = meta.get("tmdb_id") or ""
    mal_id = meta.get("mal_id") or ""
    if not (imdb_id or mal_id or tmdb_id):
        li, lt, lm = _lookup_ids_for_skip(title, kind, media_type, year, meta.get("sync_data") or {})
        imdb_id = imdb_id or li
        tmdb_id = tmdb_id or lt
        mal_id = mal_id or lm

    stamps = []

    # 1. AniSkip (Anime / OVA via MAL ID; retry without episodeLength if exact match misses)
    if mal_id and ep_num is not None:
        base_q = (
            f"https://api.aniskip.com/v2/skip-times/{mal_id}/{ep_num}"
            f"?types[]=op&types[]=ed&types[]=mixed-op&types[]=mixed-ed&types[]=recap"
        )
        urls_to_try = [f"{base_q}&episodeLength={int(duration_sec)}"] if duration_sec > 0 else []
        urls_to_try.append(base_q)
        for url in urls_to_try:
            try:
                r = requests.get(url, timeout=6)
                if not r.ok:
                    continue
                data = r.json()
                for st in (data.get("results") or []):
                    iv = st.get("interval") or {}
                    st_t = st.get("skipType") or ""
                    label = "Intro" if st_t in ("op", "mixed-op") else ("Outro" if st_t in ("ed", "mixed-ed") else "Recap")
                    s_sec = float(iv.get("startTime") or 0)
                    e_sec = float(iv.get("endTime") or 0)
                    if e_sec > s_sec + 2:
                        stamps.append({"type": label, "start": s_sec, "end": e_sec, "source": "AniSkip"})
                if stamps:
                    break
            except Exception:
                pass

    # 2. IntroDB (TV series / dramas via IMDb ID)
    if not stamps and imdb_id and season_num is not None and ep_num is not None:
        try:
            r = requests.get(
                f"https://api.introdb.app/segments?imdb_id={imdb_id}&season={season_num}&episode={ep_num}",
                timeout=6,
            )
            if r.ok:
                d = r.json() or {}
                for k, label in (("intro", "Intro"), ("recap", "Recap"), ("outro", "Outro")):
                    seg = d.get(k) or {}
                    s_ms = seg.get("start_ms")
                    e_ms = seg.get("end_ms")
                    if s_ms is not None and e_ms is not None and float(e_ms) > float(s_ms) + 2000:
                        stamps.append({"type": label, "start": float(s_ms) / 1000.0, "end": float(e_ms) / 1000.0, "source": "IntroDB"})
        except Exception:
            pass

    # 3. TheIntroDB (Movies / Series / Anime via TMDb or IMDb ID)
    if not stamps and (tmdb_id or imdb_id):
        try:
            id_q = f"tmdb_id={tmdb_id}" if tmdb_id else f"imdb_id={imdb_id}"
            if kind == "movie" or ep_num is None:
                url = f"https://api.theintrodb.org/v4/media?{id_q}"
            else:
                url = f"https://api.theintrodb.org/v4/media?{id_q}&season={season_num or 1}&episode={ep_num}"
            r = requests.get(url, timeout=6)
            if r.ok:
                d = r.json() or {}
                for k, label in (("intro", "Intro"), ("recap", "Recap"), ("credits", "Outro"), ("preview", "Preview")):
                    for seg in (d.get(k) or []):
                        s_ms = seg.get("start_ms")
                        e_ms = seg.get("end_ms")
                        if e_ms is not None and (e_ms > (s_ms or 0) + 2000):
                            stamps.append({"type": label, "start": float(s_ms or 0) / 1000.0, "end": float(e_ms) / 1000.0, "source": "TheIntroDB"})
        except Exception:
            pass

    stamps.sort(key=lambda x: x["start"])
    with _SKIP_LOCK:
        _SKIP_CACHE[cache_key] = list(stamps)
        while len(_SKIP_CACHE) > 80:
            _SKIP_CACHE.popitem(last=False)
    return stamps
