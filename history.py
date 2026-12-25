"""Spotify の再生履歴（Extended Streaming History）を読み、聴いた曲を調べる.

API を呼ばない処理だけを置く。IP アドレスなど、曲の判定に要らない項目は保存しない。
"""
from __future__ import annotations

import json
import re
import unicodedata
import zipfile
from pathlib import Path

# これ以上再生したら「聴いた」とみなす（Spotify が再生1回と数えるのと同じ 30 秒）
HEARD_MS = 30_000

_FILE_RE = re.compile(r"Streaming_History_(Audio|Video)_.*\.json$")
# (feat. X) [ft. X] (with X) は同じ曲とみなす。Remix・Live などの版の表記は残す（別の曲とみなす）
_FEAT_RE = re.compile(r"\s*[(\[](?:feat\.?|ft\.?|featuring|with)(?=[\s.])[^)\]]*[)\]]", re.I)
# 括弧のない「Song feat. B」. 後ろの版の表記（「 - Remix」「(Live)」など）の手前までを外す。
# 「A Feat of Strength」のような曲名を削らないよう、feat・ft は「.」が付く時だけにする
_BARE_FEAT_RE = re.compile(r"\s+(?:-\s+)?(?:feat\.|ft\.|featuring\s)\s*.+?(?=\s+-\s|\s*[(\[]|$)", re.I)
_QUOTES = str.maketrans({"’": "'", "‘": "'", "“": '"', "”": '"'})


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKC", s).translate(_QUOTES)
    return " ".join(s.casefold().split())


def song_key(artist: str, name: str) -> str:
    """同じ曲かを比べるキー（大文字小文字・引用符の形・feat. の有無の違いを無視する）."""
    base = _BARE_FEAT_RE.sub("", _FEAT_RE.sub("", name))
    return f"{_norm(artist)}|{_norm(base if base.strip() else name)}"


def read_records(path: str) -> list[dict]:
    """展開したフォルダか zip から、再生の記録をすべて読む."""
    p = Path(path).expanduser()
    out: list[dict] = []
    if p.is_dir():
        for f in sorted(p.rglob("*.json")):
            if _FILE_RE.search(f.name):
                out += json.loads(f.read_text(encoding="utf-8"))
    elif zipfile.is_zipfile(p):
        with zipfile.ZipFile(p) as z:
            for n in sorted(z.namelist()):
                if _FILE_RE.search(n.rsplit("/", 1)[-1]):
                    out += json.loads(z.read(n).decode("utf-8"))
    else:
        raise ValueError(f"フォルダか zip が見つかりません: {path}")
    if not out:
        raise ValueError(f"Streaming_History_*.json が見つかりません: {path}")
    return out


def summarize(records: list[dict]) -> dict:
    """再生の記録を、曲（Spotify の ID）ごとにまとめる. 完全に同じ記録は1回だけ数える."""
    seen: set[str] = set()
    tracks: dict[str, dict] = {}
    times: list[str] = []
    for r in records:
        uri, name = r.get("spotify_track_uri"), r.get("master_metadata_track_name")
        artist = r.get("master_metadata_album_artist_name")
        if not uri or not name or not artist:
            continue  # ポッドキャストなど
        k = json.dumps(r, sort_keys=True)
        if k in seen:
            continue
        seen.add(k)
        ts = r.get("ts", "")
        times.append(ts)
        t = tracks.setdefault(uri.rsplit(":", 1)[-1],
                              {"artist": artist, "name": name, "plays": 0, "ms": 0, "last": ""})
        ms = r.get("ms_played") or 0
        t["plays"] += ms >= HEARD_MS
        t["ms"] += ms
        t["last"] = max(t["last"], ts)
    return {"first": min(times, default=""), "last": max(times, default=""), "tracks": tracks}


class Heard:
    """聴いた曲の一覧. ID が違っても（シングル版とアルバム版など）、アーティストと曲名が同じなら聴いた曲とみなす."""

    def __init__(self, data: dict | None = None):
        tracks = {i: t for i, t in (data or {}).get("tracks", {}).items() if t["plays"] > 0}
        self.ids = set(tracks)
        self.keys = {song_key(t["artist"], t["name"]) for t in tracks.values()}

    def __bool__(self) -> bool:
        return bool(self.ids)

    def has_song(self, artist: str, name: str) -> bool:
        return song_key(artist, name) in self.keys

    def has_track(self, track: dict) -> bool:
        """Spotify で見つけた曲（artist は「A, B」の形）を聴いたことがあるか."""
        artist = track["artist"]
        # 「Earth, Wind & Fire」のように名前に「, 」が入るアーティストもいるので、全体と先頭の両方で比べる
        return (track["id"] in self.ids or self.has_song(artist, track["name"])
                or self.has_song(artist.split(", ")[0], track["name"]))
