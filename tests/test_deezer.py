import unittest

import deezer


def fake(routes):
    calls = []

    def fetch(path, **params):
        calls.append(path)
        return routes[path]
    fetch.calls = calls
    return fetch


class DeezerTest(unittest.TestCase):
    def test_find_artist_prefers_exact_name(self):
        f = fake({"search/artist": {"data": [{"id": 2, "name": "Baby DONT Cry Tribute"},
                                             {"id": 1, "name": "baby dont cry"}]}})
        self.assertEqual(deezer.find_artist("Baby DONT Cry", fetch=f)["id"], 1)

    def test_find_artist_none(self):
        self.assertIsNone(deezer.find_artist("x", fetch=fake({"search/artist": {"data": []}})))

    def test_similar_tracks_skips_excluded_and_dupes(self):
        f = fake({
            "search/artist": {"data": [{"id": 1, "name": "Src"}]},
            "artist/1/related": {"data": [{"id": 10, "name": "IVE"}, {"id": 11, "name": "Src"},
                                          {"id": 12, "name": "ITZY"}]},
            "artist/10/top": {"data": [{"title": "Love Dive (Remix)", "title_short": "Love Dive"}]},
            "artist/12/top": {"data": [{"title": "Wannabe"}]},
        })
        exclude = {"src"}
        src, tracks = deezer.similar_tracks("Src", exclude_artists=exclude, fetch=f, sleep=0)
        self.assertEqual(src["id"], 1)
        self.assertEqual([(t["artist"], t["name"]) for t in tracks],
                         [("IVE", "Love Dive (Remix)"), ("ITZY", "Wannabe")])
        self.assertNotIn("artist/11/top", f.calls)
        self.assertEqual(exclude, {"src", "ive", "itzy"})

    def test_similar_tracks_unknown_artist(self):
        src, tracks = deezer.similar_tracks("x", fetch=fake({"search/artist": {"data": []}}), sleep=0)
        self.assertIsNone(src)
        self.assertEqual(tracks, [])


if __name__ == "__main__":
    unittest.main()


class ArtistCacheTest(unittest.TestCase):
    def test_find_is_cached_and_errors_are_none(self):
        calls = []

        def fetch(path, **params):
            calls.append(path)
            if params.get("q") == "boom":
                raise OSError("net")
            if path == "search/artist":
                return {"data": [{"id": 7, "name": params["q"]}]}
            return {"data": [{"title": "A", "title_short": "A"}, {"title": ""}]}

        c = deezer.ArtistCache(fetch=fetch)
        self.assertEqual(c.find("Muse")["id"], 7)
        self.assertEqual(c.find("muse")["id"], 7)
        self.assertEqual(calls.count("search/artist"), 1)
        self.assertIsNone(c.find("boom"))
        self.assertEqual(c.top_titles("Muse"), ["A"])
