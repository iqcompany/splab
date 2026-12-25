"""SpotifyPlaylistLab - 対話型プレイリスト生成ツール."""

import json
import math
import os
import random
import re
import shlex
import sys
import tempfile
import time
import urllib.parse
import urllib.request
import zipfile
from datetime import date, datetime, timezone, timedelta
from pathlib import Path

import yaml
from dotenv import load_dotenv

import deezer
import history as hist
import seasonal as seas
from spotify_client import get_spotify_client, has_follow_scope, SpotifyAuthError, SpotifyRateLimitError

load_dotenv()
LASTFM_API_KEY = os.environ.get("LASTFM_API_KEY", "")

DATA_DIR = "data"
DATA_FILE = os.path.join(DATA_DIR, "tracks.json")
RULES_DIR = "rules"
HISTORY_FILE = os.path.join(DATA_DIR, "play_history.json")
SEASONAL_STATE_FILE = os.path.join(DATA_DIR, "seasonal_state.json")
SEASONAL_PLAN_FILE = os.path.join(DATA_DIR, "seasonal_plan.json")
SEASONAL_LOCK_FILE = os.path.join(DATA_DIR, "seasonal.lock")

# 状態管理
sp = None
user_id = None
liked_tracks: list[dict] = []
liked_loaded = False  # fetch か load をした（0 曲でも True）
generated: dict[str, list[dict]] = {}  # プレイリスト名 -> 曲リスト


# ── ユーティリティ ──────────────────────────────────────


def ensure_login(interactive: bool = True):
    global sp, user_id
    if sp is None:
        print("Spotify にログイン中...")
        sp = get_spotify_client(interactive=interactive)
        user_id = sp.current_user()["id"]
        print(f"ログイン成功: {user_id}")


def ensure_liked():
    if not liked_tracks:
        print("先に fetch を実行してお気に入り曲を取得してください。")
        return False
    return True


def _fmt_duration(ms: int) -> str:
    s = ms // 1000
    return f"{s // 60}:{s % 60:02d}"


def _print_track(i: int, t: dict):
    dur = _fmt_duration(t.get("duration_ms", 0))
    tags = t.get("tags", [])
    tag_str = f"  [{', '.join(tags[:3])}]" if tags else ""
    print(f"  {i:3d}. {t['artist']} - {t['name']}  ({dur}){tag_str}")


def _save_tracks():
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(liked_tracks, f, ensure_ascii=False, indent=2)


def _build_stats() -> tuple[dict[str, int], dict[str, list[dict]], list[int]]:
    """集計データを構築."""
    artist_count: dict[str, int] = {}
    for t in liked_tracks:
        for a in t["artist"].split(", "):
            artist_count[a] = artist_count.get(a, 0) + 1

    album_tracks: dict[str, list[dict]] = {}
    for t in liked_tracks:
        key = f"{t['artist']} - {t.get('album', '')}"
        album_tracks.setdefault(key, []).append(t)

    return artist_count, album_tracks


# ── プレイリスト名解決 ─────────────────────────────────

_MONTH_NAMES = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN",
                "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]


def _fetch_user_playlists() -> dict[str, str]:
    """自分が所有する Spotify プレイリストを全件取得し、名前 -> ID の辞書を返す.

    同名のプレイリストが複数ある場合は、一覧で先に出てくる方を採用する.
    """
    ensure_login()
    playlists: dict[str, str] = {}
    offset = 0
    while True:
        results = sp.current_user_playlists(limit=50, offset=offset)
        items = results["items"]
        if not items:
            break
        for pl in items:
            if pl["owner"]["id"] == user_id:
                playlists.setdefault(pl["name"], pl["id"])
        offset += 50
    return playlists


def _fetch_user_playlist_names() -> set[str]:
    """ユーザーの Spotify プレイリスト名一覧を取得."""
    return set(_fetch_user_playlists())


def _resolve_playlist_name(base_name: str, existing_names: set[str], is_recent: bool = False) -> str:
    """プレイリスト名を決定. is_recent=True の場合のみ MMM/YYYY サフィックスを付与."""
    if not is_recent:
        return base_name

    jst = timezone(timedelta(hours=9))
    now = datetime.now(jst)
    suffix = f"{_MONTH_NAMES[now.month - 1]}/{now.year}"
    name_with_suffix = f"{base_name} {suffix}"
    return name_with_suffix


def _is_suffixed_name(name: str) -> bool:
    """プレイリスト名が MMM/YYYY サフィックス付きか判定."""
    return bool(re.search(r" [A-Z]{3}/\d{4}$", name))


# ── ルールエンジン ──────────────────────────────────────


def _apply_rule(rule: dict, artist_count: dict, album_tracks: dict) -> list[dict]:
    """ルール1件を適用してマッチ曲リストを返す."""
    rule_type = rule.get("type", "filter")

    if rule_type == "filter":
        return [t for t in liked_tracks if _match_filter(t, rule)]

    elif rule_type == "artist_count":
        min_t = rule.get("min_artist_tracks")
        max_t = rule.get("max_artist_tracks")
        if min_t is not None:
            target = {a for a, c in artist_count.items() if c >= min_t}
            return [t for t in liked_tracks
                    if any(a in target for a in t["artist"].split(", "))]
        elif max_t is not None:
            target = {a for a, c in artist_count.items() if c <= max_t}
            return [t for t in liked_tracks
                    if all(a in target for a in t["artist"].split(", "))]

    elif rule_type == "duration":
        min_min = rule.get("min_minutes")
        max_min = rule.get("max_minutes")
        result = list(liked_tracks)
        if min_min is not None:
            result = [t for t in result if t.get("duration_ms", 0) >= min_min * 60000]
        if max_min is not None:
            result = [t for t in result if t.get("duration_ms", 0) <= max_min * 60000]
        return result

    elif rule_type == "album_count":
        min_t = rule.get("min_album_tracks", 3)
        result = []
        for key, tracks in album_tracks.items():
            if len(tracks) >= min_t:
                result.extend(tracks)
        return result

    return []


def _match_filter(track: dict, rule: dict) -> bool:
    """type: filter 用のマッチ判定."""
    artist_include = rule.get("artist_include", [])
    if artist_include:
        if not any(kw.lower() in track["artist"].lower() for kw in artist_include):
            return False

    artist_exclude = rule.get("artist_exclude", [])
    if artist_exclude:
        if any(kw.lower() in track["artist"].lower() for kw in artist_exclude):
            return False

    name_include = rule.get("name_include", [])
    if name_include:
        if not any(kw.lower() in track["name"].lower() for kw in name_include):
            return False

    album_include = rule.get("album_include", [])
    if album_include:
        if not any(kw.lower() in track.get("album", "").lower() for kw in album_include):
            return False

    dur_min = track.get("duration_ms", 0) / 60000
    if rule.get("min_duration_min") is not None and dur_min < rule["min_duration_min"]:
        return False
    if rule.get("max_duration_min") is not None and dur_min > rule["max_duration_min"]:
        return False

    if "explicit" in rule:
        if track.get("explicit") != rule["explicit"]:
            return False

    tags_include = rule.get("tags_include", [])
    if tags_include:
        track_tags = [t.lower() for t in track.get("tags", [])]
        if not any(tag.lower() in track_tags for tag in tags_include):
            return False

    tags_exclude = rule.get("tags_exclude", [])
    if tags_exclude:
        track_tags = [t.lower() for t in track.get("tags", [])]
        if any(tag.lower() in track_tags for tag in tags_exclude):
            return False

    if rule.get("min_playcount") is not None:
        if track.get("playcount", 0) < rule["min_playcount"]:
            return False

    # added_within_days: お気に入り追加日が N 日以内
    added_within = rule.get("added_within_days")
    if added_within is not None:
        added_at = track.get("added_at", "")
        if added_at:
            try:
                added_dt = datetime.fromisoformat(added_at.replace("Z", "+00:00"))
                jst = timezone(timedelta(hours=9))
                now = datetime.now(jst)
                if (now - added_dt).days > added_within:
                    return False
            except (ValueError, TypeError):
                return False
        else:
            return False

    # released_after: リリース日が指定日以降
    released_after = rule.get("released_after")
    if released_after is not None:
        release_date = track.get("release_date", "")
        if release_date:
            try:
                # release_date は "2024-01-15" or "2024-01" or "2024" 形式
                if len(release_date) == 4:
                    release_date += "-01-01"
                elif len(release_date) == 7:
                    release_date += "-01"
                if release_date < released_after:
                    return False
            except (ValueError, TypeError):
                return False
        else:
            return False

    return True


# ── Last.fm ───────────────────────────────────────────

_lastfm_blocked = False  # レート制限検知後は全コールをスキップ


class RateLimitError(Exception):
    """Last.fm レート制限エラー."""
    pass


def _check_rate_limit(text: str):
    """テキストにレート制限メッセージが含まれていたら RateLimitError を raise."""
    t = text.lower()
    if any(kw in t for kw in ("retry will occur after", "rate/request limit", "rate limit exceeded")):
        global _lastfm_blocked
        _lastfm_blocked = True
        raise RateLimitError(text[:200].strip())


def _lastfm_get(method: str, **params) -> dict:
    """Last.fm API を呼び出す."""
    global _lastfm_blocked
    if _lastfm_blocked:
        raise RateLimitError("Last.fm is rate limited (cached)")

    params.update({"method": method, "api_key": LASTFM_API_KEY, "format": "json"})
    url = "https://ws.audioscrobbler.com/2.0/?" + urllib.parse.urlencode(params)
    try:
        req = urllib.request.Request(url)
        with urllib.request.urlopen(req, timeout=8) as resp:
            raw = resp.read()
            text = raw.decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        if "Pro Required" in body or '"error":33' in body:
            # 2026-12 から、キーの持ち主が Last.fm Pro 会員でないと API を呼べない
            _lastfm_blocked = True
            print("  Last.fm: この API キーでは使えません（Last.fm Pro 会員が必要）。Last.fm を使わずに続けます。")
            raise RateLimitError("Last.fm Pro required")
        _check_rate_limit(body)
        if e.code == 429:
            _lastfm_blocked = True
            raise RateLimitError(f"HTTP 429: {body[:200]}")
        raise
    except Exception as e:
        _check_rate_limit(str(e))
        raise

    # レスポンス本文チェック（JSONパース前）
    _check_rate_limit(text)

    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        # レート制限テキストは _check_rate_limit で既にチェック済み
        # ここに来るのはレート制限以外の不正レスポンス → 通常エラーとして扱う
        raise Exception(f"Last.fm returned non-JSON: {text[:100].strip()}")

    # JSON内のエラーチェック
    if "error" in data:
        msg = data.get("message", "")
        if data.get("error") == 29:
            _lastfm_blocked = True
            raise RateLimitError(msg or "Rate limit exceeded")
        _check_rate_limit(msg)
    # messageフィールドもチェック
    msg = data.get("message", "")
    if isinstance(msg, str):
        _check_rate_limit(msg)

    return data


def _lastfm_track_info(artist: str, track: str) -> tuple[list[str], int]:
    """Last.fm から曲のタグと再生回数を取得. RateLimitError は呼び出し元に伝播."""
    try:
        data = _lastfm_get("track.getInfo", artist=artist, track=track)
        info = data.get("track", {})
        playcount = int(info.get("playcount", 0))
        tags = [t["name"].lower() for t in info.get("toptags", {}).get("tag", [])]
        return tags, playcount
    except RateLimitError:
        raise
    except Exception:
        return [], 0


# ── コマンド実装 ────────────────────────────────────────


def cmd_fetch():
    """お気に入りの曲を Spotify から取得."""
    global liked_tracks, liked_loaded
    ensure_login()

    tracks = []
    offset = 0
    print("お気に入りの曲を取得中...")
    while True:
        results = sp.current_user_saved_tracks(limit=50, offset=offset)
        items = results["items"]
        if not items:
            break
        for item in items:
            t = item["track"]
            tracks.append({
                "id": t["id"],
                "name": t["name"],
                "artist": ", ".join(a["name"] for a in t["artists"]),
                "album": t["album"]["name"],
                "uri": t["uri"],
                "duration_ms": t.get("duration_ms", 0),
                "explicit": t.get("explicit", False),
                "added_at": item.get("added_at", ""),
                "release_date": t.get("album", {}).get("release_date", ""),
            })
        offset += 50
        print(f"  {len(tracks)} 曲取得済み...")

    liked_tracks = tracks
    liked_loaded = True
    _save_tracks()
    print(f"合計 {len(tracks)} 曲を取得・保存しました。")


def cmd_load():
    """保存済みの tracks.json を読み込む."""
    global liked_tracks, liked_loaded
    if not os.path.exists(DATA_FILE):
        print(f"{DATA_FILE} が見つかりません。先に fetch を実行してください。")
        return
    with open(DATA_FILE, encoding="utf-8") as f:
        liked_tracks = json.load(f)
    liked_loaded = True
    print(f"{len(liked_tracks)} 曲を読み込みました。")


def cmd_enrich(args: str):
    """Last.fm からタグ・再生回数を取得して曲データを拡充."""
    if not ensure_liked():
        return
    if not LASTFM_API_KEY:
        print("LASTFM_API_KEY が .env に設定されていません。")
        print("https://www.last.fm/api/account/create で API key を取得してください。")
        return

    # 未取得の曲だけ処理 (force で全曲再取得)
    force = args.strip().lower() == "force" if args else False
    targets = liked_tracks if force else [t for t in liked_tracks if "tags" not in t]

    if not targets:
        print("全曲のタグ情報は取得済みです。(enrich force で再取得)")
        return

    print(f"Last.fm からタグ情報を取得中... ({len(targets)} 曲)")
    enriched = 0
    rate_limited = False
    for i, t in enumerate(targets, 1):
        artist = t["artist"].split(", ")[0]
        if not rate_limited:
            try:
                tags, playcount = _lastfm_track_info(artist, t["name"])
            except RateLimitError:
                print(f"\n  Last.fm レート制限に達しました。残りはスキップします。")
                _save_tracks()
                break
        else:
            break
        t["tags"] = tags
        t["playcount"] = playcount
        enriched += 1

        if i % 50 == 0 or i == len(targets):
            _save_tracks()  # 50曲ごとに途中保存
            print(f"  {i}/{len(targets)} 処理済み...")

        time.sleep(0.2)

    _save_tracks()
    print(f"{enriched} 曲のタグ情報を取得・保存しました。")
    if rate_limited:
        print("  (一部タグ未取得。後で enrich を再実行すると差分取得できます)")

    # タグ集計を表示
    tag_count: dict[str, int] = {}
    for t in liked_tracks:
        for tag in t.get("tags", []):
            tag_count[tag] = tag_count.get(tag, 0) + 1
    top_tags = sorted(tag_count.items(), key=lambda x: -x[1])[:20]
    if top_tags:
        print(f"\n  よく出るタグ (Top 20):")
        for tag, c in top_tags:
            print(f"    {c:3d} 曲  {tag}")


def cmd_liked(args: str):
    """お気に入り曲の一覧を表示. 引数: 表示件数 (デフォルト 20)."""
    if not ensure_liked():
        return
    try:
        n = int(args) if args else 20
    except ValueError:
        n = 20
    print(f"\n--- お気に入り曲 (全 {len(liked_tracks)} 曲中 先頭 {n} 件) ---")
    for i, t in enumerate(liked_tracks[:n], 1):
        _print_track(i, t)
    if len(liked_tracks) > n:
        print(f"  ... 他 {len(liked_tracks) - n} 曲")


def cmd_search(args: str):
    """お気に入り曲をキーワード検索 (曲名・アーティスト名・アルバム名)."""
    if not ensure_liked():
        return
    if not args:
        print("使い方: search <キーワード>")
        return

    keyword = args.lower()
    results = []
    for t in liked_tracks:
        if (keyword in t["name"].lower()
                or keyword in t["artist"].lower()
                or keyword in t.get("album", "").lower()):
            results.append(t)

    print(f"\n--- 検索結果: '{args}' ({len(results)} 曲) ---")
    for i, t in enumerate(results[:30], 1):
        _print_track(i, t)
    if len(results) > 30:
        print(f"  ... 他 {len(results) - 30} 曲")


def cmd_stats():
    """ライブラリの統計情報を表示."""
    if not ensure_liked():
        return

    durs = [t.get("duration_ms", 0) for t in liked_tracks]
    avg_dur = sum(durs) / len(durs) if durs else 0

    artist_count: dict[str, int] = {}
    for t in liked_tracks:
        for a in t["artist"].split(", "):
            artist_count[a] = artist_count.get(a, 0) + 1
    top_artists = sorted(artist_count.items(), key=lambda x: -x[1])[:15]

    dur_buckets = {"~3分": 0, "3~5分": 0, "5~7分": 0, "7分~": 0}
    for d in durs:
        m = d / 60000
        if m < 3:
            dur_buckets["~3分"] += 1
        elif m < 5:
            dur_buckets["3~5分"] += 1
        elif m < 7:
            dur_buckets["5~7分"] += 1
        else:
            dur_buckets["7分~"] += 1

    print(f"\n--- ライブラリ統計 ---")
    print(f"  総曲数: {len(liked_tracks)}")
    print(f"  平均曲長: {_fmt_duration(int(avg_dur))}")
    print(f"  アーティスト数: {len(artist_count)}")
    print(f"  曲長分布:")
    for label, count in dur_buckets.items():
        print(f"    {label}: {count} 曲")
    print(f"\n  よく聴くアーティスト (Top 15):")
    for a, c in top_artists:
        print(f"    {c:3d} 曲  {a}")

    # タグ統計 (enrich済みの場合)
    tag_count: dict[str, int] = {}
    for t in liked_tracks:
        for tag in t.get("tags", []):
            tag_count[tag] = tag_count.get(tag, 0) + 1
    if tag_count:
        top_tags = sorted(tag_count.items(), key=lambda x: -x[1])[:15]
        print(f"\n  よく出るタグ (Top 15):")
        for tag, c in top_tags:
            print(f"    {c:3d} 曲  {tag}")


def cmd_rules():
    """ルールファイルの一覧と内容を表示."""
    paths = sorted(Path(RULES_DIR).glob("*.yaml"))
    auto_dir = Path(RULES_DIR) / "auto"
    auto_paths = sorted(auto_dir.glob("*.yaml")) if auto_dir.exists() else []
    if not paths and not auto_paths:
        print("rules/ ディレクトリにルールファイルがありません。")
        return
    print(f"\n--- generate ルール ({len(paths)} 件) ---")
    for path in paths:
        with open(path, encoding="utf-8") as f:
            rule = yaml.safe_load(f)
        name = rule.get("playlist_name", path.stem)
        desc = rule.get("description", "")
        rtype = rule.get("type", "filter")
        print(f"\n  [{name}] {desc}  (type: {rtype})")

        # type 別パラメータ表示
        if rtype == "filter":
            for key in ("artist_include", "artist_exclude", "name_include", "album_include"):
                if rule.get(key):
                    print(f"    {key}: {', '.join(rule[key])}")
            for key in ("min_duration_min", "max_duration_min", "min_playcount"):
                if rule.get(key) is not None:
                    print(f"    {key}: {rule[key]}")
            for key in ("tags_include", "tags_exclude"):
                if rule.get(key):
                    print(f"    {key}: {', '.join(rule[key])}")
        elif rtype == "artist_count":
            for key in ("min_artist_tracks", "max_artist_tracks"):
                if rule.get(key) is not None:
                    print(f"    {key}: {rule[key]}")
        elif rtype == "duration":
            for key in ("min_minutes", "max_minutes"):
                if rule.get(key) is not None:
                    print(f"    {key}: {rule[key]}")
        elif rtype == "album_count":
            if rule.get("min_album_tracks") is not None:
                print(f"    min_album_tracks: {rule['min_album_tracks']}")

        if rule.get("limit"):
            print(f"    limit: {rule['limit']}")

    if auto_paths:
        print(f"\n--- auto ルール ({len(auto_paths)} 件) ---")
        for path in auto_paths:
            with open(path, encoding="utf-8") as f:
                rule = yaml.safe_load(f)
            name = rule.get("playlist_name", path.stem)
            desc = rule.get("description", "")
            tags = rule.get("tags", rule.get("queries", []))
            limit = rule.get("limit", 50)
            print(f"\n  [{name}] {desc}")
            print(f"    tags: {', '.join(tags)}")
            if rule.get("tags_exclude"):
                print(f"    tags_exclude: {', '.join(rule['tags_exclude'])}")
            if rule.get("artist_exclude"):
                print(f"    artist_exclude: {', '.join(rule['artist_exclude'])}")
            if rule.get("exclude_liked"):
                print(f"    exclude_liked: true")
            for key in ("min_duration_min", "max_duration_min"):
                if rule.get(key) is not None:
                    print(f"    {key}: {rule[key]}")
            print(f"    limit: {limit}")


def cmd_generate(args: str):
    """ルールに基づいてプレイリスト生成. 引数: ルール名 / all."""
    if not ensure_liked():
        return

    paths = sorted(Path(RULES_DIR).glob("*.yaml"))
    rules = []
    for path in paths:
        with open(path, encoding="utf-8") as f:
            rule = yaml.safe_load(f)
        rule["_file"] = path.stem
        rules.append(rule)

    if not rules:
        print("rules/ ディレクトリにルールファイルがありません。")
        return

    if args and args.lower() != "all":
        rules = [r for r in rules if r["_file"] == args or r.get("playlist_name") == args]
        if not rules:
            print(f"ルール '{args}' が見つかりません。rules コマンドで確認してください。")
            return

    existing_names = _fetch_user_playlist_names()
    artist_count, album_tracks = _build_stats()

    for rule in rules:
        is_recent = rule.get("released_after") is not None or rule.get("added_within_days") is not None
        name = _resolve_playlist_name(rule["playlist_name"], existing_names, is_recent=is_recent)
        limit = rule.get("limit")

        matched = _apply_rule(rule, artist_count, album_tracks)
        if limit:
            matched = matched[:limit]

        generated[name] = matched
        print(f"\n[{name}] {len(matched)} 曲がマッチしました。")

        for i, t in enumerate(matched[:10], 1):
            _print_track(i, t)
        if len(matched) > 10:
            print(f"    ... 他 {len(matched) - 10} 曲")

    print(f"\nプレビュー完了。apply コマンドで Spotify に反映できます。")


def cmd_preview(args: str):
    """生成済みプレイリストの全曲を表示. 引数: プレイリスト名."""
    if not generated:
        print("先に generate を実行してください。")
        return
    if args and args in generated:
        tracks = generated[args]
        print(f"\n--- [{args}] 全 {len(tracks)} 曲 ---")
        for i, t in enumerate(tracks, 1):
            _print_track(i, t)
    else:
        print(f"\n--- 生成済みプレイリスト ---")
        for name, tracks in generated.items():
            print(f"  [{name}] {len(tracks)} 曲")
        print("\n詳細を見るには: preview <プレイリスト名>")


def cmd_apply(args: str):
    """生成済みプレイリストを Spotify に反映. 引数: プレイリスト名 / all."""
    if not generated:
        print("先に generate を実行してください。")
        return
    ensure_login()

    targets = {}
    if args and args.lower() != "all":
        if args not in generated:
            print(f"'{args}' は生成されていません。preview で確認してください。")
            return
        targets[args] = generated[args]
    else:
        targets = dict(generated)

    # 確認
    print("\n以下のプレイリストを Spotify に反映します:")
    for name, tracks in targets.items():
        print(f"  [{name}] {len(tracks)} 曲")
    answer = input("\n実行しますか？ (y/n): ").strip().lower()
    if answer not in ("y", "yes"):
        print("キャンセルしました。")
        return

    # 既存プレイリストを全件取得（先頭 50 件だけだと見落として同名を重複作成する）
    existing_playlists = _fetch_user_playlists()

    for name, tracks in targets.items():
        if not tracks:
            print(f"  [{name}] 曲がないためスキップ。")
            continue

        uris = [t["uri"] for t in tracks]

        playlist_id = existing_playlists.get(name)

        if playlist_id:
            # MMM/YYYY サフィックス付き（最近の曲系）→ 追記、それ以外 → 上書き
            if _is_suffixed_name(name):
                existing_uris = set()
                offset = 0
                while True:
                    items_resp = sp.playlist_items(playlist_id, fields="items(track(uri)),next", limit=100, offset=offset)
                    for item in items_resp.get("items", []):
                        track = item.get("track")
                        if track and track.get("uri"):
                            existing_uris.add(track["uri"])
                    if not items_resp.get("next"):
                        break
                    offset += 100

                new_uris = [u for u in uris if u not in existing_uris]
                if new_uris:
                    for i in range(0, len(new_uris), 100):
                        sp.playlist_add_items(playlist_id, new_uris[i : i + 100])
                    print(f"  [{name}] {len(new_uris)} 曲を追加しました。(既存 {len(existing_uris)} 曲)")
                else:
                    print(f"  [{name}] 追加する新曲はありません。(既存 {len(existing_uris)} 曲)")
                continue
            else:
                sp.playlist_replace_items(playlist_id, [])
                action = "更新"
        else:
            result = sp._post("me/playlists", payload={
                "name": name,
                "public": False,
                "description": "",
            })
            playlist_id = result["id"]
            existing_playlists[name] = playlist_id
            action = "作成"

        for i in range(0, len(uris), 100):
            sp.playlist_add_items(playlist_id, uris[i : i + 100])

        print(f"  [{name}] {len(uris)} 曲を{action}しました。")

    print("\nSpotify への反映が完了しました！")


def cmd_history(args: str) -> int:
    """Spotify の再生履歴を読み込む（引数なしなら、読み込んだ内容を表示）. 戻り値は終了コード."""
    path = args.strip()
    if len(path) >= 2 and path[0] == path[-1] and path[0] in "'\"":
        path = path[1:-1]
    if path:
        try:
            data = hist.summarize(hist.read_records(path))
        except (OSError, ValueError, zipfile.BadZipFile) as e:
            print(f"再生履歴を読めませんでした: {e}")
            return 1
        if not data["tracks"]:
            print("再生履歴に曲がありません。")
            return 1
        _save_json(HISTORY_FILE, data)
        print(f"再生履歴を {HISTORY_FILE} に保存しました。")
    else:
        data = _load_json(HISTORY_FILE, {})
        if not data.get("tracks"):
            print("再生履歴はまだありません。history <my_spotify_data のフォルダか zip> で読み込めます。")
            return 0
    print(f"  期間: {data['first'][:10]} 〜 {data['last'][:10]}（UTC）")
    print(f"  聴いた曲: {len(hist.Heard(data).ids)} 曲（30 秒以上再生した曲。discover と seasonal のおすすめから外します）")
    return 0


def _load_heard(include_heard: bool = False) -> hist.Heard:
    """おすすめから外す、聴いた曲（履歴を読み込んでいない時と、--include-heard の時は空）."""
    if include_heard:
        return hist.Heard()
    heard = hist.Heard(_load_json(HISTORY_FILE, {}))
    if heard:
        print(f"  再生履歴で聴いたことのある {len(heard.ids)} 曲を外します（--include-heard で外さない）")
    return heard


def cmd_discover(args: str):
    """お気に入りアーティストの未発見曲 / 似たアーティストの曲を探す."""
    ensure_login()

    toks = (args or "").split()
    include_heard = "--include-heard" in toks
    if include_heard:
        args = " ".join(t for t in toks if t != "--include-heard")

    # サブコマンド判定
    parts = args.strip().split(maxsplit=1) if args else []
    subcmd = parts[0].lower() if parts else ""
    sub_args = parts[1] if len(parts) > 1 else ""

    if subcmd == "similar":
        _discover_similar(sub_args, include_heard)
    else:
        _discover_tracks(args, include_heard)


def _discover_tracks(args: str, include_heard: bool = False):
    """お気に入りアーティストの未発見曲を探す."""
    if not ensure_liked():
        return

    # お気に入りアーティストの曲数を集計
    artist_count: dict[str, int] = {}
    for t in liked_tracks:
        for a in t["artist"].split(", "):
            artist_count[a] = artist_count.get(a, 0) + 1

    # 引数: "3" or "3+" = 3曲以上, "3-" = 3曲以下
    mode = "min"
    threshold = 3
    if args:
        args = args.strip()
        if args.endswith("-"):
            mode = "max"
            threshold = int(args[:-1])
        elif args.endswith("+"):
            threshold = int(args[:-1])
        else:
            try:
                threshold = int(args)
            except ValueError:
                threshold = 3

    if mode == "min":
        target_artists = [a for a, c in sorted(artist_count.items(), key=lambda x: -x[1]) if c >= threshold]
        label = f"{threshold} 曲以上"
    else:
        target_artists = [a for a, c in sorted(artist_count.items(), key=lambda x: -x[1]) if c <= threshold]
        label = f"{threshold} 曲以下"

    import random
    # 上限30組（多すぎるとレート制限に引っかかる）
    max_artists = 30
    if len(target_artists) > max_artists:
        print(f"\n対象 {len(target_artists)} 組 → ランダムに {max_artists} 組を選択")
        target_artists = random.sample(target_artists, max_artists)

    if not target_artists:
        print(f"お気に入り {label} のアーティストがいません。")
        return

    print(f"\nお気に入り {label} のアーティスト ({len(target_artists)} 組) の未発見曲を検索中...")

    liked_ids = {t["id"] for t in liked_tracks}
    liked_keys = {f"{t['artist'].split(', ')[0].lower()}|{t['name'].lower()}" for t in liked_tracks}

    heard = _load_heard(include_heard)
    # よく聴くアーティストは人気曲の上位をほとんど聴いているので、履歴がある時は候補を多めに取る
    max_search = 10
    n_titles = 50 if heard else max_search

    found_tracks = []
    seen_ids = set()

    artists_dz = deezer.ArtistCache()
    for artist in target_artists:
        # 人気曲は Deezer で探す（Last.fm の API は Pro 会員専用になった）
        tracks = [{"name": n} for n in artists_dz.top_titles(artist, limit=n_titles)]
        if not tracks:
            print(f"    {artist}: Deezer に見つかりませんでした")

        new_count = searched = 0
        try:
            for lt in tracks:
                lt_name = lt.get("name", "")
                key = f"{artist.lower()}|{lt_name.lower()}"
                if key in liked_keys or heard.has_song(artist, lt_name):
                    continue
                if searched >= max_search:
                    break  # 検索の回数は、履歴がない時と同じ数までにする（検索しすぎると制限される）

                searched += 1
                track = _spotify_search_track(artist, lt_name)
                if (not track or track["id"] in liked_ids or track["id"] in seen_ids
                        or heard.has_track(track)):
                    time.sleep(0.2)
                    continue

                seen_ids.add(track["id"])
                found_tracks.append(track)
                new_count += 1
                time.sleep(0.2)
        except SpotifyRateLimitError as e:
            print(f"\n  Spotify の検索が制限されたので、ここまでで止めます: {e}")
            break
        finally:
            if new_count > 0:
                print(f"    {artist}: {new_count} 曲発見")
        time.sleep(0.3)  # アーティスト間の間隔

    playlist_name = "Discover: My Artists"
    generated[playlist_name] = found_tracks

    print(f"\n[{playlist_name}] {len(found_tracks)} 曲が見つかりました。")
    for i, t in enumerate(found_tracks[:15], 1):
        _print_track(i, t)
    if len(found_tracks) > 15:
        print(f"    ... 他 {len(found_tracks) - 15} 曲")
    print(f"\napply '{playlist_name}' で Spotify に反映できます。")


def _discover_similar(args: str, include_heard: bool = False):
    """似たアーティストの曲を探す."""
    # お気に入りの曲を除くので、アーティスト名を指定した時も、先にお気に入りを読み込む
    # （読み込んだ結果が 0 曲なら、除く曲がないだけなので、そのまま探す）
    if not liked_loaded:
        ensure_liked()
        return
    liked_ids = {t["id"] for t in liked_tracks}

    # 引数パターン:
    #   "Muse"     → そのアーティストの類似
    #   "5"  "5+"  → お気に入り5曲以上のアーティストの類似
    #   "2-"       → お気に入り2曲以下のアーティストの類似
    #   (なし)     → お気に入り3曲以上のアーティストの類似
    args = args.strip() if args else ""

    # 数値パターンか判定
    is_number = False
    if args:
        test = args.rstrip("+-")
        if test.isdigit():
            is_number = True

    if args and not is_number:
        # アーティスト名指定
        source_artists = [args]
        playlist_name = f"Similar: {args}"
    else:
        if not ensure_liked():
            return
        artist_count: dict[str, int] = {}
        for t in liked_tracks:
            for a in t["artist"].split(", "):
                artist_count[a] = artist_count.get(a, 0) + 1

        import random
        mode = "min"
        threshold = 3
        if args:
            if args.endswith("-"):
                mode = "max"
                threshold = int(args[:-1])
            elif args.endswith("+"):
                threshold = int(args[:-1])
            else:
                threshold = int(args)

        if mode == "min":
            candidates = [a for a, c in sorted(artist_count.items(), key=lambda x: -x[1]) if c >= threshold]
            label = f"{threshold} 曲以上"
        else:
            candidates = [a for a, c in sorted(artist_count.items(), key=lambda x: -x[1]) if c <= threshold]
            label = f"{threshold} 曲以下"

        max_artists = 15
        if len(candidates) > max_artists:
            source_artists = random.sample(candidates, max_artists)
            print(f"\n対象 {len(candidates)} 組 → ランダムに {max_artists} 組を選択")
        else:
            source_artists = candidates

        playlist_name = f"Discover: Similar ({label})"

    if not source_artists:
        print("対象アーティストがいません。")
        return

    # 似たアーティストは Deezer で探す（Last.fm の API は Pro 会員専用になった）
    single = len(source_artists) == 1
    n_related = 20 if single else 10
    per_artist = 4 if single else 5
    heard = _load_heard(include_heard)

    found_tracks = []
    seen_ids = set()
    seen_similar = {a.casefold() for a in source_artists}

    for src in source_artists:
        print(f"\n  {src} の類似アーティストを検索中...")
        try:
            found_src, candidates = deezer.similar_tracks(
                src, n_related=n_related, per_artist=per_artist, exclude_artists=seen_similar)
        except Exception as e:
            print(f"    Deezer で調べられませんでした: {e}")
            continue
        if not found_src:
            print("    Deezer にアーティストが見つかりませんでした。")
            continue

        counts: dict[str, int] = {}
        try:
            for c in candidates:
                if heard.has_song(c["artist"], c["name"]):
                    continue
                track = _spotify_search_track(c["artist"], c["name"])
                time.sleep(0.2)
                if (not track or track["id"] in seen_ids or track["id"] in liked_ids
                        or heard.has_track(track)):
                    continue
                seen_ids.add(track["id"])
                found_tracks.append(track)
                counts[c["related"]] = counts.get(c["related"], 0) + 1
        except SpotifyRateLimitError as e:
            print(f"\n  Spotify の検索が制限されたので、ここまでで止めます: {e}")
            for name, n in counts.items():
                print(f"    {name}: {n} 曲")
            break
        for name, n in counts.items():
            print(f"    {name}: {n} 曲")

    generated[playlist_name] = found_tracks

    print(f"\n[{playlist_name}] {len(found_tracks)} 曲が見つかりました。")
    for i, t in enumerate(found_tracks[:15], 1):
        _print_track(i, t)
    if len(found_tracks) > 15:
        print(f"    ... 他 {len(found_tracks) - 15} 曲")
    print(f"\napply '{playlist_name}' で Spotify に反映できます。")


def _lastfm_tag_tracks(tag: str, limit: int = 50, page: int = 1) -> list[dict]:
    """Last.fm の tag.getTopTracks で曲一覧を取得."""
    try:
        data = _lastfm_get("tag.getTopTracks", tag=tag, limit=limit, page=page)
        return data.get("tracks", {}).get("track", [])
    except RateLimitError:
        raise
    except Exception:
        return []


def _spotify_search_track(artist: str, track_name: str) -> dict | None:
    """Spotify で曲を検索して最初のマッチを返す."""
    try:
        q = f"artist:{artist} track:{track_name}"
        results = sp.search(q=q, type="track", limit=1)
        items = results.get("tracks", {}).get("items", [])
        if items:
            item = items[0]
            return {
                "id": item["id"],
                "name": item["name"],
                "artist": ", ".join(a["name"] for a in item["artists"]),
                "album": item["album"]["name"],
                "uri": item["uri"],
                "duration_ms": item.get("duration_ms", 0),
                "release_date": item.get("album", {}).get("release_date", ""),
            }
    except SpotifyRateLimitError:
        raise  # 呼び出し元に伝播
    except Exception as e:
        if _is_spotify_rate_limited(e):
            # 短い待ちのリトライを使い切った 429 も、見つからなかった扱いにせず止める
            raise SpotifyRateLimitError(f"Spotify rate limit: {e}") from e
    return None


def _is_spotify_rate_limited(e: Exception) -> bool:
    """spotipy / requests の例外が、Spotify の 429 によるものか."""
    if getattr(e, "http_status", None) == 429:
        return True
    text = str(e)
    return "429" in text and ("Too Many" in text or "too many" in text or "rate" in text.lower())


def cmd_auto(args: str):
    """rules/auto/*.yaml のタグで Last.fm から曲を探し Spotify に登録."""
    ensure_login()

    if not LASTFM_API_KEY:
        print("LASTFM_API_KEY が .env に設定されていません。")
        return

    import random

    auto_dir = Path(RULES_DIR) / "auto"
    paths = sorted(auto_dir.glob("*.yaml")) if auto_dir.exists() else []
    if not paths:
        print("rules/auto/ ディレクトリにルールファイルがありません。")
        return

    if args and args.lower() != "all":
        paths = [p for p in paths if p.stem == args]
        if not paths:
            print(f"ルール '{args}' が見つかりません。")
            return

    existing_names = _fetch_user_playlist_names()

    for path in paths:
        with open(path, encoding="utf-8") as f:
            rule = yaml.safe_load(f)

        is_recent = rule.get("released_after") is not None
        name = _resolve_playlist_name(rule["playlist_name"], existing_names, is_recent=is_recent)
        desc = rule.get("description", "")
        tags = rule.get("tags", rule.get("queries", []))
        per_tag = rule.get("tracks_per_tag", rule.get("tracks_per_query", 20))
        limit = rule.get("limit", 50)
        exclude_liked = rule.get("exclude_liked", False)
        min_dur = rule.get("min_duration_min")
        max_dur = rule.get("max_duration_min")
        artist_exclude = [a.lower() for a in rule.get("artist_exclude", [])]
        tags_exclude = [t.lower() for t in rule.get("tags_exclude", [])]
        released_after = rule.get("released_after")

        # exclude_liked 用にお気に入りIDセットを構築
        liked_ids = set()
        if exclude_liked and liked_tracks:
            liked_ids = {t["id"] for t in liked_tracks}

        print(f"\n[{name}] Last.fm + Spotify で検索中... ({desc})")

        seen = set()
        found_tracks = []

        for tag in tags:
            # ランダムページで毎回違う結果に
            page = random.randint(1, 3)
            try:
                lastfm_tracks = _lastfm_tag_tracks(tag, limit=per_tag, page=page)
            except RateLimitError:
                print(f"\n  Last.fm レート制限 - コマンドを終了します。")
                return
            print(f"    {tag}: Last.fm で {len(lastfm_tracks)} 曲取得")

            for lt in lastfm_tracks:
                lt_name = lt.get("name", "")
                lt_artist = lt.get("artist", {}).get("name", "")
                key = f"{lt_artist}|{lt_name}".lower()
                if key in seen:
                    continue
                seen.add(key)

                # tags_exclude: Last.fm のタグを確認
                if tags_exclude:
                    lt_tags = [t["name"].lower() for t in lt.get("tag", [])] if isinstance(lt.get("tag"), list) else []
                    # tag.getTopTracks にはタグが含まれないので track.getInfo で取得
                    if not lt_tags:
                        try:
                            info = _lastfm_get("track.getInfo", artist=lt_artist, track=lt_name)
                            lt_tags = [t["name"].lower() for t in info.get("track", {}).get("toptags", {}).get("tag", [])]
                        except RateLimitError:
                            print(f"\n  Last.fm レート制限 - コマンドを終了します。")
                            return
                        except Exception:
                            lt_tags = []
                        time.sleep(0.1)
                    if any(et in lt_tags for et in tags_exclude):
                        continue

                # artist_exclude
                if artist_exclude and any(ex in lt_artist.lower() for ex in artist_exclude):
                    continue

                # Spotify で検索
                try:
                    track = _spotify_search_track(lt_artist, lt_name)
                except SpotifyRateLimitError:
                    print(f"\n  Spotify レート制限 - コマンドを終了します。")
                    return
                if not track or track["id"] in seen:
                    time.sleep(0.1)
                    continue
                seen.add(track["id"])

                # exclude_liked
                if exclude_liked and track["id"] in liked_ids:
                    continue

                # duration フィルタ
                dur_m = track["duration_ms"] / 60000
                if min_dur is not None and dur_m < min_dur:
                    continue
                if max_dur is not None and dur_m > max_dur:
                    continue

                # released_after フィルタ
                if released_after is not None:
                    rd = track.get("release_date", "")
                    if rd:
                        if len(rd) == 4:
                            rd += "-01-01"
                        elif len(rd) == 7:
                            rd += "-01"
                        if rd < released_after:
                            continue
                    else:
                        continue

                found_tracks.append(track)
                time.sleep(0.1)  # レート制限

                if len(found_tracks) >= limit:
                    break

            if len(found_tracks) >= limit:
                break

        found_tracks = found_tracks[:limit]

        generated[name] = found_tracks
        print(f"  {len(found_tracks)} 曲が見つかりました。")
        for i, t in enumerate(found_tracks[:10], 1):
            _print_track(i, t)
        if len(found_tracks) > 10:
            print(f"    ... 他 {len(found_tracks) - 10} 曲")

    print(f"\nプレビュー完了。apply コマンドで Spotify に反映できます。")


# ── seasonal（季節ごとの詩的なプレイリスト） ─────────────

SEASONAL_DEFAULTS = {
    "size": 100,          # 全体の曲数
    "fav_ratio": 0.5,     # お気に入りの割合（残りはおすすめ）
    "days": 90,           # 「最近追加」「最近フォロー」の期間（前回の実行があればそこから）
    "release_days": 180,  # 「最近リリース」の期間
    "max_per_artist": 7,  # 同じアーティストの曲数の上限（0 で上限なし）
}
# お気に入りの内訳（合計 1.0）
SEASONAL_FAV_SPLIT = {"added": 0.4, "released": 0.3, "followed": 0.3}
SOURCE_JA = {"added": "最近追加", "released": "最近リリース", "followed": "最近フォロー",
             "rec": "おすすめ"}


def _load_json(path: str, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _save_json(path: str, data):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    # 一時ファイルはプロセスごとに別の名前にして、保存が重なっても壊れないようにする
    fd, tmp = tempfile.mkstemp(prefix=os.path.basename(path) + ".", suffix=".tmp",
                               dir=os.path.dirname(path) or ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise


def _try_lock(f) -> bool:
    """ファイルを、ほかのプロセスと重ならないようロックする（取れなければ False）. Windows でも動く."""
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _playlist_uris(playlist_id: str) -> set[str]:
    """プレイリストに入っている曲の URI（全件）."""
    uris = set()
    resp = sp.playlist_items(playlist_id, fields="items(track(uri)),next", limit=100)
    while resp:
        for item in resp.get("items", []):
            track = item.get("track") or {}
            if track.get("uri"):
                uris.add(track["uri"])
        resp = sp.next(resp) if resp.get("next") else None
    return uris


def _finish_seasonal_run(run: dict, state: dict):
    """作成中（status=creating）の実行の、まだ入っていない曲を追加して完了にする（途中で失敗しても再開できる）."""
    have = _playlist_uris(run["playlist_id"])
    missing = [u for u in run.get("uris", []) if u not in have]
    for i in range(0, len(missing), 100):
        sp.playlist_add_items(run["playlist_id"], missing[i:i + 100])
    run["status"] = "done"
    run.pop("uris", None)
    _save_json(SEASONAL_STATE_FILE, state)
    return len(missing)


def _fetch_own_playlists() -> dict[str, str]:
    """自分が持っているプレイリストを全件（ページングして）取る. {名前: ID}."""
    ensure_login()
    out: dict[str, str] = {}
    results = sp.current_user_playlists(limit=50)
    while results:
        for pl in results.get("items", []):
            if pl and (pl.get("owner") or {}).get("id") == user_id:
                out.setdefault(pl["name"], pl["id"])
        results = sp.next(results) if results.get("next") else None
    return out


def _fetch_followed_artists() -> list[dict] | None:
    """フォロー中のアーティストを全件取る. スコープがなければ None."""
    if not has_follow_scope():
        return None
    ensure_login()
    out = []
    try:
        results = sp.current_user_followed_artists(limit=50)
        while True:
            artists = results.get("artists", {})
            out += [{"id": a["id"], "name": a["name"]} for a in artists.get("items", [])]
            after = (artists.get("cursors") or {}).get("after")
            if not artists.get("next") or not after:
                break
            results = sp.current_user_followed_artists(limit=50, after=after)
    except SpotifyRateLimitError:
        raise
    except Exception as e:
        print(f"  フォロー一覧を取れませんでした（{e}）。代わりの方法で判定します。")
        return None
    return out


def _refresh_liked():
    """お気に入りを取り直す（Last.fm のタグ・再生回数は前のデータから引き継ぐ）."""
    global liked_tracks
    old = {t["id"]: t for t in liked_tracks}
    cmd_fetch()
    for t in liked_tracks:
        prev = old.get(t["id"])
        if prev:
            for k in ("tags", "playcount"):
                if k in prev:
                    t[k] = prev[k]
    _save_tracks()


def _enrich_some(tracks: list[dict], limit: int = 60) -> int:
    """タグのない曲だけ、Last.fm からタグを取る（seasonal の雰囲気の判定用）."""
    if not LASTFM_API_KEY:
        return 0
    by_id = {t["id"]: t for t in liked_tracks}
    n = 0
    for t in [t for t in tracks if "tags" not in t][:limit]:
        try:
            tags, playcount = _lastfm_track_info(seas.primary_artist(t), t["name"])
        except RateLimitError:
            break
        # tracks は pick_favorites のコピーなので、保存する liked_tracks にも書き戻す
        for target in (t, by_id.get(t["id"])):
            if target is not None:
                target["tags"], target["playcount"] = tags, playcount
        n += 1
        time.sleep(0.2)
    return n


def _seasonal_recommendations(favorites: list[dict], followed_artists: set[str], n: int,
                              per_artist: int | None = None,
                              taken: dict[str, int] | None = None,
                              include_heard: bool = False) -> list[dict]:
    """お気に入りにまだ入っていない、おすすめの曲を n 曲探す（Deezer の人気曲・アーティストラジオ・似たアーティスト）.

    favorites: 似た曲を探す種（プレイリストに入れるお気に入りか、それが空の時はプールの曲）.
    per_artist: 同じアーティストの上限。taken（プレイリストに入れるお気に入りの、アーティストごとの曲数）と合わせて数える.
    include_heard: 再生履歴で聴いたことのある曲も、おすすめに入れる.
    """
    per = dict(taken or {})

    def _eligible(ranked: list[dict]) -> list[dict]:
        """アーティストの上限の残り（お気に入りで使った分を引く）に収まる候補だけを返す.

        類似アーティストを追加で探すかの判定に使う（Spotify で探す候補は削らない）。
        """
        if per_artist is None:
            return ranked
        used: dict[str, int] = {}
        out = []
        for c in ranked:
            a = c["artist"].lower()
            if per.get(a, 0) + used.get(a, 0) >= per_artist:
                continue
            used[a] = used.get(a, 0) + 1
            out.append(c)
        return out

    if n <= 0:
        return []
    liked_ids = {t["id"] for t in liked_tracks}
    liked_keys = {seas.track_key(seas.primary_artist(t), t["name"]) for t in liked_tracks}
    heard = _load_heard(include_heard)
    cands: dict[str, dict] = {}

    def add(artist: str, name: str, score: float, source: str):
        if not artist or not name or heard.has_song(artist, name):
            return
        k = seas.track_key(artist, name)
        c = cands.setdefault(k, {"artist": artist, "name": name, "score": 0.0, "why": source})
        c["score"] += score

    # Last.fm の API は Pro 会員専用になったので、Deezer で探す（キー不要）
    dz = deezer.ArtistCache()

    def _dz(call, *args, **kw) -> list[dict]:
        try:
            return call(*args, **kw)
        except Exception:
            return []

    # 1) 最近フォローした（好きになった）アーティストの人気曲で、まだお気に入りにないもの
    for artist in list(followed_artists)[:15]:
        for rank, title in enumerate(dz.top_titles(artist, limit=8)):
            add(artist, title, 1.5 - rank * 0.1, f"{artist} の人気曲")
        time.sleep(0.1)

    # 2) 選んだお気に入りのアーティストの、アーティストラジオ（似た曲を混ぜた一覧）
    seeds = favorites[:]
    random.Random(len(seeds)).shuffle(seeds)
    seed_artists = list(dict.fromkeys(seas.primary_artist(t) for t in seeds))
    for artist in seed_artists[:12]:
        a = dz.find(artist)
        if not a:
            continue
        for pos, dt in enumerate(_dz(deezer.artist_radio, a["id"], limit=25)):
            ra = deezer.track_artist(dt)
            score = max(0.2, 1.0 - pos * 0.03)
            same = (dt.get("artist") or {}).get("id") == a["id"] or ra.casefold() == artist.casefold()
            if same:
                score *= 0.5  # 種と同じアーティストの曲は、少し下げる（名前の表記が違っても id で比べる）
            add(ra, deezer.track_title(dt), score, f"{artist} に似た曲")
        time.sleep(0.1)

    # 3) 足りなければ、似ているアーティストの人気曲
    if len(_eligible(seas.rank_candidates(cands, liked_keys))) < n * 2:
        for artist in seed_artists[:10]:
            a = dz.find(artist)
            if not a:
                continue
            for i, sa in enumerate(_dz(deezer.related_artists, a["id"], limit=6)):
                sa_name = sa.get("name", "")
                for dt in _dz(deezer.top_tracks, sa["id"], limit=3):
                    add(sa_name, deezer.track_title(dt), 0.5 * (1.0 - i * 0.1), f"{artist} に似たアーティスト")
                time.sleep(0.1)

    ranked = seas.rank_candidates(cands, liked_keys)
    print(f"  おすすめの候補: {len(ranked)} 曲 → Spotify で探します")
    out, seen = [], set()
    for c in ranked:
        if len(out) >= n:
            break
        # もう上限に達したアーティストの候補は、検索しない（見つからなかった時は、次の候補を試せる）
        if per_artist is not None and per.get(c["artist"].lower(), 0) >= per_artist:
            continue
        track = _spotify_search_track(c["artist"], c["name"])
        time.sleep(0.15)
        if not track or track["id"] in liked_ids or track["id"] in seen or heard.has_track(track):
            continue
        if seas.track_key(seas.primary_artist(track), track["name"]) in liked_keys:
            continue
        a = seas.primary_artist(track).lower()
        if per_artist is not None and per.get(a, 0) >= per_artist:
            continue
        per[a] = per.get(a, 0) + 1
        seen.add(track["id"])
        out.append({**track, "_source": "rec", "_why": c["why"]})
    return out


def _parse_seasonal_args(args: str) -> dict:
    opts = dict(SEASONAL_DEFAULTS, yes=False, dry_run=False, force=False, fetch=True, name=None,
                from_plan=False, season_tag=True, include_heard=False)
    toks = shlex.split(args or "")
    i = 0
    while i < len(toks):
        tok = toks[i]
        val = toks[i + 1] if i + 1 < len(toks) else None
        if tok in ("--yes", "-y"):
            opts["yes"] = True
        elif tok == "--dry-run":
            opts["dry_run"] = True
        elif tok == "--force":
            opts["force"] = True
        elif tok == "--no-fetch":
            opts["fetch"] = False
        elif tok == "--from-plan":
            opts["from_plan"] = True
        elif tok == "--include-heard":
            opts["include_heard"] = True
        elif tok == "--no-season-tag":
            opts["season_tag"] = False
        elif tok in ("--size", "--days", "--release-days", "--max-per-artist") and val is not None:
            opts[tok[2:].replace("-", "_")] = int(val)
            i += 1
        elif tok == "--fav-ratio" and val is not None:
            opts["fav_ratio"] = float(val)
            i += 1
        elif tok == "--name" and val is not None:
            opts["name"] = val
            i += 1
        else:
            raise ValueError(f"seasonal: 分からないオプション: {tok}")
        i += 1
    if not 1 <= opts["size"] <= 1000:
        raise ValueError("seasonal: --size は 1〜1000 にしてください")
    if not (math.isfinite(opts["fav_ratio"]) and 0 <= opts["fav_ratio"] <= 1):
        raise ValueError("seasonal: --fav-ratio は 0〜1 にしてください")
    if not 1 <= opts["days"] <= 3650 or not 1 <= opts["release_days"] <= 3650:
        raise ValueError("seasonal: --days と --release-days は 1〜3650 にしてください")
    if not 0 <= opts["max_per_artist"] <= 1000:
        raise ValueError("seasonal: --max-per-artist は 0〜1000 にしてください（0 で上限なし）")
    return opts


def cmd_seasonal(args: str, interactive: bool = True) -> int:
    """季節ごとの詩的なプレイリストを作る. 戻り値は終了コード（0: 成功・スキップ, 1: 失敗）.

    cron と手動の実行が重ならないよう、終わるまで data/seasonal.lock をロックする。
    """
    opts = _parse_seasonal_args(args)
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(SEASONAL_LOCK_FILE, "w") as lock:
        if not _try_lock(lock):
            print("  別の seasonal が実行中です。終わってからもう一度実行してください。")
            return 1
        return _seasonal_locked(opts, interactive)


def _seasonal_select(opts: dict, state: dict, runs: list, last: dict | None,
                     now: datetime, today: date):
    """seasonal の曲を選ぶ. (favorites, recs, tracks, mood, mood_score) か、曲がない時は None."""
    skey = seas.season_key(today)
    # 期間: 前回の実行日から（なければ days 日前から）。前回が古すぎる時は days*2 日前までに抑える
    since_dt = now - timedelta(days=opts["days"])
    if last:
        # 前回の実行の時刻（古い記録は日付だけなので、その日の 0 時 JST）
        last_dt = seas.parse_seen(last.get("at") or last["date"])
        since_dt = max(last_dt, now - timedelta(days=opts["days"] * 2))
    release_since = today - timedelta(days=opts["release_days"])

    # 3. 最近フォローしたアーティスト
    followed = _fetch_followed_artists()
    if followed is not None:
        # 記録を始めた日（followed_since）があれば、フォローが0組でも初回ではない
        first_run = "followed_since" not in state
        state["followed"] = seas.update_follow_state(state.get("followed", {}), followed, now.isoformat(),
                                                     first_run=first_run)
        state.setdefault("followed_since", today.isoformat())
        recent_follow = seas.recently_followed(state["followed"], since_dt)
        print(f"  フォロー中 {len(followed)} 組（記録を始めてから新しくフォロー: {len(recent_follow)} 組）")
        if not opts["dry_run"] or not runs:
            # フォロー一覧の記録は早く始めるほど正確になるので、初回は dry-run でも残す
            _save_json(SEASONAL_STATE_FILE, state)
    else:
        recent_follow = set()
        print("  フォロー一覧は使いません（user-follow-read がない。python splab.py login で追加できます）")
    new_artists = seas.newly_loved_artists(liked_tracks, since_dt)
    artist_set = recent_follow | new_artists

    pools = {
        "added": seas.recent_added(liked_tracks, since_dt),
        "released": seas.recent_released(liked_tracks, release_since),
        "followed": seas.by_artists(liked_tracks, artist_set),
    }
    print(f"  期間: 追加・フォロー {since_dt:%Y-%m-%d} 以降 / リリース {release_since} 以降")
    print(f"  候補: 最近追加 {len(pools['added'])} 曲 / 最近リリース {len(pools['released'])} 曲 / "
          f"最近フォロー・好きになったアーティスト {len(artist_set)} 組・{len(pools['followed'])} 曲")

    size = opts["size"]
    n_fav = round(size * opts["fav_ratio"])
    quotas = seas.split_quotas(n_fav, SEASONAL_FAV_SPLIT)
    cap = opts["max_per_artist"] or None
    favorites = seas.pick_favorites(pools, quotas, n_fav, per_artist=cap)

    if _enrich_some(favorites) and not opts["dry_run"]:
        _save_tracks()

    print(f"\n  おすすめの曲を探しています（{size - len(favorites)} 曲。数分かかります）...")
    # お気に入りを入れない設定（--fav-ratio 0）でも、プールの曲を種にしておすすめを探す
    seeds = favorites or seas.pick_favorites(pools, seas.split_quotas(25, SEASONAL_FAV_SPLIT), 25)
    if not seeds:
        # 期間内の曲がない（最近ライブラリを更新していない）時は、お気に入り全体から種を選ぶ
        seeds = random.Random(skey).sample(liked_tracks, min(25, len(liked_tracks)))
        print("  期間内のお気に入りがないため、お気に入り全体から選んだ曲をもとにおすすめを探します。")
    recs = _seasonal_recommendations(seeds, artist_set, size - len(favorites),
                                     per_artist=cap, taken=seas.artist_counts(favorites),
                                     include_heard=opts["include_heard"])
    if len(favorites) + len(recs) < size:
        # おすすめが足りない分は、まだ選んでいないお気に入りで埋める（先頭の選び方は変わらない）
        # おすすめに入った曲も数に入れて、アーティストの上限を超えないようにする
        more = seas.pick_favorites(pools, quotas, size - len(recs), per_artist=cap,
                                   taken=seas.artist_counts(recs))
        if len(more) > len(favorites):
            print(f"  おすすめが {len(recs)} 曲だったので、お気に入りを {len(more) - len(favorites)} 曲足しました。")
            favorites = more
    # 念のため、最後にもう一度上限を確かめる
    tracks = seas.cap_per_artist(seas.interleave(favorites, recs), cap)
    if not tracks:
        print("  曲が見つかりませんでした。")
        return None

    mood, mood_score = seas.detect_mood(favorites or seeds)
    return favorites, recs, tracks, mood, mood_score


def _seasonal_from_plan(skey: str):
    """dry-run で保存した一覧（data/seasonal_plan.json）を読む（Spotify の検索を使わない）.

    (favorites, recs, tracks, mood, mood_score, base_name, plan) か、使えない時は None.
    """
    plan = _load_json(SEASONAL_PLAN_FILE, {})
    tracks = [t for t in plan.get("tracks", []) if t.get("uri")]
    if not tracks:
        print(f"  {SEASONAL_PLAN_FILE} に一覧がありません。先に seasonal --dry-run を実行してください。")
        return None
    plan_key = plan.get("season_key")
    if not plan_key and plan.get("created_at"):
        plan_key = seas.season_key(datetime.fromisoformat(plan["created_at"]).date())
    if plan_key != skey:
        print(f"  保存した一覧は別の季節（{plan_key}）のものです。seasonal --dry-run で作り直してください。")
        return None
    favorites = [t for t in tracks if t.get("_source") != "rec"]
    recs = [t for t in tracks if t.get("_source") == "rec"]
    mood = plan.get("mood") if plan.get("mood") in seas.MOOD_JA else "bright"
    base = plan.get("base_name") or seas.strip_season_tag(plan.get("name", "")) or None
    print(f"  {SEASONAL_PLAN_FILE}（{plan.get('created_at', '?')} に作成）の {len(tracks)} 曲を使います。")
    return favorites, recs, tracks, mood, {}, base, plan


def _seasonal_locked(opts: dict, interactive: bool) -> int:
    now = datetime.now(seas.JST)
    today = now.date()
    skey = seas.season_key(today)
    season = seas.season_of(today)
    print(f"[seasonal] {now:%Y-%m-%d %H:%M} JST  季節: {seas.SEASON_JA[season]}（{skey}）")

    state = _load_json(SEASONAL_STATE_FILE, {})
    runs = state.get("runs", [])
    last = runs[-1] if runs else None
    if last and last.get("status") == "creating":
        # 前回、プレイリストを作ったあと曲の追加の途中で止まった → 続きから
        if opts["dry_run"]:
            print(f"  注意: 「{last['name']}」は曲の追加の途中で止まっています（--dry-run なので再開しません）。")
        else:
            ensure_login(interactive=interactive)
            n = _finish_seasonal_run(last, state)
            print(f"  途中で止まっていた「{last['name']}」に {n} 曲を追加して、完了にしました。")
            if last.get("season_key") == skey and not opts["force"]:
                return 0
    if last and last.get("season_key") == skey and not opts["force"]:
        msg = f"この季節（{skey}）は {last['date']} に「{last['name']}」を作成済みです。"
        if not opts["dry_run"]:
            print(f"  {msg} スキップします（もう1つ作るなら --force）。")
            return 0
        print(f"  注意: {msg}（--dry-run なので一覧だけ作ります）")

    ensure_login(interactive=interactive)

    if opts["from_plan"]:
        picked = _seasonal_from_plan(skey)
        base = opts["name"] or (picked and picked[5])
    else:
        if opts["fetch"]:
            _refresh_liked()
        elif not liked_tracks:
            cmd_load()
        if not ensure_liked():
            return 1
        picked = _seasonal_select(opts, state, runs, last, now, today)
        base = opts["name"]
    if picked is None:
        return 1
    favorites, recs, tracks, mood, mood_score = picked[:5]
    # 実行の記録の時刻（次の回は、ここから後に追加・フォローしたものを選ぶ）
    run_at = now
    if opts["from_plan"]:
        plan = picked[6]
        # 曲を選んだのは一覧を保存した時なので、その時刻を記録する（そのあとに追加した曲を次の回に拾う）
        if plan.get("created_at"):
            run_at = datetime.fromisoformat(plan["created_at"])
        # 一覧を保存した時のフォローの記録を引き継ぐ（次の季節に、同じアーティストを新しいフォローと数えない）
        if "follow_state" in plan:
            state["followed"] = plan["follow_state"]
            if plan.get("followed_since"):
                state["followed_since"] = plan["followed_since"]

    existing = _fetch_own_playlists()
    avoid = set(existing) | {r["name"] for r in runs}
    # 季節の印（🍂26 など）を外した名前とも重ならないようにする（季節が変わっても同じ詩的な名前を使わない）
    avoid_base = avoid | {seas.strip_season_tag(a) for a in avoid}
    base = base or seas.make_title(season, mood, avoid_base, seed=f"{skey}-{len(runs)}")
    name = seas.with_season_tag(base, seas.season_tag(today)) if opts["season_tag"] else base
    # 季節の印を外した名前どうしで比べる（--name や保存した一覧の名前でも、同じ詩的な名前は使わない）
    if seas.name_taken(name, avoid):
        print(f"  「{seas.strip_season_tag(name)}」という名前は、もう使われています。別の名前を --name で指定してください。")
        return 1
    counts = {k: sum(1 for t in tracks if t["_source"] == k) for k in SOURCE_JA}
    description = (f"{today.year} {seas.SEASON_JA[season]} · {seas.MOOD_JA[mood]} · "
                   f"お気に入り {len(favorites)} 曲 + おすすめ {len(recs)} 曲 · splab seasonal")

    generated[name] = tracks
    print(f"\n[{name}] {len(tracks)} 曲  雰囲気: {seas.MOOD_JA[mood]} {mood_score}")
    print("  内訳: " + " / ".join(f"{SOURCE_JA[k]} {v}" for k, v in counts.items()))
    for i, t in enumerate(tracks, 1):
        _print_track(i, t)
        print(f"         └ {SOURCE_JA[t['_source']]}" + (f"（{t['_why']}）" if t.get("_why") else ""))

    if not opts["from_plan"]:
        _save_json(SEASONAL_PLAN_FILE, {
            "created_at": now.isoformat(), "season_key": skey, "name": name, "base_name": base,
            "description": description, "mood": mood,
            # --from-plan で作る時に引き継ぐ、この時点のフォローの記録（フォロー一覧が読めた時だけ）
            **({"follow_state": state["followed"], "followed_since": state.get("followed_since")}
               if "followed" in state else {}),
            "counts": counts, "tracks": [{k: t.get(k) for k in ("artist", "name", "uri", "_source", "_why")}
                                         for t in tracks],
        })
        print(f"\n  一覧を {SEASONAL_PLAN_FILE} に保存しました（--from-plan で、この一覧のまま作れます）。")

    if opts["dry_run"]:
        print("  --dry-run のため、Spotify には作りません。")
        return 0
    if not opts["yes"]:
        if not interactive or not sys.stdin.isatty():
            print("  --yes がないため、Spotify には作りません。")
            return 0
        if input(f"\n「{name}」を Spotify に作りますか？ (y/n): ").strip().lower() not in ("y", "yes"):
            print("キャンセルしました。")
            return 0

    result = sp._post("me/playlists", payload={"name": name, "public": False, "description": description})
    uris = [t["uri"] for t in tracks]
    # 曲の追加の前に記録しておく（途中で失敗したら、次の実行がこのプレイリストに続きを入れる）
    run = {"date": run_at.date().isoformat(), "at": run_at.isoformat(), "season_key": skey, "name": name, "playlist_id": result["id"],
           "favorites": len(favorites), "recommendations": len(recs), "status": "creating", "uris": uris}
    runs.append(run)
    state["runs"] = runs
    _save_json(SEASONAL_STATE_FILE, state)
    _finish_seasonal_run(run, state)
    print(f"  「{name}」（{len(uris)} 曲）を Spotify に作りました。")
    return 0


def cmd_login():
    """user-follow-read を含むスコープでログインし直す（ブラウザが使える PC で実行）."""
    global sp, user_id
    sp = get_spotify_client(full_scope=True)
    user_id = sp.current_user()["id"]
    print(f"ログイン成功: {user_id}（フォロー一覧も読めるようになりました）")


def cmd_playlists():
    """自分の Spotify プレイリスト一覧を表示."""
    ensure_login()
    print("\n--- Spotify プレイリスト一覧 ---")
    offset = 0
    count = 0
    while True:
        results = sp.current_user_playlists(limit=50, offset=offset)
        items = results["items"]
        if not items:
            break
        for pl in items:
            count += 1
            owner = (pl.get("owner") or {}).get("display_name") or (pl.get("owner") or {}).get("id", "?")
            tracks_obj = pl.get("tracks")
            if isinstance(tracks_obj, dict) and tracks_obj.get("total") is not None:
                total = tracks_obj["total"]
            else:
                # total が取得できない場合、プレイリストの曲を直接カウント
                # spotipy の logger.error 出力を一時的に抑制
                import logging
                spotipy_logger = logging.getLogger("spotipy.client")
                prev_level = spotipy_logger.level
                spotipy_logger.setLevel(logging.CRITICAL)
                try:
                    pl_tracks = sp.playlist_items(pl["id"], fields="total")
                    total = pl_tracks.get("total", "?")
                except Exception:
                    total = "?"
                finally:
                    spotipy_logger.setLevel(prev_level)
            print(f"  {count:3d}. {pl['name']} ({total} 曲) - by {owner}")
        offset += 50
    print(f"\n合計 {count} プレイリスト")


def cmd_help():
    """コマンド一覧を表示."""
    print("""
  SpotifyPlaylistLab - コマンド一覧
  ----------------------------------------

  fetch              お気に入り曲を Spotify から取得
  load               保存済みデータを読み込む
  enrich [force]     Last.fm からタグ・再生回数を取得

  liked [N]          お気に入り曲一覧 (N件表示)
  search キーワード   曲名・アーティスト・アルバムで検索
  stats              ライブラリの統計情報

  rules              ルールファイル一覧と内容
  generate [名/all]  ルールでお気に入りからプレイリスト生成
  auto [名/all]      Last.fm タグ検索で新曲プレイリスト生成
  discover [N+/N-]   お気に入りアーティストの未発見曲
  discover similar [アーティスト/N+/N-]
                     似たアーティストの曲を検索
                     アーティスト名: そのアーティストの類似
                     N+ : お気に入りN曲以上のアーティストの類似
                     N- : お気に入りN曲以下のアーティストの類似
                     省略時: 3曲以上のアーティストの類似
                     (discover はどちらも、--include-heard で聴いた曲も入れる)
  history [パス]     Spotify の再生履歴（フォルダか zip）を読み込む
                     (聴いた曲を discover と seasonal のおすすめから外す)
  preview [名]       生成済みプレイリスト確認

  seasonal [--yes] [--dry-run] [--size N] [--fav-ratio R] [--days N] [--name 名]
           [--max-per-artist N] [--from-plan] [--no-season-tag] [--include-heard]
                     季節ごとの詩的なプレイリストを作る
                     (最近追加・最近リリース・最近フォローのお気に入り + おすすめ)
  login              フォロー一覧も読めるスコープでログインし直す

  apply [名/all]     Spotify にプレイリスト反映
  playlists          Spotify プレイリスト一覧

  help               このヘルプを表示
  quit               終了
""")


# ── メインループ ────────────────────────────────────────

COMMANDS = {
    "fetch": lambda a: cmd_fetch(),
    "load": lambda a: cmd_load(),
    "enrich": cmd_enrich,
    "liked": cmd_liked,
    "search": cmd_search,
    "stats": lambda a: cmd_stats(),
    "rules": lambda a: cmd_rules(),
    "generate": cmd_generate,
    "auto": cmd_auto,
    "discover": cmd_discover,
    "history": cmd_history,
    "preview": cmd_preview,
    "apply": cmd_apply,
    "seasonal": cmd_seasonal,
    "login": lambda a: cmd_login(),
    "playlists": lambda a: cmd_playlists(),
    "help": lambda a: cmd_help(),
}


def run_cli(argv: list[str]) -> int:
    """対話なしの入口. 例: python splab.py seasonal --yes."""
    cmd, rest = argv[0].lower(), " ".join(shlex.quote(a) for a in argv[1:])
    try:
        if cmd == "seasonal":
            if os.path.exists(DATA_FILE):
                cmd_load()
            return cmd_seasonal(rest, interactive=False)
        if cmd == "history":
            return cmd_history(" ".join(argv[1:]))
        if cmd == "login":
            cmd_login()
            return 0
        print(f"不明なコマンド: {cmd}（対話なしで使えるのは seasonal・history・login）")
        return 1
    except SpotifyAuthError as e:
        print(f"Spotify にログインできません: {e}")
        print("手元の PC で python splab.py login を実行し、できた .cache をこのフォルダにコピーしてください。")
        return 2
    except SpotifyRateLimitError as e:
        print(f"Spotify のレート制限: {e}")
        return 1
    except Exception as e:
        print(f"エラー: {e}")
        return 1


def main():
    if len(sys.argv) > 1:
        sys.exit(run_cli(sys.argv[1:]))

    print("=" * 50)
    print("  SpotifyPlaylistLab")
    print("  対話型プレイリスト生成ツール")
    print("=" * 50)
    print("  help でコマンド一覧を表示\n")

    # 保存データがあれば自動読み込み
    if os.path.exists(DATA_FILE):
        cmd_load()

    while True:
        try:
            line = input("splab> ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nBye!")
            break

        if not line:
            continue

        parts = line.split(maxsplit=1)
        cmd = parts[0].lower()
        args = parts[1] if len(parts) > 1 else ""

        if cmd in ("quit", "exit", "q"):
            print("Bye!")
            break

        handler = COMMANDS.get(cmd)
        if handler:
            try:
                handler(args)
            except SpotifyRateLimitError as e:
                print(f"\n  Spotify レート制限: {e}")
                print("  しばらく待ってから再実行してください。")
            except Exception as e:
                print(f"エラー: {e}")
        else:
            print(f"不明なコマンド: {cmd} (help でコマンド一覧を表示)")


if __name__ == "__main__":
    main()
