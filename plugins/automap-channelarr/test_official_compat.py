"""PostgreSQL compatibility tests for official Dispatcharr v0.34.1."""

from __future__ import annotations

import sys
import tempfile
import types
import logging
from pathlib import Path

import django

try:
    django.setup()
except RuntimeError:
    pass

from django.test import TestCase  # noqa: E402

from apps.channels import epg_matching  # noqa: E402
from apps.channels.models import Channel, ChannelGroup, ChannelStream, Stream  # noqa: E402
from apps.epg.models import EPGData, EPGSource  # noqa: E402
from apps.m3u.models import M3UAccount  # noqa: E402

_plugin_dir = Path(__file__).parent
_package = types.ModuleType("automap_channelarr")
_package.__path__ = [str(_plugin_dir)]
sys.modules.setdefault("automap_channelarr", _package)
from automap_channelarr.config import load_config  # noqa: E402
from automap_channelarr.names import build_channel_entries  # noqa: E402
from automap_channelarr.plugin import Plugin, _read_snapshot  # noqa: E402
from automap_channelarr.state import MappingState, save_state  # noqa: E402


class OfficialDispatcharrCompatibilityTests(TestCase):
    def setUp(self):
        fields = {field.name for field in EPGData._meta.get_fields()}
        self.assertNotIn("alternative_names", fields)
        self.assertNotIn("equivalent_tvg_ids", fields)
        self.assertFalse(hasattr(epg_matching, "_epg_identity_map"))
        self.assertFalse(hasattr(epg_matching, "build_epg_name_matching_indexes"))
        self.assertIsNotNone(Plugin())

        source = EPGSource.objects.create(
            name="Automap official compatibility", source_type="xmltv", priority=10,
        )
        self.sports = EPGData.objects.create(
            epg_source=source, tvg_id="xmltv.sports", name="Sports One",
        )
        self.movies = EPGData.objects.create(
            epg_source=source, tvg_id=None, name="Movies Prime",
        )
        self.unrelated = EPGData.objects.create(
            epg_source=source, tvg_id=None, name="Unrelated Channel",
        )
        self.ambiguous_a = EPGData.objects.create(
            epg_source=source, tvg_id="collision.a", name="Shared Primary",
        )
        self.ambiguous_b = EPGData.objects.create(
            epg_source=source, tvg_id="collision.b", name="Shared Primary",
        )

        account = M3UAccount.objects.create(name="Official compatibility account")
        group = ChannelGroup.objects.create(name="Official compatibility group")
        self.group_name = group.name
        self.sports_one = Stream.objects.create(
            name="Sports One", tvg_id="xmltv.sports", m3u_account=account,
            channel_group=group, url="http://example.invalid/sports-one",
        )
        self.sports_extra = Stream.objects.create(
            name="Sports Extra", tvg_id="xmltv.sports", m3u_account=account,
            channel_group=group, url="http://example.invalid/sports-extra",
        )
        Stream.objects.create(
            name="Movies Prime", tvg_id="", m3u_account=account,
            channel_group=group, url="http://example.invalid/movies-prime",
        )
        Stream.objects.create(
            name="Movies Prime HD", tvg_id="", m3u_account=account,
            channel_group=group, url="http://example.invalid/movies-prime-hd",
        )
        Stream.objects.create(
            name="Unrelated Channel", tvg_id="", m3u_account=account,
            channel_group=group, url="http://example.invalid/unrelated",
        )
        Stream.objects.create(
            name="Shared Primary", tvg_id="", m3u_account=account,
            channel_group=group, url="http://example.invalid/shared-primary",
        )

    def _snapshot(self, grouping_mode):
        config, errors, _warnings = load_config(
            {"rules": f"{self.group_name} = 100", "grouping_mode": grouping_mode}, set(),
        )
        self.assertFalse(errors)
        return config, _read_snapshot(config)

    def test_official_snapshot_uses_tvg_id_and_exact_primary_names_safely(self):
        _config, snapshot = self._snapshot("epg_identity_name")
        streams = snapshot.streams[(None, self.group_name)]
        by_name = {stream.name: stream for stream in streams}
        self.assertEqual(by_name["Sports One"].epg_identity, by_name["Sports Extra"].epg_identity)
        self.assertEqual(by_name["Movies Prime"].epg_identity, ("id", self.movies.id))
        self.assertIsNone(by_name["Movies Prime HD"].epg_identity)
        self.assertEqual(by_name["Unrelated Channel"].epg_identity, ("id", self.unrelated.id))
        self.assertIsNone(by_name["Shared Primary"].epg_identity)
        self.assertEqual(snapshot.epg_ids["xmltv.sports"], self.sports.id)
        self.assertEqual(snapshot.epg_name_ids["movies prime"], self.movies.id)
        self.assertIsNone(snapshot.epg_name_ids["shared primary"])
        self.assertIn("shared primary", snapshot.ambiguous_epg_names)

    def test_original_and_normalized_name_modes_keep_their_behavior(self):
        original_config, original_snapshot = self._snapshot("original")
        name_config, name_snapshot = self._snapshot("name")
        original_streams = original_snapshot.streams[(None, self.group_name)]
        name_streams = name_snapshot.streams[(None, self.group_name)]

        original_entries = build_channel_entries(original_streams, original_config)
        name_entries = build_channel_entries(name_streams, name_config)
        original_sports = next(entry for entry in original_entries if "sports" in entry.key)
        name_sports = [entry for entry in name_entries if "sports" in entry.key]
        self.assertEqual(
            {stream.id for stream in original_sports.streams},
            {self.sports_one.id, self.sports_extra.id},
        )
        self.assertEqual(len(name_sports), 2)

        movie_entries = [entry for entry in name_entries if "moviesprime" in entry.key]
        self.assertEqual(len(movie_entries), 1)
        self.assertEqual(len(movie_entries[0].streams), 2)

    def test_fusion_applies_using_official_tvg_id_identity_without_fork_helpers(self):
        account = M3UAccount.objects.create(name="Official fusion account")
        group = ChannelGroup.objects.create(name="Official fusion group")
        base_stream = Stream.objects.create(
            name="Sports One HD", tvg_id="xmltv.sports", m3u_account=account,
            channel_group=group, url="http://example.invalid/official-sports-hd",
        )
        top_stream = Stream.objects.create(
            name="Sports One UHD", tvg_id="xmltv.sports", m3u_account=account,
            channel_group=group, url="http://example.invalid/official-sports-uhd",
        )
        survivor = Channel.objects.create(
            channel_number=201, name="Sports Keeper", tvg_id="xmltv.sports",
            epg_data=self.sports, channel_group=group, user_level=0,
        )
        redundant = Channel.objects.create(
            channel_number=202, name="Sports One HD", tvg_id="xmltv.sports",
            epg_data=self.sports, channel_group=group, user_level=0,
        )
        ChannelStream.objects.create(channel=survivor, stream=top_stream, order=0)
        ChannelStream.objects.create(channel=redundant, stream=base_stream, order=0)
        survivor_identity = (survivor.pk, survivor.uuid, survivor.channel_number)
        config, errors, _warnings = load_config(
            {"rules": f"{group.name} = 201", "grouping_mode": "epg_identity_name"}, set(),
        )
        self.assertFalse(errors)
        state = (
            MappingState()
            .remember(config.rules[0].pool_id, "legacy-one", str(survivor.uuid))
            .remember(config.rules[0].pool_id, "legacy-two", str(redundant.uuid))
        )
        with tempfile.TemporaryDirectory(prefix="automap-official-fusion-") as data_dir:
            save_state(str(Path(data_dir) / "state.json"), state)
            result = Plugin().run(
                "run_now", {},
                {
                    "logger": logging.getLogger("automap-official-fusion"),
                    "settings": {
                        "rules": f"{group.name} = 201",
                        "grouping_mode": "epg_identity_name",
                    },
                    "data_dir": data_dir,
                },
            )
        self.assertEqual(result["status"], "success", result)
        survivor.refresh_from_db()
        self.assertEqual(
            (survivor.pk, survivor.uuid, survivor.channel_number), survivor_identity
        )
        self.assertFalse(Channel.objects.filter(pk=redundant.pk).exists())
        self.assertEqual(
            set(ChannelStream.objects.filter(channel=survivor).values_list("stream_id", flat=True)),
            {base_stream.pk, top_stream.pk},
        )


if __name__ == "__main__":
    import unittest

    unittest.main()
