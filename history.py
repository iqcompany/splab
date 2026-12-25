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
# 客演の表記（どれも _norm の後の文字列に使う）。後ろに「 - Live」などが続けば、その手前までを外す
# 括弧つき: (feat. X) [ft. X] (with X)
_FEAT_RE = re.compile(r"\s*[(\[](?:feat\.?|ft\.?|featuring|with)(?=[\s.])([^)\]]*?)(\s-\s[^)\]]*)?[)\]]")
# 括弧なし: Song feat. X。「A Feat of Strength」のような曲名を削らないよう、feat・ft は「.」が付く時だけにする
_BARE_FEAT_RE = re.compile(r"\s+(?:-\s+)?(?:feat\.|ft\.|featuring\s)\s*(.+?)(?=\s+-\s|\s*[(\[]|$)()")
# 客演の名前と版の表記が区切りなしで続く時（feat. X Remix など）は、別の曲とみなして削らない。
# 客演の名前（Sir Mix-A-Lot・Little Mix など）と取り違えないよう、最後に付く時だけにする
_VERSION_RE = re.compile(
    r"\b(?:(?:remix|(?<!little )mix|live|ver\.?|version|edit|acoustic|instrumental|remaster(?:ed)?|demo"
    r"|sped up|slowed(?: down)?(?: ?(?:\+|&|and) ?reverb)?|nightcore)(?: \d{4})?|live (?:at|from|in) .+)$")
_DASH_RE = re.compile(r"\s[‐‑–—―−]\s")  # 前後に空白がある、いろいろな形のダッシュ
_QUOTES = str.maketrans({"’": "'", "‘": "'", "“": '"', "”": '"'})


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKC", s).translate(_QUOTES)
    return " ".join(_DASH_RE.sub(" - ", s).casefold().split())


def _drop_feat(m: re.Match) -> str:
    return m.group(0) if _VERSION_RE.search(m.group(1).strip()) else (m.group(2) or "")


def song_key(artist: str, name: str) -> str:
    """同じ曲かを比べるキー（大文字小文字・全角半角・引用符の形・feat. の有無の違いを無視する）.

    Remix・Live などの版の表記は残す（別の曲とみなす）。
    """
    name = _norm(name)
    base = _BARE_FEAT_RE.sub(_drop_feat, _FEAT_RE.sub(_drop_feat, name)).strip()
    return f"{_norm(artist)}|{base or name}"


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
        if track["id"] in self.ids:
            return True
        # 「Earth, Wind & Fire」のように名前に「, 」が入るアーティストもいるので、
        # 先頭から 1 つずつ区切りを増やして比べる（Earth → Earth, Wind & Fire → …, The Emotions）
        parts = track["artist"].split(", ")
        return any(self.has_song(", ".join(parts[:i]), track["name"]) for i in range(1, len(parts) + 1))
