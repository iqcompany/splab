"""Deezer API（キー不要）で、似たアーティストとその人気曲を探す.

Last.fm の API が Pro 会員専用になったため（2026-12）、discover similar はこちらを使う。
"""
import json
import time
import urllib.parse
import urllib.request

BASE = "https://api.deezer.com/"


class DeezerError(Exception):
    pass


def _fetch(path: str, **params) -> dict:
    url = BASE + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    # Accept-Language がないと、アーティスト名がカタカナ（ミューズ など）で返り、Spotify で見つからない
    req = urllib.request.Request(url, headers={"User-Agent": "splab", "Accept-Language": "en"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
    if isinstance(data, dict) and "error" in data:
        err = data["error"]
        msg = err.get("message", "") if isinstance(err, dict) else str(err)
        raise DeezerError(msg or "Deezer error")
    return data


def find_artist(name: str, fetch=_fetch) -> dict | None:
    """名前でアーティストを探す. 名前が一致するもの（大文字小文字は無視）を優先し、なければ先頭."""
    items = fetch("search/artist", q=name, limit=10).get("data", [])
    if not items:
        return None
    key = name.casefold()
    for a in items:
        if a.get("name", "").casefold() == key:
            return a
    return items[0]


def related_artists(artist_id: int, limit: int = 10, fetch=_fetch) -> list[dict]:
    return fetch(f"artist/{artist_id}/related", limit=limit).get("data", [])[:limit]


def top_tracks(artist_id: int, limit: int = 5, fetch=_fetch) -> list[dict]:
    return fetch(f"artist/{artist_id}/top", limit=limit).get("data", [])[:limit]


def artist_radio(artist_id: int, limit: int = 25, fetch=_fetch) -> list[dict]:
    """そのアーティストと、似たアーティストの曲を混ぜた一覧（Deezer のアーティストラジオ）."""
    return fetch(f"artist/{artist_id}/radio", limit=limit).get("data", [])[:limit]


def track_title(t: dict) -> str:
    """曲名. リミックスなどの別バージョンを原曲と同じ名前にしないよう、版の表記を含む title を使う."""
    return t.get("title") or t.get("title_short", "")


def track_artist(t: dict) -> str:
    return (t.get("artist") or {}).get("name", "")


class ArtistCache:
    """名前 → Deezer のアーティスト を覚えておく（同じアーティストを何度も検索しない）."""

    def __init__(self, fetch=_fetch):
        self.fetch = fetch
        self._cache: dict[str, dict | None] = {}

    def find(self, name: str) -> dict | None:
        key = name.casefold()
        if key not in self._cache:
            try:
                self._cache[key] = find_artist(name, fetch=self.fetch)
            except Exception:
                self._cache[key] = None
        return self._cache[key]

    def top_titles(self, name: str, limit: int = 10) -> list[str]:
        a = self.find(name)
        if not a:
            return []
        try:
            return [x for x in (track_title(t) for t in top_tracks(a["id"], limit=limit, fetch=self.fetch)) if x]
        except Exception:
            return []


def similar_tracks(name: str, n_related: int = 10, per_artist: int = 5,
                   exclude_artists: set[str] | None = None,
                   fetch=_fetch, sleep: float = 0.1) -> tuple[dict | None, list[dict]]:
    """name に似たアーティストの人気曲を返す.

    戻り値: (見つかった元のアーティスト, [{"artist", "name", "related"}...])
    exclude_artists（小文字）に入っているアーティストは飛ばす（ほかの元アーティストと重ねないため）。
    """
    src = find_artist(name, fetch=fetch)
    if not src:
        return None, []
    exclude = exclude_artists if exclude_artists is not None else set()
    out = []
    for ra in related_artists(src["id"], limit=n_related, fetch=fetch):
        ra_name = ra.get("name", "")
        if not ra_name or ra_name.casefold() in exclude:
            continue
        exclude.add(ra_name.casefold())
        try:
            tracks = top_tracks(ra["id"], limit=per_artist, fetch=fetch)
        except Exception:
            continue
        for t in tracks:
            title = track_title(t)
            if title:
                out.append({"artist": ra_name, "name": title, "related": ra_name})
        if sleep:
            time.sleep(sleep)
    return src, out
