import unittest
from unittest import mock

import spotipy

import splab

# 手元の再生履歴（data/play_history.json）でテストの結果が変わらないようにする
_no_history = mock.patch.object(splab, "HISTORY_FILE", "tests/no_such_history.json")


def setUpModule():
    _no_history.start()


def tearDownModule():
    _no_history.stop()


class DiscoverSimilarTest(unittest.TestCase):
    def test_needs_liked_loaded_even_with_artist_name(self):
        with mock.patch.object(splab, "liked_tracks", []), \
                mock.patch.object(splab, "liked_loaded", False), \
                mock.patch.object(splab.deezer, "similar_tracks") as st:
            splab._discover_similar("Baby DONT Cry")
        st.assert_not_called()

    def test_artist_name_works_with_zero_liked(self):
        with mock.patch.object(splab, "liked_tracks", []), \
                mock.patch.object(splab, "liked_loaded", True), \
                mock.patch.object(splab, "generated", {}), \
                mock.patch.object(splab.deezer, "similar_tracks", return_value=({"id": 1}, [])) as st:
            splab._discover_similar("Baby DONT Cry")
            st.assert_called_once()
            self.assertEqual(splab.generated["Similar: Baby DONT Cry"], [])

    def test_number_mode_needs_liked_tracks(self):
        with mock.patch.object(splab, "liked_tracks", []), \
                mock.patch.object(splab, "liked_loaded", True), \
                mock.patch.object(splab.deezer, "similar_tracks") as st:
            splab._discover_similar("3+")
        st.assert_not_called()

    def test_stops_on_exhausted_429(self):
        liked = [{"id": "liked", "artist": "Src"}]
        cands = [{"artist": "IVE", "name": f"S{i}", "related": "IVE"} for i in range(3)]
        item = {"id": "t0", "name": "S0", "artists": [{"name": "IVE"}], "album": {"name": "A"},
                "uri": "spotify:track:t0"}
        search = mock.Mock(side_effect=[{"tracks": {"items": [item]}},
                                        spotipy.SpotifyException(429, -1, "too many requests")])
        with mock.patch.object(splab, "liked_tracks", liked), \
                mock.patch.object(splab, "liked_loaded", True), \
                mock.patch.object(splab, "generated", {}), \
                mock.patch.object(splab, "sp", mock.Mock(search=search)), \
                mock.patch.object(splab.time, "sleep"), \
                mock.patch.object(splab.deezer, "similar_tracks", return_value=({"id": 1}, cands)):
            splab._discover_similar("Src")
            self.assertEqual(search.call_count, 2)
            self.assertEqual([t["id"] for t in splab.generated["Similar: Src"]], ["t0"])

    def test_is_rate_limited(self):
        self.assertTrue(splab._is_spotify_rate_limited(spotipy.SpotifyException(429, -1, "x")))
        self.assertFalse(splab._is_spotify_rate_limited(spotipy.SpotifyException(404, -1, "x")))
        self.assertTrue(splab._is_spotify_rate_limited(
            Exception("Max retries exceeded (Caused by ResponseError('too many 429 error responses'))")))


if __name__ == "__main__":
    unittest.main()


class SeasonalRecommendationsTest(unittest.TestCase):
    def test_uses_deezer_and_skips_liked(self):
        liked = [{"id": "L", "name": "Liked Song", "artist": "Seed"}]
        fav = [{"id": "L", "name": "Liked Song", "artist": "Seed"}]

        class FakeCache:
            def __init__(self, *a, **k):
                pass

            def find(self, name):
                return {"id": 1, "name": name}

            def top_titles(self, name, limit=10):
                return ["Hit"] if name == "Followed" else []

        radio = [{"title": "Liked Song", "artist": {"name": "Seed"}},
                 {"title": "Other", "artist": {"name": "Friend"}}]

        def search(artist, name):
            return {"id": f"{artist}-{name}", "name": name, "artist": artist, "uri": f"spotify:track:{name}"}

        with mock.patch.object(splab, "liked_tracks", liked), \
                mock.patch.object(splab.deezer, "ArtistCache", FakeCache), \
                mock.patch.object(splab.deezer, "artist_radio", return_value=radio), \
                mock.patch.object(splab.deezer, "related_artists", return_value=[]), \
                mock.patch.object(splab, "_spotify_search_track", side_effect=search), \
                mock.patch.object(splab.time, "sleep"):
            out = splab._seasonal_recommendations(fav, {"Followed"}, 5)
        names = [t["name"] for t in out]
        self.assertIn("Hit", names)
        self.assertIn("Other", names)
        self.assertNotIn("Liked Song", names)
        self.assertTrue(all(t["_source"] == "rec" for t in out))


class DiscoverTracksTest(unittest.TestCase):
    def test_uses_deezer_top_tracks(self):
        liked = [{"id": f"l{i}", "name": f"L{i}", "artist": "Muse"} for i in range(3)]

        class FakeCache:
            def __init__(self, *a, **k):
                pass

            def top_titles(self, name, limit=10):
                return ["L0", "New One"]

        def search(artist, name):
            return {"id": "n1", "name": name, "artist": artist, "uri": "spotify:track:n1"}

        with mock.patch.object(splab, "liked_tracks", liked), \
                mock.patch.object(splab, "generated", {}), \
                mock.patch.object(splab.deezer, "ArtistCache", FakeCache), \
                mock.patch.object(splab, "_spotify_search_track", side_effect=search) as st, \
                mock.patch.object(splab.time, "sleep"):
            splab._discover_tracks("3+")
            self.assertEqual([t["name"] for t in splab.generated["Discover: My Artists"]], ["New One"])
            st.assert_called_once_with("Muse", "New One")


class SeasonalRadioScoreTest(unittest.TestCase):
    def test_same_artist_by_id_is_halved_even_if_name_differs(self):
        liked = [{"id": "L", "name": "x", "artist": "Muse"}]

        class FakeCache:
            def __init__(self, *a, **k):
                pass

            def find(self, name):
                return {"id": 705, "name": name}

            def top_titles(self, name, limit=10):
                return []

        # 種と同じアーティスト（表記違い）が先頭、似たアーティストが2番目
        radio = [{"title": "Own", "artist": {"id": 705, "name": "MUSE (UK)"}},
                 {"title": "Friend Song", "artist": {"id": 9, "name": "Placebo"}}]
        searched = []

        def search(artist, name):
            searched.append(name)
            return {"id": name, "name": name, "artist": artist, "uri": f"spotify:track:{name}"}

        with mock.patch.object(splab, "liked_tracks", liked), \
                mock.patch.object(splab.deezer, "ArtistCache", FakeCache), \
                mock.patch.object(splab.deezer, "artist_radio", return_value=radio), \
                mock.patch.object(splab.deezer, "related_artists", return_value=[]), \
                mock.patch.object(splab, "_spotify_search_track", side_effect=search), \
                mock.patch.object(splab.time, "sleep"):
            splab._seasonal_recommendations(liked, set(), 1)
        self.assertEqual(searched, ["Friend Song"])
