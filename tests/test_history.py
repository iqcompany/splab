import contextlib
import io
import json
import os
import tempfile
import unittest
import zipfile
from unittest import mock

import history
import splab


def rec(name="Song", artist="IVE", tid="t1", ms=200_000, ts="2026-01-01T00:00:00Z"):
    return {"ts": ts, "ms_played": ms, "ip_addr": "192.0.2.1", "spotify_track_uri": f"spotify:track:{tid}",
            "master_metadata_track_name": name, "master_metadata_album_artist_name": artist}


class HistoryTest(unittest.TestCase):
    def test_song_key(self):
        k = history.song_key
        self.assertEqual(k("MONSTA X", "That’s My Girl"), k("Monsta X", "That's my girl"))
        self.assertEqual(k("A", "Love (feat. B)"), k("A", "Love"))
        self.assertNotEqual(k("A", "Love (Remix)"), k("A", "Love"))
        self.assertNotEqual(k("A", "Love (Without You)"), k("A", "Love"))

    def test_song_key_bare_feat(self):
        k = history.song_key
        for n in ("Song feat. B", "Song ft. B & C", "Song Featuring B", "Song - feat. B", "Song (feat. B)", "Song（feat. B）"):
            self.assertEqual(k("A", n), k("A", "Song"), n)
        self.assertEqual(k("A", "Song feat. B - Remix"), k("A", "Song - Remix"))
        self.assertEqual(k("A", "Song feat. B (Live)"), k("A", "Song (Live)"))
        self.assertNotEqual(k("A", "Song feat. B (Live)"), k("A", "Song"))
        self.assertNotEqual(k("A", "A Feat of Strength"), k("A", "A"))
        h = history.Heard(history.summarize([rec("Song feat. B")]))
        for n in ("Song", "Song (feat. B)"):
            self.assertTrue(h.has_track({"id": "other", "artist": "IVE", "name": n}))
        self.assertFalse(h.has_track({"id": "other", "artist": "IVE", "name": "Song feat. B - Remix"}))

    def test_song_key_keeps_version_next_to_feat(self):
        k = history.song_key
        self.assertEqual(k("A", "Song (feat. B - Live)"), k("A", "Song - Live"))
        for n in ("Song (feat. B - Live)", "Song (feat. B Remix)", "Song feat. B Remix", "Song [with B] (Live)",
                  "Song feat. B – Sped Up", "Song feat. B — Sped Up", "Song (feat. B – Sped Up)",
                  "Song feat. B Sped Up", "Song (feat. B Remix 2024)", "Song (feat. B Live at Wembley)"):
            self.assertNotEqual(k("A", n), k("A", "Song"), n)
        self.assertEqual(k("A", "Song feat. B – Sped Up"), k("A", "Song - Sped Up"))

    def test_song_key_guest_name_with_version_word(self):
        k = history.song_key
        for n in ("Song (feat. Sir Mix-A-Lot)", "Song feat. Sir Mix-A-Lot", "Song (feat. Little Mix)",
                  "Song (feat. Live Band)"):
            self.assertEqual(k("A", n), k("A", "Song"), n)

    def test_summarize_dedups_and_drops_private_fields(self):
        podcast = {"ts": "2026-01-01T00:00:00Z", "ms_played": 99999, "spotify_track_uri": None}
        d = history.summarize([rec(), rec(), rec(ms=1000, ts="2026-02-01T00:00:00Z"), podcast])
        self.assertEqual(d["tracks"]["t1"]["plays"], 1)
        self.assertEqual(d["last"], "2026-02-01T00:00:00Z")
        self.assertNotIn("192.0.2.1", json.dumps(d))

    def test_heard(self):
        h = history.Heard(history.summarize([
            rec(), rec("Short", tid="t2", ms=29_999), rec("September", "Earth, Wind & Fire", "t3")]))
        self.assertTrue(h.has_track({"id": "other", "artist": "IVE, Guest", "name": "Song"}))
        self.assertTrue(h.has_track({"id": "t1", "artist": "x", "name": "y"}))
        self.assertTrue(h.has_track({"id": "z", "artist": "Earth, Wind & Fire", "name": "September"}))
        self.assertTrue(h.has_track({"id": "z", "artist": "Earth, Wind & Fire, The Emotions", "name": "September"}))
        self.assertFalse(h.has_track({"id": "t2", "artist": "IVE", "name": "Short"}))
        self.assertFalse(history.Heard({}))


class HistoryCommandTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.dir = d.name
        self.file = os.path.join(d.name, "out", "play_history.json")
        for p in (mock.patch.object(splab, "HISTORY_FILE", self.file),
                  contextlib.redirect_stdout(io.StringIO())):
            p.__enter__()
            self.addCleanup(p.__exit__, None, None, None)

    def test_import_folder_and_zip(self):
        src = os.path.join(self.dir, "my data")
        os.makedirs(src)
        with open(os.path.join(src, "Streaming_History_Audio_2026.json"), "w") as f:
            json.dump([rec()], f)
        self.assertEqual(splab.run_cli(["history", src]), 0)
        self.assertTrue(splab._load_heard().has_song("IVE", "Song"))
        self.assertFalse(splab._load_heard(include_heard=True))
        z = os.path.join(self.dir, "d.zip")
        with zipfile.ZipFile(z, "w") as f:
            f.writestr("Spotify Extended Streaming History/Streaming_History_Audio_1.json",
                       json.dumps([rec("Zip", tid="z")]))
        self.assertEqual(splab.cmd_history(f'"{z}"'), 0)
        self.assertTrue(splab._load_heard().has_song("IVE", "Zip"))

    def test_bad_path_keeps_old_data(self):
        splab._save_json(self.file, history.summarize([rec()]))
        self.assertEqual(splab.cmd_history(os.path.join(self.dir, "nothing")), 1)
        self.assertTrue(splab._load_heard())

    def _discover(self, args, titles):
        splab._save_json(self.file, history.summarize([rec("Old", "Muse")]))
        liked = [{"id": f"l{i}", "name": f"L{i}", "artist": "Muse"} for i in range(3)]
        cache = mock.Mock()
        cache.top_titles.return_value = titles
        self.search = mock.Mock(side_effect=lambda a, n: {"id": n, "name": n, "artist": a})
        with mock.patch.object(splab, "liked_tracks", liked), mock.patch.object(splab, "generated", {}), \
                mock.patch.object(splab, "ensure_login"), mock.patch.object(splab.time, "sleep"), \
                mock.patch.object(splab.deezer, "ArtistCache", return_value=cache), \
                mock.patch.object(splab, "_spotify_search_track", self.search):
            splab.cmd_discover(args)
            return [t["name"] for t in splab.generated["Discover: My Artists"]]

    def test_discover_skips_heard_without_searching(self):
        self.assertEqual(self._discover("3+", ["Old", "New"]), ["New"])
        self.search.assert_called_once_with("Muse", "New")
        self.assertEqual(self._discover("3+ --include-heard", ["Old", "New"]), ["Old", "New"])

    def test_discover_limits_searches_per_artist(self):
        self._discover("", [f"N{i}" for i in range(50)])
        self.assertEqual(self.search.call_count, 10)

    def test_similar_skips_heard(self):
        splab._save_json(self.file, history.summarize([rec("Old"), rec("Alias", tid="heard-id")]))
        cands = [{"artist": "IVE", "name": n, "related": "IVE"} for n in ("Old", "ById", "New")]
        ids = {"ById": "heard-id"}
        search = mock.Mock(side_effect=lambda a, n: {"id": ids.get(n, n), "name": n, "artist": a})
        with mock.patch.object(splab, "liked_loaded", True), mock.patch.object(splab, "liked_tracks", []), \
                mock.patch.object(splab, "generated", {}), mock.patch.object(splab.time, "sleep"), \
                mock.patch.object(splab.deezer, "similar_tracks", return_value=({"id": 1}, cands)), \
                mock.patch.object(splab, "_spotify_search_track", search):
            splab._discover_similar("Src")
            self.assertEqual([t["name"] for t in splab.generated["Similar: Src"]], ["New"])
        self.assertEqual(search.call_count, 2)

    def test_seasonal_skips_heard(self):
        splab._save_json(self.file, history.summarize([rec("Old", "Friend")]))
        cache = mock.Mock()
        cache.find.return_value = {"id": 1}
        cache.top_titles.return_value = []
        radio = [{"title": n, "artist": {"id": 2, "name": "Friend"}} for n in ("Old", "New")]
        fav = [{"id": "L", "name": "x", "artist": "Seed"}]

        def run(**kw):
            with mock.patch.object(splab, "liked_tracks", fav), mock.patch.object(splab.time, "sleep"), \
                    mock.patch.object(splab.deezer, "ArtistCache", return_value=cache), \
                    mock.patch.object(splab.deezer, "artist_radio", return_value=radio), \
                    mock.patch.object(splab.deezer, "related_artists", return_value=[]), \
                    mock.patch.object(splab, "_spotify_search_track",
                                      side_effect=lambda a, n: {"id": n, "name": n, "artist": a}):
                return [t["name"] for t in splab._seasonal_recommendations(fav, set(), 5, **kw)]

        self.assertEqual(run(), ["New"])
        self.assertEqual(run(include_heard=True), ["Old", "New"])
        self.assertTrue(splab._parse_seasonal_args("--include-heard")["include_heard"])


if __name__ == "__main__":
    unittest.main()
