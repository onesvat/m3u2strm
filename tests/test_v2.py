import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from m3u2strm import epg
from m3u2strm.api import public
from m3u2strm.catalog import Catalog
from m3u2strm.config import Settings
from m3u2strm.downloads import allowed_hours
from m3u2strm.importer import import_v1
from m3u2strm.media import Output
from m3u2strm.migration import backup, compare, restore
from m3u2strm.service import Service
from m3u2strm.xtream import ProviderError, Xtream, normalized_kind, normalized_series


class OfflineTest(unittest.TestCase):
    def setUp(self):
        self.addCleanup(patch.stopall)
        patch("socket.getaddrinfo", side_effect=AssertionError("Unit tests must remain offline")).start()
        patch("socket.socket.connect", side_effect=AssertionError("Unit tests must remain offline")).start()
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.settings = Settings(
            config_dir=self.root / "config", output_dir=self.root / "library",
            xtream_url="https://provider.invalid", username="test-user", password="fake/secret",
            exclude_groups=("ADULTS", "DE•*"),
        )
        self.provider = Xtream(self.settings)
        self.catalog = Catalog(self.settings.config_dir / "catalog.db")

    def movie(self, identifier=1, name="Aşk, Ölüm ve Robotlar"):
        return normalized_kind("movie", {
            "stream_id": identifier, "name": name, "added": "1600000000",
            "container_extension": ".mp4", "category_id": "6", "tmdb_id": "123",
        }, {"6": "Türkçe"}, self.settings)

    def series(self, identifier=2, modified="1600000010", name="İstanbul"):
        return normalized_kind("series", {
            "series_id": identifier, "name": name, "last_modified": modified,
            "category_id": "7",
        }, {"7": "Drama"}, self.settings)

    def channel(self, identifier=8, epg_id="TRT1.tr"):
        return normalized_kind("channel", {
            "stream_id": identifier, "name": "TRT 1",
            "epg_channel_id": epg_id, "added": "1600000020",
        }, {}, self.settings)

    def episodes(self, entries=None):
        return normalized_series("series:2", {
            "info": {"tmdb_id": "87"},
            "episodes": {"1": entries if entries is not None else [{
                "id": "9", "episode_num": "1", "title": "", "container_extension": "mkv",
                "added": "1600000030", "info": {"tmdb_id": "123456"},
            }]},
        })

    def test_normalization_filters_and_output_url(self):
        hidden = normalized_kind("movie", {"stream_id": 10, "name": "Name", "category_id": 8},
                                 {"8": "de• Film"}, self.settings)
        self.assertTrue(hidden["excluded"])
        self.assertEqual(self.movie()["extension"], "mp4")
        self.assertEqual(self.movie()["name"], "Aşk, Ölüm ve Robotlar")
        info, episodes = self.episodes()
        self.assertEqual((info["tmdb"], episodes[0]["season"], episodes[0]["name"]), ("87", 1, "Bölüm 1"))
        self.assertNotIn("tmdb", episodes[0])
        self.assertEqual(self.provider.stream_url("movie", "1", "mp4"),
                         "https://provider.invalid/movie/test-user/fake%2Fsecret/1.mp4")

    def test_multiple_kinds_and_unselected_episode_in_recent(self):
        self.catalog.listing({"movie": [self.movie()], "series": [self.series()], "channel": [self.channel()]})
        self.catalog.save_series("series:2", *self.episodes())
        self.assertEqual(self.catalog.page(query="istanbul")["total"], 1)
        self.assertEqual(self.catalog.page(kind="movie", group="Türkçe")["total"], 1)
        feed = self.catalog.recent(1, 10)["items"]
        self.assertEqual([entry["title"]["kind"] for entry in feed], ["series", "channel", "movie"])
        self.assertFalse(feed[0]["title"]["selected"])
        self.assertEqual(feed[0]["episodes"][0]["key"], "episode:9")

    def test_initial_undated_baseline_and_later_episode(self):
        self.catalog.listing({"series": [self.series()]})
        first = {"id": "9", "episode_num": 1, "container_extension": "mkv"}
        self.catalog.save_series("series:2", *self.episodes([first]))
        self.assertEqual(self.catalog.recent(1, 10)["total"], 0)
        self.assertEqual(self.catalog.recent(1, 10, undated=True)["total"], 1)
        self.catalog.save_series("series:2", *self.episodes([first, first | {"id": "10", "episode_num": 2}]))
        item = self.catalog.recent(1, 10)["items"][0]["episodes"][0]
        self.assertEqual(item["key"], "episode:10")
        self.assertTrue(item["first_seen"])

    def test_scan_resumes_and_rejects_partial_catalog(self):
        self.catalog.listing({"series": [self.series(), self.series(7)], "movie": [self.movie()]})
        self.catalog.save_series("series:2", *self.episodes())
        reopened = Catalog(self.catalog.path)
        self.assertEqual([row["key"] for row in reopened.candidates(10)], ["series:7"])
        with self.assertRaises(ProviderError):
            reopened.listing({"series": [], "movie": [self.movie(name="Replacement")]})
        self.assertEqual(reopened.detail("movie:1")["name"], self.movie()["name"])
        self.assertEqual(reopened.detail("series:2")["episodes"][0]["key"], "episode:9")
        with self.assertRaises(ProviderError):
            reopened.save_series("series:2", *self.episodes([]))
        self.assertEqual(len(reopened.detail("series:2")["episodes"]), 1)

    def test_import_preview_and_repeat_preserve_paths_and_owned_files(self):
        self.catalog.listing({"movie": [self.movie()], "series": [self.series()], "channel": [self.channel()]})
        self.catalog.save_series("series:2", *self.episodes())
        root = self.settings.output_dir
        episode = root / "series/İstanbul/Season 01/Özel S01E01.strm"
        episode.parent.mkdir(parents=True)
        episode.write_text(self.provider.stream_url("episode", "9", "mkv"))
        nfo = episode.parent.parent / "tvshow.nfo"
        nfo.write_text("User NFO")
        movie = root / "movies/Aşk, Ölüm ve Robotlar/custom.mp4"
        movie.parent.mkdir(parents=True)
        movie.touch()
        filters = self.root / "filters.json"
        filters.write_text(json.dumps({"series": ["İstanbul"], "download_movies": ["Aşk, Ölüm ve Robotlar"]}))
        report = import_v1(self.catalog, filters, root)
        self.assertEqual(len(report["matched"]), 2)
        self.assertFalse(self.catalog.detail("series:2")["selected"])
        for _ in range(2):
            self.assertFalse(import_v1(self.catalog, filters, root, apply=True)["unresolved"])
        output = Output(self.catalog, self.settings, self.provider)
        output.run(None)
        self.assertTrue(episode.is_file())
        self.assertEqual(nfo.read_text(), "User NFO")
        self.assertTrue(movie.is_file())
        self.assertFalse(movie.with_suffix(".strm").exists())
        self.assertEqual(self.catalog.detail("movie:1")["download"], True)
        self.assertTrue(self.catalog.select("series:2", False))
        self.assertTrue(output.cleanup("series:2"))
        self.assertFalse(episode.exists())
        self.assertTrue(nfo.is_file())

    def test_new_movies_and_nfo_do_not_change_paths_on_rename(self):
        self.catalog.listing({"movie": [self.movie()]})
        self.catalog.select("movie:1", True)
        output = Output(self.catalog, self.settings, self.provider)
        first = output.run(None)
        self.assertEqual(len(first), 2)
        self.catalog.listing({"movie": [self.movie(name="New title")]})
        changed = output.run(None)
        self.assertEqual(changed, [next(path for path in first if path.endswith(".nfo"))])

    def test_same_named_movies_get_distinct_paths_even_before_media_details(self):
        older = self.movie() | {"extension": "", "tmdb": ""}
        other = self.movie(3) | {"extension": "", "tmdb": ""}
        self.catalog.listing({"movie": [older, other]})
        self.catalog.select("movie:1", True)
        self.catalog.select("movie:3", True)
        output = Output(self.catalog, self.settings, self.provider)
        self.assertEqual(output.run(None), [])
        self.catalog.listing({"movie": [self.movie(), self.movie(3)]})
        changed = output.run(None)
        self.assertEqual(len([path for path in changed if path.endswith(".strm")]), 2)
        self.assertTrue(any("[3]" in path for path in changed))

    def test_manual_legacy_alias_can_select_two_group_variants(self):
        self.catalog.listing({"series": [self.series(), self.series(7)]})
        root = self.settings.output_dir
        root.mkdir()
        filters = self.root / "filters.json"
        filters.write_text(json.dumps({"series": ["İstanbul"]}))
        unresolved = import_v1(self.catalog, filters, root)["unresolved"]
        self.assertEqual(unresolved[0]["candidates"], ["series:2", "series:7"])
        mapping = self.root / "mapping.json"
        mapping.write_text(json.dumps({"series:İstanbul": ["series:2", "series:7"]}))
        report = import_v1(self.catalog, filters, root, mapping, apply=True)
        self.assertFalse(report["unresolved"])
        self.assertEqual(len(report["matched"]), 2)

    def test_live_epg_and_missing_category_do_not_remove_previous_playlist(self):
        self.catalog.listing({"channel": [self.channel(), self.channel(10, "TRT2.tr")]})
        self.catalog.select("channel:8", True)
        output = Output(self.catalog, self.settings, self.provider)
        source = epg.parse(b'<tv><programme channel="TRT1.tr" start="20300101110000 +0000"><title>Show</title></programme></tv>')
        first = output.run(source)
        self.assertEqual(first, ["live.m3u", "guide.xml"])
        guide = (self.settings.output_dir / "guide.xml").read_text()
        live = self.settings.output_dir / "live.m3u"
        self.assertIn('channel="TRT1.tr"', guide)
        self.assertIn('tvg-id="TRT1.tr"', live.read_text())
        self.catalog.listing({"channel": [self.channel(10, "TRT2.tr")]})
        self.assertEqual(output.run(None), [])
        self.assertTrue(live.is_file())

    def test_xmltv_fallback_prefers_provider_and_matches_explicit_ids(self):
        program = '<programme channel="{}" start="20300101110000 +0000"><title>{}</title></programme>'
        provider = epg.parse(("<tv>" + program.format("TRT1.tr", "Main") + "</tv>").encode())
        outside = epg.parse(("<tv>" + program.format("TRT1.tr", "Ignored") +
                             program.format("mapping", "Fallback") + "</tv>").encode())
        guide, count = epg.generate([self.channel(), self.channel(10, "")], provider, outside,
                                    {"channel:10": "mapping"})
        self.assertEqual(count, 2)
        self.assertIn(b"Fallback", guide)
        self.assertNotIn(b"Ignored", guide)
        self.assertIn(b'channel="xtream.10"', guide)

    def test_backup_can_restore_replaced_and_remove_added_outputs(self):
        stage = self.root / "stage"
        current = self.root / "current"
        target = self.root / "backup"
        (stage / "movies/Film").mkdir(parents=True)
        current.mkdir()
        new = stage / "movies/Film/Film.strm"
        new.write_text("new movie")
        (stage / "live.m3u").write_text("new list")
        (current / "live.m3u").write_text("old list")
        self.assertEqual(compare(stage, current)["replace"], ["live.m3u"])
        backup(stage, current, target)
        (current / "live.m3u").write_text("new list")
        (current / "movies/Film").mkdir(parents=True)
        (current / "movies/Film/Film.strm").write_text("new movie")
        restore(target, current)
        self.assertEqual((current / "live.m3u").read_text(), "old list")
        self.assertFalse((current / "movies/Film/Film.strm").exists())
        (current / "movies/Film/Film.strm").write_text("externally edited")
        self.assertEqual(restore(target, current)["review_required"], ["movies/Film/Film.strm"])
        self.assertEqual((current / "movies/Film/Film.strm").read_text(), "externally edited")

    def test_api_payload_has_no_credentials_or_stream(self):
        stream = self.provider.stream_url("movie", "1", "mp4")
        result = public(self.provider, {"name": "test-user", "summary": f"address {stream}",
                                        "artwork": stream, "extension": "mp4", "kind": "movie"})
        self.assertEqual(result, {"name": "***", "summary": "address ", "artwork": "", "kind": "movie"})

    def test_service_defaults_and_download_hours(self):
        service = Service(self.settings)
        self.assertFalse(service.settings.downloads)
        self.assertFalse(service.status()["automatic_refresh"])
        self.assertFalse(service.downloads.snapshot()["enabled"])
        with patch.object(service.provider, "request") as request:
            service.start()
            service.close()
            request.assert_not_called()
        self.assertTrue(allowed_hours("23-02", 0))
        self.assertFalse(allowed_hours("23-02", 2))
        self.assertTrue(allowed_hours("21-24", 23))

    def test_selected_series_rechecked_even_when_modified_unchanged(self):
        self.catalog.listing({"series": [self.series()]})
        self.catalog.save_series("series:2", *self.episodes())
        self.catalog.select("series:2", True)
        self.assertEqual(self.catalog.candidates(10), [])
        with self.catalog.connect(write=True) as db:
            db.execute("UPDATE items SET checked=checked-7200 WHERE key='series:2'")
        self.assertEqual(self.catalog.candidates(10), [])
        self.assertEqual([row["key"] for row in self.catalog.candidates(10, selected_age=3600)],
                         ["series:2"])
