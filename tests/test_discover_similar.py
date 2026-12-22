import unittest
from unittest import mock

import spotipy

import splab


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
