"""PostgreSQL compatibility tests for official Dispatcharr v0.34.1."""

from __future__ import annotations

import sys
import tempfile
import types
import logging
import gzip
import time
import tracemalloc
from pathlib import Path
from datetime import timedelta
from unittest.mock import patch

import django

try:
    django.setup()
except RuntimeError:
    pass

from django.test import TestCase  # noqa: E402
from django.db import connection  # noqa: E402
from apps.plugins.loader import LoadedPlugin, PluginManager  # noqa: E402
from apps.plugins.models import PluginConfig  # noqa: E402

from apps.channels import epg_matching  # noqa: E402
from apps.channels.models import Channel, ChannelGroup, ChannelStream, Stream  # noqa: E402
from apps.epg.models import EPGData, EPGSource, ProgramData  # noqa: E402
from apps.m3u.models import M3UAccount  # noqa: E402
from django.utils import timezone  # noqa: E402

_plugin_dir = Path(__file__).parent
_package = types.ModuleType("automap_channelarr")
_package.__path__ = [str(_plugin_dir)]
sys.modules.setdefault("automap_channelarr", _package)
from automap_channelarr.config import load_config  # noqa: E402
from automap_channelarr.names import build_channel_entries  # noqa: E402
from automap_channelarr.plugin import (  # noqa: E402
    Plugin, _read_snapshot, _schedule_identity_candidates,
    _live_stream_identities, _revalidate_schedule_identity,
)
from automap_channelarr.planner import _suggest_epg_id  # noqa: E402
from automap_channelarr.state import MappingState, save_state  # noqa: E402
from automap_channelarr.epg_equivalence import (  # noqa: E402
    compare_schedules, read_xmltv_evidence, read_xmltv_schedules,
    _source_grant_key,
)


def _ensure_database_only_epg_defaults():
    """Some local PostgreSQL templates retain a fork-only, non-model column.

    Keep these official tests runnable against a pristine official model while
    giving that unrelated column its empty JSON value if it exists in the test
    database template. The plugin never reads or writes this field.
    """
    if any(field.name == "alternative_names" for field in EPGData._meta.fields):
        return
    with connection.cursor() as cursor:
        columns = {
            field.name for field in connection.introspection.get_table_description(
                cursor, EPGData._meta.db_table,
            )
        }
        if "alternative_names" in columns:
            table = connection.ops.quote_name(EPGData._meta.db_table)
            column = connection.ops.quote_name("alternative_names")
            cursor.execute(f"ALTER TABLE {table} ALTER COLUMN {column} SET DEFAULT '[]'::jsonb")


class OfficialDispatcharrCompatibilityTests(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        _ensure_database_only_epg_defaults()

    def setUp(self):
        # These tests run against official Dispatcharr, whose native catalog
        # exposes primary EPG names and TVG IDs only.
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
        if any(field.name == "alternative_names" for field in EPGData._meta.fields):
            self.ambiguous_a.alternative_names = ["Shared Alias"]
            self.ambiguous_a.save(update_fields=["alternative_names"])
            self.ambiguous_b.alternative_names = ["Shared Alias"]
            self.ambiguous_b.save(update_fields=["alternative_names"])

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
        if any(field.name == "alternative_names" for field in EPGData._meta.fields):
            self.assertIsNone(snapshot.epg_name_ids["shared alias"])
            self.assertIn("shared alias", snapshot.ambiguous_epg_names)

    def test_accredited_shared_names_resolve_identically_for_planning_and_revalidation(self):
        identity = ("schedule_equivalent", ("collision.a", "collision.b"))
        with patch(
            "automap_channelarr.plugin.compare_tvg_id_pairs",
            return_value={"collision.a": identity, "collision.b": identity},
        ):
            _config, snapshot = self._snapshot("epg_identity_name")
        self.assertEqual(snapshot.epg_name_ids["shared primary"], self.ambiguous_a.id)
        self.assertNotIn("shared primary", snapshot.ambiguous_epg_names)
        self.assertEqual(snapshot.streams[(None, self.group_name)][-1].epg_identity, identity)
        self.assertEqual(
            _suggest_epg_id("Shared Primary", "collision.b", snapshot),
            self.ambiguous_b.id,
        )
        catalog, _index = epg_matching.build_epg_matching_catalog()
        live = _live_stream_identities({
            snapshot.streams[(None, self.group_name)][-1].id,
        }, catalog, identity)
        stream_id = snapshot.streams[(None, self.group_name)][-1].id
        self.assertEqual(live[stream_id], identity)

    def test_authorization_setting_persists_through_plugin_manager_configuration_path(self):
        field = next(
            item for item in Plugin.fields
            if item.get("id") == "authorized_equivalence_sources"
        )
        self.assertEqual(field.get("default"), "")
        config, errors, _warnings = load_config({"rules": f"{self.group_name} = 100"}, set())
        self.assertFalse(errors)
        self.assertEqual(config.authorized_equivalence_sources, ())

        plugin_config = PluginConfig.objects.create(
            key="automap_channelarr", name="Automap Channelarr", settings={},
        )
        manager = object.__new__(PluginManager)
        manager.get_plugin = lambda _key: LoadedPlugin(
            key="automap_channelarr", name=Plugin.name, fields=Plugin.fields,
        )
        authorization = "42:" + ("b" * 64)
        persisted = manager.update_settings(
            "automap_channelarr", {"authorized_equivalence_sources": authorization},
        )
        plugin_config.refresh_from_db()
        self.assertEqual(persisted["authorized_equivalence_sources"], authorization)
        self.assertEqual(plugin_config.settings["authorized_equivalence_sources"], authorization)
        config, errors, _warnings = load_config(
            {"rules": f"{self.group_name} = 100", **plugin_config.settings}, set(),
        )
        self.assertFalse(errors)
        self.assertEqual(config.authorized_equivalence_sources, ((42, "b" * 64),))

    def test_official_cross_group_epg_identity_uses_first_textual_rule_destination(self):
        account = M3UAccount.objects.create(name="Official cross-rule account")
        sport_group = ChannelGroup.objects.create(name="Official cross SPORT")
        fourk_group = ChannelGroup.objects.create(name="Official cross 4K")
        guide = EPGData.objects.create(
            epg_source=self.sports.epg_source,
            tvg_id="official-cross-rule", name="Official native guide",
        )
        first_stream = Stream.objects.create(
            name="DAZN F1", tvg_id=guide.tvg_id, m3u_account=account,
            channel_group=sport_group, url="http://example.invalid/official-cross/sport",
        )
        second_stream = Stream.objects.create(
            name="Unrelated UHD label", tvg_id=guide.tvg_id, m3u_account=account,
            channel_group=fourk_group, url="http://example.invalid/official-cross/4k",
        )
        first = Channel.objects.create(
            channel_number=5000, name="DAZN F1", tvg_id=guide.tvg_id,
            epg_data=guide, channel_group=sport_group, user_level=0,
        )
        second = Channel.objects.create(
            channel_number=3000, name="F1 UHD", tvg_id=guide.tvg_id,
            epg_data=guide, channel_group=fourk_group, user_level=0,
        )
        ChannelStream.objects.create(channel=first, stream=first_stream, order=0)
        ChannelStream.objects.create(channel=second, stream=second_stream, order=0)
        settings = {
            "rules": "Official cross SPORT = 5000\nOfficial cross 4K = 3000",
            "grouping_mode": "epg_identity_name",
            "orphan_grace_days": 0,
        }
        config, errors, _warnings = load_config(settings, set())
        self.assertFalse(errors)
        state = (
            MappingState()
            .remember(config.rules[0].pool_id, "owned-sport", str(first.uuid))
            .remember(config.rules[1].pool_id, "owned-4k", str(second.uuid))
        )
        with tempfile.TemporaryDirectory(prefix="automap-official-cross-rule-") as data_dir:
            save_state(str(Path(data_dir) / "state.json"), state)
            result = Plugin().run("run_now", {}, {
                "logger": logging.getLogger("automap-official-cross-rule"),
                "settings": settings, "data_dir": data_dir,
            })

        self.assertEqual(result["status"], "success", result)
        first.refresh_from_db()
        self.assertEqual(first.channel_group_id, sport_group.pk)
        self.assertEqual(first.channel_number, 5000)
        self.assertFalse(Channel.objects.filter(pk=second.pk).exists())
        self.assertEqual(
            set(ChannelStream.objects.filter(channel=first).values_list("stream_id", flat=True)),
            {first_stream.pk, second_stream.pk},
        )

    def test_official_secondary_only_channel_is_revalidated_and_moved(self):
        account = M3UAccount.objects.create(name="Official rehome account")
        sport_group = ChannelGroup.objects.create(name="Official rehome SPORT")
        fourk_group = ChannelGroup.objects.create(name="Official rehome 4K")
        first_stream = Stream.objects.create(
            name="Sports One", tvg_id="provider-sport", m3u_account=account,
            channel_group=sport_group, url="http://example.invalid/official-rehome/sport",
        )
        second_stream = Stream.objects.create(
            name="Sports One UHD", tvg_id="provider-4k", m3u_account=account,
            channel_group=fourk_group, url="http://example.invalid/official-rehome/4k",
        )
        channel = Channel.objects.create(
            channel_number=3000, name="Sports One UHD", tvg_id="private-channel-id",
            epg_data=self.sports, channel_group=fourk_group, user_level=0,
        )
        ChannelStream.objects.create(channel=channel, stream=first_stream, order=0)
        ChannelStream.objects.create(channel=channel, stream=second_stream, order=1)
        settings = {
            "rules": "Official rehome SPORT = 5000\nOfficial rehome 4K = 3000",
            "grouping_mode": "epg_identity_name",
            "orphan_grace_days": 0,
        }
        config, errors, _warnings = load_config(settings, set())
        self.assertFalse(errors)
        state = MappingState().remember(
            config.rules[1].pool_id, "legacy-4k", str(channel.uuid),
        )
        with tempfile.TemporaryDirectory(prefix="automap-official-rehome-") as data_dir:
            save_state(str(Path(data_dir) / "state.json"), state)
            result = Plugin().run("run_now", {}, {
                "logger": logging.getLogger("automap-official-rehome"),
                "settings": settings, "data_dir": data_dir,
            })

        self.assertEqual(result["status"], "success", result)
        channel.refresh_from_db()
        self.assertEqual(channel.channel_group_id, sport_group.pk)
        self.assertEqual(channel.channel_number, 5000)
        self.assertEqual(
            set(ChannelStream.objects.filter(channel=channel).values_list(
                "stream_id", flat=True,
            )),
            {first_stream.pk, second_stream.pk},
        )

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

    def test_official_fusion_uses_resolved_epg_identity_for_provider_channel_alias(self):
        account = M3UAccount.objects.create(name="Official alias fusion account")
        group = ChannelGroup.objects.create(name="Official alias fusion group")
        streams = [Stream.objects.create(
            name=f"Sports One {quality}", tvg_id="xmltv.sports",
            m3u_account=account, channel_group=group,
            url=f"http://example.invalid/official-alias/{quality}",
        ) for quality in ("HD", "UHD")]
        survivor = Channel.objects.create(
            channel_number=211, name="Sports keeper", tvg_id="provider.sports",
            epg_data=self.sports, channel_group=group, user_level=0,
        )
        redundant = Channel.objects.create(
            channel_number=212, name="Sports alternate", tvg_id="provider.sports",
            epg_data=self.sports, channel_group=group, user_level=0,
        )
        ChannelStream.objects.create(channel=survivor, stream=streams[0], order=0)
        ChannelStream.objects.create(channel=redundant, stream=streams[1], order=0)
        config, errors, _warnings = load_config(
            {"rules": f"{group.name} = 211", "grouping_mode": "epg_identity_name"}, set(),
        )
        self.assertFalse(errors)
        state = (
            MappingState()
            .remember(config.rules[0].pool_id, "old-primary", str(survivor.uuid))
            .remember(config.rules[0].pool_id, "old-secondary", str(redundant.uuid))
        )
        with tempfile.TemporaryDirectory(prefix="automap-official-provider-alias-") as data_dir:
            save_state(str(Path(data_dir) / "state.json"), state)
            result = Plugin().run(
                "run_now", {},
                {
                    "logger": logging.getLogger("automap-official-provider-alias"),
                    "settings": {
                        "rules": f"{group.name} = 211",
                        "grouping_mode": "epg_identity_name",
                    },
                    "data_dir": data_dir,
                },
            )
        self.assertEqual(result["status"], "success", result)
        self.assertTrue(Channel.objects.filter(
            pk=survivor.pk, uuid=survivor.uuid, channel_number=211,
        ).exists())
        self.assertFalse(Channel.objects.filter(pk=redundant.pk).exists())
        self.assertEqual(set(ChannelStream.objects.filter(
            channel=survivor,
        ).values_list("stream_id", flat=True)), {stream.pk for stream in streams})

    def test_official_resolves_unindexed_stream_alias_via_its_existing_channel_link(self):
        account = M3UAccount.objects.create(name="Official unindexed alias account")
        group = ChannelGroup.objects.create(name="Official unindexed alias group")
        streams = [
            Stream.objects.create(
                name=name, tvg_id="provider.sports", m3u_account=account,
                channel_group=group,
                url=f"http://example.invalid/official-unindexed/{index}",
            )
            for index, name in enumerate(("Sports One", "Sports Two"))
        ]
        survivor = Channel.objects.create(
            channel_number=221, name="Sports One", tvg_id="provider.sports",
            epg_data=self.sports, channel_group=group, user_level=0,
        )
        redundant = Channel.objects.create(
            channel_number=222, name="Sports Two", tvg_id="provider.sports",
            epg_data=self.sports, channel_group=group, user_level=0,
        )
        survivor_identity = (survivor.pk, survivor.uuid, survivor.channel_number)
        ChannelStream.objects.create(channel=survivor, stream=streams[0], order=0)
        ChannelStream.objects.create(channel=redundant, stream=streams[1], order=0)
        settings = {
            "rules": f"{group.name} = 221",
            "grouping_mode": "epg_identity_name",
        }
        config, errors, _warnings = load_config(settings, {account.name})
        self.assertFalse(errors)
        snapshot = _read_snapshot(config)
        self.assertNotIn("provider.sports", snapshot.epg_ids)
        self.assertEqual(
            {stream.epg_identity for pool in snapshot.streams.values() for stream in pool},
            {("tvg_id", "xmltv.sports")},
        )
        state = (
            MappingState()
            .remember(config.rules[0].pool_id, "legacy-one", str(survivor.uuid))
            .remember(config.rules[0].pool_id, "legacy-two", str(redundant.uuid))
        )
        with tempfile.TemporaryDirectory(prefix="automap-official-unindexed-alias-") as data_dir:
            state_path = Path(data_dir) / "state.json"
            save_state(str(state_path), state)
            state_before = state_path.read_bytes()
            logger = logging.getLogger("automap-official-unindexed-alias")
            before = (
                tuple(Channel.objects.order_by("pk").values_list("pk", "uuid", "channel_number", "epg_data_id")),
                tuple(ChannelStream.objects.order_by("pk").values_list("pk", "channel_id", "stream_id")),
            )
            with self.assertLogs(logger, level="INFO") as captured:
                dry = Plugin().run("dry_run", {}, {
                    "logger": logger, "settings": settings, "data_dir": data_dir,
                })
            self.assertEqual(dry["status"], "success", dry)
            self.assertIn("would merge channel #222", "\n".join(captured.output))
            self.assertEqual(
                (
                    tuple(Channel.objects.order_by("pk").values_list("pk", "uuid", "channel_number", "epg_data_id")),
                    tuple(ChannelStream.objects.order_by("pk").values_list("pk", "channel_id", "stream_id")),
                ),
                before,
            )
            self.assertEqual(state_path.read_bytes(), state_before)
            applied = Plugin().run("run_now", {}, {
                "logger": logger, "settings": settings, "data_dir": data_dir,
            })

        self.assertEqual(applied["status"], "success", applied)
        survivor.refresh_from_db()
        self.assertEqual(
            (survivor.pk, survivor.uuid, survivor.channel_number), survivor_identity,
        )
        self.assertFalse(Channel.objects.filter(pk=redundant.pk).exists())
        self.assertEqual(set(ChannelStream.objects.filter(
            channel=survivor,
        ).values_list("stream_id", flat=True)), {stream.pk for stream in streams})


class OfficialScheduleEquivalenceIntegrationTests(TestCase):
    def test_identity_candidates_include_assigned_epg_from_each_source_group(self):
        from types import SimpleNamespace

        rule = SimpleNamespace(
            target="Combined", groups=((None, "Primary"), (None, "Secondary")),
        )
        candidates = _schedule_identity_candidates(
            config=None,
            rules=(rule,),
            group_ids={"Primary": 1, "Secondary": 2, "Combined": 3},
            streams={(None, "Primary"): ({"id": 1, "tvg_id": "chapio"},)},
            channel_rows=({
                "channel_group_id": 2, "tvg_id": None, "epg_data_id": 9,
            },),
            catalog=({"id": 9, "tvg_id": "mligadecampeones.es"},),
            epg_by_tvg_id={"chapio": {}, "mligadecampeones.es": {}},
        )
        self.assertEqual(candidates, (("chapio", "mligadecampeones.es"),))

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        _ensure_database_only_epg_defaults()

    def setUp(self):
        self.source = EPGSource.objects.create(
            name="Official schedule evidence", source_type="xmltv", priority=10,
            url="https://guide.example.invalid/schedule.xml",
            status=EPGSource.STATUS_SUCCESS, updated_at=timezone.now(),
        )
        self.account = M3UAccount.objects.create(name="Schedule evidence account")
        self.group = ChannelGroup.objects.create(name="Schedule evidence group")

    def _epg(self, tvg_id, name="Example Service"):
        return EPGData.objects.create(
            epg_source=self.source, tvg_id=tvg_id, name=name,
        )

    def _programs(self, epg, *, change_index=None, count=14):
        now = timezone.now()
        start = now - timedelta(hours=12)
        programs = []
        for index in range(count):
            at = start + timedelta(hours=2 * index)
            title = f"Programme {index}"
            if index == change_index:
                title = "Regional interruption"
            programs.append(ProgramData(
                epg=epg, start_time=at, end_time=at + timedelta(hours=2), title=title,
            ))
        ProgramData.objects.bulk_create(programs)

    def _stream(self, name, tvg_id):
        return Stream.objects.create(
            name=name, tvg_id=tvg_id, m3u_account=self.account,
            channel_group=self.group, url=f"http://example.invalid/{name}/{tvg_id}",
        )

    def _write_xmltv(self, directory, epgs, *, changed_tvg_id=None, count=14,
                     equivalent_ids=None, declaration_channel_ids=None,
                     step=timedelta(hours=2), duration=timedelta(hours=2)):
        now = timezone.now().replace(microsecond=0)
        start = now - timedelta(hours=12)
        path = Path(directory) / "source.xml"
        with path.open("w", encoding="utf-8") as output:
            output.write('<?xml version="1.0" encoding="UTF-8"?><tv>')
            for epg in epgs:
                output.write(f'<channel id="{epg.tvg_id}"><display-name>{epg.name}</display-name>')
                declared_on = declaration_channel_ids or equivalent_ids
                if equivalent_ids and epg.tvg_id in declared_on:
                    import json
                    payload = json.dumps(
                        sorted(equivalent_ids), ensure_ascii=True, separators=(",", ":"),
                    ).encode("utf-8").hex()
                    output.write(f'<!--dispatcharr-equivalent-ids-v1:{payload}-->')
                output.write('</channel>')
            for epg in epgs:
                for index in range(count):
                    at = start + step * index
                    programme_duration = (
                        duration[index]
                        if isinstance(duration, (tuple, list)) else duration
                    )
                    stop = at + programme_duration
                    title = (
                        f"Regional interruption {index}"
                        if epg.tvg_id == changed_tvg_id and index == 6
                        else f"Programme {index}"
                    )
                    output.write(
                        f'<programme start="{at.strftime("%Y%m%d%H%M%S %z")}" '
                        f'stop="{stop.strftime("%Y%m%d%H%M%S %z")}" '
                        f'channel="{epg.tvg_id}"><title>{title}</title></programme>'
                    )
            output.write("</tv>")
        self.source.file_path = str(path)
        self.source.status = EPGSource.STATUS_SUCCESS
        self.source.updated_at = timezone.now()
        self.source.save(update_fields=["file_path", "status", "updated_at"])
        return path

    def _snapshot(self, authorize_declarations=False):
        settings = {
            "rules": f"{self.group.name} = 301", "grouping_mode": "epg_identity_name",
        }
        if authorize_declarations:
            source_id, digest = _source_grant_key(self.source)
            settings["authorized_equivalence_sources"] = f"{source_id}:{digest}"
        config, errors, _warnings = load_config(
            settings, set(),
        )
        self.assertFalse(errors)
        return _read_snapshot(config), config

    def test_official_programdata_proves_two_tvg_ids_share_a_schedule(self):
        first = self._epg("schedule.first")
        second = self._epg("schedule.second")
        self._programs(first)
        self._programs(second)
        self._stream("Example Service HD", "schedule.first")
        self._stream("Example Service 4K", "schedule.second")

        snapshot, _config = self._snapshot()
        streams = snapshot.streams[(None, self.group.name)]
        self.assertEqual(len({stream.epg_identity for stream in streams}), 1)
        self.assertEqual(streams[0].epg_identity[0], "schedule_equivalent")

    def test_official_programdata_detects_a_regional_schedule_contradiction(self):
        first = self._epg("regional.first")
        second = self._epg("regional.second")
        self._programs(first)
        self._programs(second, change_index=6)
        stream_first = self._stream("Regional Service HD", "regional.first")
        stream_second = self._stream("Regional Service 4K", "regional.second")

        snapshot, config = self._snapshot()
        streams = snapshot.streams[(None, self.group.name)]
        self.assertNotEqual(streams[0].epg_identity, streams[1].epg_identity)
        from automap_channelarr.names import build_channel_entries
        entries = build_channel_entries(streams, config)
        self.assertEqual(len(entries), 2)
        self.assertEqual({entry.epg_identity for entry in entries}, {
            streams[0].epg_identity, streams[1].epg_identity,
        })

        first_channel = Channel.objects.create(
            channel_number=311, name="Regional Service", tvg_id="regional.first",
            epg_data=first, channel_group=self.group, user_level=0,
        )
        second_channel = Channel.objects.create(
            channel_number=312, name="Regional Service HD", tvg_id="regional.second",
            epg_data=second, channel_group=self.group, user_level=0,
        )
        ChannelStream.objects.create(channel=first_channel, stream=stream_first, order=0)
        ChannelStream.objects.create(channel=second_channel, stream=stream_second, order=0)
        state = (
            MappingState()
            .remember(config.rules[0].pool_id, "regional-a", str(first_channel.uuid))
            .remember(config.rules[0].pool_id, "regional-b", str(second_channel.uuid))
        )
        with tempfile.TemporaryDirectory(prefix="automap-official-regional-conflict-") as data_dir:
            save_state(str(Path(data_dir) / "state.json"), state)
            context = {
                "logger": logging.getLogger("automap-official-regional-conflict"),
                "settings": {
                    "rules": f"{self.group.name} = 311",
                    "grouping_mode": "epg_identity_name",
                },
                "data_dir": data_dir,
            }
            with self.assertLogs(context["logger"], level="INFO") as captured:
                dry = Plugin().run("dry_run", {}, context)
            output = "\n".join(captured.output)
            self.assertEqual(dry["status"], "success", dry)
            self.assertNotIn("would update", output)
            self.assertNotIn("would merge", output)

            applied = Plugin().run("run_now", {}, context)
        self.assertEqual(applied["status"], "success", applied)
        self.assertEqual(set(Channel.objects.filter(
            channel_group=self.group,
        ).values_list("pk", flat=True)), {first_channel.pk, second_channel.pk})
        self.assertEqual(set(ChannelStream.objects.filter(
            channel=first_channel,
        ).values_list("stream_id", flat=True)), {stream_first.pk})
        self.assertEqual(set(ChannelStream.objects.filter(
            channel=second_channel,
        ).values_list("stream_id", flat=True)), {stream_second.pk})

    def test_insufficient_programdata_remains_unknown_and_does_not_merge_ids(self):
        first = self._epg("sparse.first")
        second = self._epg("sparse.second")
        ProgramData.objects.create(
            epg=first, start_time=timezone.now(),
            end_time=timezone.now() + timedelta(hours=1), title="One shared event",
        )
        ProgramData.objects.create(
            epg=second, start_time=timezone.now(),
            end_time=timezone.now() + timedelta(hours=1), title="One shared event",
        )
        self._stream("Sparse Service HD", "sparse.first")
        self._stream("Sparse Service 4K", "sparse.second")

        snapshot, _config = self._snapshot()
        streams = snapshot.streams[(None, self.group.name)]
        self.assertNotEqual(streams[0].epg_identity, streams[1].epg_identity)

    def test_generator_declaration_proves_sparse_clone_identity_from_current_xmltv(self):
        first = self._epg("declared.first")
        clone = self._epg("declared.clone")
        equivalent_ids = {first.tvg_id, clone.tvg_id}
        self._stream("Declared Service HD", first.tvg_id)
        self._stream("Declared Service 4K", clone.tvg_id)
        with tempfile.TemporaryDirectory(prefix="automap-declared-equivalence-") as directory:
            self._write_xmltv(directory, (first, clone), count=3, equivalent_ids=equivalent_ids)
            snapshot, _config = self._snapshot(authorize_declarations=True)
        streams = snapshot.streams[(None, self.group.name)]
        self.assertEqual(len({stream.epg_identity for stream in streams}), 1)
        self.assertEqual(streams[0].epg_identity,
                         ("schedule_equivalent", tuple(sorted(equivalent_ids))))

    def test_generator_declaration_is_ignored_without_an_explicit_source_grant(self):
        first = self._epg("untrusted.first")
        clone = self._epg("untrusted.clone")
        self._stream("Untrusted Service HD", first.tvg_id)
        self._stream("Untrusted Service 4K", clone.tvg_id)
        with tempfile.TemporaryDirectory(prefix="automap-untrusted-equivalence-") as directory:
            self._write_xmltv(
                directory, (first, clone), count=3,
                equivalent_ids={first.tvg_id, clone.tvg_id},
            )
            snapshot, _config = self._snapshot(authorize_declarations=False)
        identities = {
            stream.epg_identity for stream in snapshot.streams[(None, self.group.name)]
        }
        self.assertEqual(len(identities), 2)

    def test_deportes2_three_programme_clone_uses_authorized_generator_declaration(self):
        first = self._epg("mdeportes2.es", name="M+ Deportes 2")
        clone = self._epg("arthur", name="M+ Deportes 2")
        first_stream = self._stream("M+ Deportes 2 HD", first.tvg_id)
        clone_stream = self._stream("M+ Deportes 2 UHD", clone.tvg_id)
        now = timezone.now().replace(microsecond=0)
        start = now - timedelta(hours=6)
        durations = (timedelta(hours=12), timedelta(hours=12), timedelta(hours=2))
        cursor = start
        programmes = []
        for duration in durations:
            programmes.append(ProgramData(
                epg=first, start_time=cursor, end_time=cursor + duration,
                title="M+ Deportes 2",
            ))
            cursor += duration
        ProgramData.objects.bulk_create(programmes)
        ProgramData.objects.bulk_create([
            ProgramData(
                epg=clone, start_time=item.start_time, end_time=item.end_time,
                title=item.title,
            )
            for item in programmes
        ])
        with tempfile.TemporaryDirectory(prefix="automap-deportes2-declaration-") as directory:
            self._write_xmltv(
                directory, (first, clone), count=3,
                equivalent_ids={first.tvg_id, clone.tvg_id},
                step=timedelta(hours=12), duration=durations,
            )
            snapshot, _config = self._snapshot(authorize_declarations=True)
        identities = {
            stream.epg_identity
            for stream in snapshot.streams[(None, self.group.name)]
        }
        self.assertEqual(identities, {
            ("schedule_equivalent", ("arthur", "mdeportes2.es")),
        })
        self.assertEqual({first_stream.pk, clone_stream.pk}, {
            stream.id for stream in snapshot.streams[(None, self.group.name)]
        })

    def test_exact_catalog_name_resolution_matches_transactional_stream_resolver(self):
        epg = self._epg("exact.name.id", name="Exact Catalogue Name")
        stream = self._stream("Exact Catalogue Name", None)
        snapshot, _config = self._snapshot()
        planned = snapshot.streams[(None, self.group.name)][0].epg_identity
        catalog, _index = epg_matching.build_epg_matching_catalog()
        live = _live_stream_identities({stream.pk}, catalog, planned)
        self.assertEqual(planned, ("tvg_id", epg.tvg_id))
        self.assertEqual(live[stream.pk], planned)

    def test_authorized_declaration_is_revalidated_against_current_source_origin(self):
        first = self._epg("revalidate.first")
        clone = self._epg("revalidate.clone")
        self._stream("Revalidation Service HD", first.tvg_id)
        self._stream("Revalidation Service 4K", clone.tvg_id)
        with tempfile.TemporaryDirectory(prefix="automap-revalidate-grant-") as directory:
            self._write_xmltv(
                directory, (first, clone), count=3,
                equivalent_ids={first.tvg_id, clone.tvg_id},
            )
            snapshot, config = self._snapshot(authorize_declarations=True)
            identity = snapshot.streams[(None, self.group.name)][0].epg_identity
            action = types.SimpleNamespace(
                epg_identity=identity,
                authorized_equivalence_sources=config.authorized_equivalence_sources,
            )
            catalog, _index = epg_matching.build_epg_matching_catalog()
            self.assertTrue(_revalidate_schedule_identity(action, catalog))
            self.source.url = "https://guide.example.invalid/replaced.xml"
            self.source.save(update_fields=["url"])
            self.assertFalse(_revalidate_schedule_identity(action, catalog))

    def test_generator_declaration_is_rejected_if_not_repeated_for_every_member(self):
        first = self._epg("partial-declaration.first")
        clone = self._epg("partial-declaration.clone")
        self._stream("Partial Declaration HD", first.tvg_id)
        self._stream("Partial Declaration 4K", clone.tvg_id)
        with tempfile.TemporaryDirectory(prefix="automap-partial-declaration-") as directory:
            self._write_xmltv(
                directory, (first, clone), count=3,
                equivalent_ids={first.tvg_id, clone.tvg_id},
                declaration_channel_ids={first.tvg_id},
            )
            snapshot, _config = self._snapshot()
        streams = snapshot.streams[(None, self.group.name)]
        self.assertNotEqual(streams[0].epg_identity, streams[1].epg_identity)

    def test_programdata_is_used_before_local_files_are_read(self):
        first = self._epg("db.first")
        second = self._epg("db.second")
        self._programs(first)
        self._programs(second)
        self._stream("Database Service HD", "db.first")
        self._stream("Database Service 4K", "db.second")

        with patch(
            "automap_channelarr.epg_equivalence.read_xmltv_evidence",
            side_effect=AssertionError("database evidence was sufficient"),
        ):
            snapshot, _config = self._snapshot()
        streams = snapshot.streams[(None, self.group.name)]
        self.assertEqual(streams[0].epg_identity, streams[1].epg_identity)

    def test_one_existing_compressed_xmltv_file_is_reused_for_all_candidate_ids(self):
        epgs = [self._epg(f"file.{index}") for index in range(3)]
        for index in range(3):
            self._stream(f"File Service {('HD', '4K', 'SD')[index]}", f"file.{index}")
        now = timezone.now().replace(minute=0, second=0, microsecond=0)
        start = now - timedelta(hours=12)
        records = []
        for index in range(14):
            at = start + timedelta(hours=2 * index)
            xml_start = at.strftime("%Y%m%d%H%M%S %z")
            xml_stop = (at + timedelta(hours=2)).strftime("%Y%m%d%H%M%S %z")
            for epg in epgs:
                records.append(
                    f'<programme start="{xml_start}" stop="{xml_stop}" channel="{epg.tvg_id}">'
                    f"<title>Programme {index}</title></programme>"
                )
        xml = ("<?xml version=\"1.0\" encoding=\"UTF-8\"?><tv>"
               + "".join(records) + "</tv>").encode()
        with tempfile.TemporaryDirectory(prefix="automap-existing-xmltv-") as directory:
            path = Path(directory) / "source.xml.gz"
            with gzip.open(path, "wb") as output:
                output.write(xml)
            self.source.file_path = str(path)
            self.source.save(update_fields=["file_path"])
            with patch(
                "automap_channelarr.epg_equivalence.read_xmltv_evidence",
                wraps=read_xmltv_evidence,
            ) as parse_file:
                snapshot, _config = self._snapshot()
            self.assertEqual(parse_file.call_count, 1)
            streams = snapshot.streams[(None, self.group.name)]
            self.assertEqual(len({stream.epg_identity for stream in streams}), 1)

    def test_corrupt_or_unavailable_source_file_leaves_identity_unknown(self):
        first = self._epg("broken.first")
        second = self._epg("broken.second")
        self._stream("Broken Service HD", "broken.first")
        self._stream("Broken Service 4K", "broken.second")
        with tempfile.TemporaryDirectory(prefix="automap-corrupt-xmltv-") as directory:
            path = Path(directory) / "corrupt.xml.gz"
            path.write_bytes(b"not a gzip stream")
            self.source.file_path = str(path)
            self.source.save(update_fields=["file_path"])
            snapshot, _config = self._snapshot()
        streams = snapshot.streams[(None, self.group.name)]
        self.assertNotEqual(streams[0].epg_identity, streams[1].epg_identity)

        with tempfile.TemporaryDirectory(prefix="automap-missing-xmltv-") as directory:
            self.source.file_path = str(Path(directory) / "missing.xml")
            self.source.save(update_fields=["file_path"])
            snapshot, _config = self._snapshot()
        streams = snapshot.streams[(None, self.group.name)]
        self.assertNotEqual(streams[0].epg_identity, streams[1].epg_identity)
        self.assertEqual(first.tvg_id, "broken.first")
        self.assertEqual(second.tvg_id, "broken.second")

    def test_stale_programdata_cannot_keep_an_old_equivalence(self):
        first = self._epg("stale.first")
        second = self._epg("stale.second")
        self._programs(first)
        self._programs(second)
        self.source.updated_at = timezone.now() - timedelta(days=4)
        self.source.save(update_fields=["updated_at"])
        self._stream("Stale Service HD", "stale.first")
        self._stream("Stale Service 4K", "stale.second")

        snapshot, _config = self._snapshot()
        streams = snapshot.streams[(None, self.group.name)]
        self.assertNotEqual(streams[0].epg_identity, streams[1].epg_identity)

    def test_local_xmltv_requires_active_recent_successful_source_metadata(self):
        first = self._epg("source-state.first")
        second = self._epg("source-state.second")
        self._stream("Source State Service HD", first.tvg_id)
        self._stream("Source State Service 4K", second.tvg_id)
        with tempfile.TemporaryDirectory(prefix="automap-source-state-") as directory:
            self._write_xmltv(directory, (first, second))
            for case in ("inactive", "stale", "failed", "file-ahead-of-status"):
                with self.subTest(case=case):
                    self.source.refresh_from_db()
                    self.source.is_active = True
                    self.source.status = EPGSource.STATUS_SUCCESS
                    self.source.updated_at = timezone.now()
                    if case == "inactive":
                        self.source.is_active = False
                    elif case == "stale":
                        self.source.updated_at = timezone.now() - timedelta(days=4)
                    elif case == "failed":
                        self.source.status = EPGSource.STATUS_ERROR
                    elif case == "file-ahead-of-status":
                        self.source.updated_at = timezone.now() - timedelta(minutes=5)
                    self.source.save(update_fields=["is_active", "status", "updated_at"])
                    with patch(
                        "automap_channelarr.epg_equivalence.read_xmltv_evidence",
                        wraps=read_xmltv_evidence,
                    ) as parser:
                        snapshot, _config = self._snapshot()
                    streams = snapshot.streams[(None, self.group.name)]
                    self.assertFalse(any(
                        identity is not None and identity[0] == "schedule_equivalent"
                        for identity in (stream.epg_identity for stream in streams)
                    ))
                    self.assertEqual(parser.call_count, 0)

    def test_local_xmltv_result_is_discarded_if_source_enters_refresh_during_scan(self):
        first = self._epg("refreshing.first")
        second = self._epg("refreshing.second")
        self._stream("Refreshing Service HD", first.tvg_id)
        self._stream("Refreshing Service 4K", second.tvg_id)
        with tempfile.TemporaryDirectory(prefix="automap-refresh-race-") as directory:
            self._write_xmltv(directory, (first, second))
            original_reader = read_xmltv_evidence

            def mark_refreshing(path, tvg_ids, now):
                parsed = original_reader(path, tvg_ids, now)
                EPGSource.objects.filter(pk=self.source.pk).update(
                    status=EPGSource.STATUS_FETCHING,
                )
                return parsed

            with patch(
                "automap_channelarr.epg_equivalence.read_xmltv_evidence",
                side_effect=mark_refreshing,
            ) as parser:
                snapshot, _config = self._snapshot()
            self.assertEqual(parser.call_count, 1)
        streams = snapshot.streams[(None, self.group.name)]
        self.assertFalse(any(
            identity is not None and identity[0] == "schedule_equivalent"
            for identity in (stream.epg_identity for stream in streams)
        ))

    def test_local_xmltv_relevant_row_cap_discards_partial_schedule(self):
        first = self._epg("row-cap.first")
        with tempfile.TemporaryDirectory(prefix="automap-row-cap-") as directory:
            path = self._write_xmltv(directory, (first,))
            with patch(
                "automap_channelarr.epg_equivalence.MAX_XMLTV_ROWS_PER_SOURCE", 2,
            ):
                with self.assertRaisesRegex(ValueError, "row limit"):
                    read_xmltv_schedules(
                        path, {first.tvg_id}, timezone.now(),
                    )

    def test_unprocessed_contradictory_xmltv_cannot_be_hidden_by_old_database_equivalence(self):
        first = self._epg("fresh.first")
        second = self._epg("fresh.second")
        self._programs(first)
        self._programs(second)
        self._stream("Fresh Service HD", first.tvg_id)
        self._stream("Fresh Service 4K", second.tvg_id)
        with tempfile.TemporaryDirectory(prefix="automap-current-xmltv-") as directory:
            self._write_xmltv(directory, (first, second), changed_tvg_id=second.tvg_id)
            # Dispatcharr's last-success timestamp predates the changed local
            # file, so the apparently equivalent ProgramData is no longer
            # trustworthy for a destructive identity decision.
            self.source.refresh_from_db()
            self.source.updated_at = timezone.now() - timedelta(minutes=5)
            self.source.save(update_fields=["updated_at"])
            with patch(
                "automap_channelarr.epg_equivalence.read_xmltv_evidence",
                wraps=read_xmltv_evidence,
            ) as parser:
                snapshot, _config = self._snapshot()
            self.assertEqual(parser.call_count, 0)
        streams = snapshot.streams[(None, self.group.name)]
        self.assertNotEqual(streams[0].epg_identity, streams[1].epg_identity)

    def test_current_programdata_contradiction_is_not_replaced_by_matching_local_feed(self):
        first = self._epg("current-conflict.first")
        second = self._epg("current-conflict.second")
        self._programs(first)
        self._programs(second, change_index=6)
        self._stream("Current Conflict HD", first.tvg_id)
        self._stream("Current Conflict 4K", second.tvg_id)
        with tempfile.TemporaryDirectory(prefix="automap-current-conflict-") as directory:
            # The stored XMLTV agrees, but Dispatcharr has already parsed a
            # newer contradictory schedule into ProgramData.
            self._write_xmltv(directory, (first, second))
            with patch(
                "automap_channelarr.epg_equivalence.read_xmltv_evidence",
                wraps=read_xmltv_evidence,
            ) as parser:
                snapshot, _config = self._snapshot()
            self.assertEqual(parser.call_count, 0)
        streams = snapshot.streams[(None, self.group.name)]
        self.assertNotEqual(streams[0].epg_identity, streams[1].epg_identity)


    def test_real_fusion_revalidates_equivalence_and_preserves_survivor_identity(self):
        first = self._epg("fusion.first")
        second = self._epg("fusion.second")
        self._programs(first)
        self._programs(second)
        stream_first = self._stream("Fusion Service HD", "fusion.first")
        stream_second = self._stream("Fusion Service 4K", "fusion.second")
        survivor = Channel.objects.create(
            channel_number=301, name="Survivor label", tvg_id="fusion.first",
            epg_data=first, channel_group=self.group, user_level=0,
        )
        redundant = Channel.objects.create(
            channel_number=302, name="Fusion Service HD", tvg_id="fusion.second",
            epg_data=second, channel_group=self.group, user_level=0,
        )
        ChannelStream.objects.create(channel=survivor, stream=stream_first, order=0)
        ChannelStream.objects.create(channel=redundant, stream=stream_second, order=0)
        original = (survivor.pk, survivor.uuid, survivor.channel_number, survivor.epg_data_id,
                    survivor.tvg_id)
        config, errors, _warnings = load_config(
            {"rules": f"{self.group.name} = 301", "grouping_mode": "epg_identity_name"}, set(),
        )
        self.assertFalse(errors)
        state = (
            MappingState()
            .remember(config.rules[0].pool_id, "owned-a", str(survivor.uuid))
            .remember(config.rules[0].pool_id, "owned-b", str(redundant.uuid))
        )
        with tempfile.TemporaryDirectory(prefix="automap-official-schedule-merge-") as data_dir:
            save_state(str(Path(data_dir) / "state.json"), state)
            result = Plugin().run(
                "run_now", {},
                {
                    "logger": logging.getLogger("automap-official-schedule-merge"),
                    "settings": {
                        "rules": f"{self.group.name} = 301",
                        "grouping_mode": "epg_identity_name",
                    },
                    "data_dir": data_dir,
                },
            )
        self.assertEqual(result["status"], "success", result)
        survivor.refresh_from_db()
        self.assertEqual(
            (survivor.pk, survivor.uuid, survivor.channel_number,
             survivor.epg_data_id, survivor.tvg_id), original,
        )
        self.assertFalse(Channel.objects.filter(pk=redundant.pk).exists())
        self.assertEqual(
            set(ChannelStream.objects.filter(channel=survivor).values_list("stream_id", flat=True)),
            {stream_first.pk, stream_second.pk},
        )

    def test_champions_equivalence_fuses_assigned_and_stream_anchored_channels(self):
        first = self._epg("chapio")
        second = self._epg("mligadecampeones.es")
        self._programs(first)
        self._programs(second)
        streams = [
            self._stream("Champions provider one", first.tvg_id),
            self._stream("Champions provider two", second.tvg_id),
            self._stream("Champions provider three", second.tvg_id),
        ]
        channels = [
            Channel.objects.create(
                channel_number=number, name=f"Old label {number}",
                tvg_id=epg.tvg_id if epg else None, epg_data=epg,
                channel_group=self.group, user_level=0,
            )
            for number, epg in ((15, first), (16, second), (10015, None))
        ]
        for channel, stream in zip(channels, streams):
            ChannelStream.objects.create(channel=channel, stream=stream, order=0)
        config, errors, _warnings = load_config(
            {"rules": f"{self.group.name} = 15", "grouping_mode": "epg_identity_name"}, set(),
        )
        self.assertFalse(errors)
        state = MappingState()
        for index, channel in enumerate(channels):
            state = state.remember(config.rules[0].pool_id, f"owned-{index}", str(channel.uuid))
        with tempfile.TemporaryDirectory(prefix="automap-champions-identity-") as data_dir:
            save_state(str(Path(data_dir) / "state.json"), state)
            result = Plugin().run(
                "run_now", {},
                {
                    "logger": logging.getLogger("automap-champions-identity"),
                    "settings": {
                        "rules": f"{self.group.name} = 15",
                        "grouping_mode": "epg_identity_name",
                    },
                    "data_dir": data_dir,
                },
            )
        self.assertEqual(result["status"], "success", result)
        self.assertEqual(Channel.objects.filter(channel_group=self.group).count(), 1)
        survivor = Channel.objects.get(channel_group=self.group)
        self.assertEqual(survivor.channel_number, 15)
        self.assertEqual(
            set(ChannelStream.objects.filter(channel=survivor).values_list("stream_id", flat=True)),
            {stream.pk for stream in streams},
        )

    def test_real_dry_run_with_schedule_evidence_does_not_write_database_or_state(self):
        first = self._epg("dryrun.first")
        second = self._epg("dryrun.second")
        self._programs(first)
        self._programs(second)
        stream_first = self._stream("Dry Run Service HD", "dryrun.first")
        stream_second = self._stream("Dry Run Service 4K", "dryrun.second")
        survivor = Channel.objects.create(
            channel_number=301, name="Dry Run Keeper", tvg_id="dryrun.first",
            epg_data=first, channel_group=self.group, user_level=0,
        )
        redundant = Channel.objects.create(
            channel_number=302, name="Dry Run Service 4K", tvg_id="dryrun.second",
            epg_data=second, channel_group=self.group, user_level=0,
        )
        ChannelStream.objects.create(channel=survivor, stream=stream_first, order=0)
        ChannelStream.objects.create(channel=redundant, stream=stream_second, order=0)
        config, errors, _warnings = load_config(
            {"rules": f"{self.group.name} = 301", "grouping_mode": "epg_identity_name"}, set(),
        )
        self.assertFalse(errors)
        state = (
            MappingState()
            .remember(config.rules[0].pool_id, "dryrun-a", str(survivor.uuid))
            .remember(config.rules[0].pool_id, "dryrun-b", str(redundant.uuid))
        )
        models = (Channel, ChannelStream, Stream, EPGSource, EPGData, ProgramData)
        before = {
            model._meta.label: tuple(
                tuple(row) for row in model.objects.order_by("pk").values_list(
                    *(field.attname for field in model._meta.concrete_fields)
                )
            )
            for model in models
        }
        with tempfile.TemporaryDirectory(prefix="automap-official-schedule-dryrun-") as data_dir:
            state_path = Path(data_dir) / "state.json"
            save_state(str(state_path), state)
            state_before = state_path.read_bytes()
            result = Plugin().run(
                "dry_run", {},
                {
                    "logger": logging.getLogger("automap-official-schedule-dryrun"),
                    "settings": {
                        "rules": f"{self.group.name} = 301",
                        "grouping_mode": "epg_identity_name",
                    },
                    "data_dir": data_dir,
                },
            )
            self.assertEqual(state_path.read_bytes(), state_before)
        self.assertEqual(result["status"], "success", result)
        after = {
            model._meta.label: tuple(
                tuple(row) for row in model.objects.order_by("pk").values_list(
                    *(field.attname for field in model._meta.concrete_fields)
                )
            )
            for model in models
        }
        self.assertEqual(after, before)

    def test_schedule_equivalence_is_revalidated_before_merge_apply(self):
        from django.db import transaction
        from automap_channelarr.planner import MergeChannels, plan
        from automap_channelarr.plugin import _apply

        first = self._epg("revalidate.first")
        second = self._epg("revalidate.second")
        self._programs(first)
        self._programs(second)
        stream_first = self._stream("Revalidate Service HD", "revalidate.first")
        stream_second = self._stream("Revalidate Service 4K", "revalidate.second")
        survivor = Channel.objects.create(
            channel_number=301, name="Revalidate Keeper", tvg_id="revalidate.first",
            epg_data=first, channel_group=self.group, user_level=0,
        )
        redundant = Channel.objects.create(
            channel_number=302, name="Revalidate Service 4K", tvg_id="revalidate.second",
            epg_data=second, channel_group=self.group, user_level=0,
        )
        ChannelStream.objects.create(channel=survivor, stream=stream_first, order=0)
        ChannelStream.objects.create(channel=redundant, stream=stream_second, order=0)
        config, errors, _warnings = load_config(
            {"rules": f"{self.group.name} = 301", "grouping_mode": "epg_identity_name"}, set(),
        )
        self.assertFalse(errors)
        state = (
            MappingState()
            .remember(config.rules[0].pool_id, "revalidate-a", str(survivor.uuid))
            .remember(config.rules[0].pool_id, "revalidate-b", str(redundant.uuid))
        )
        snapshot, _config = self._snapshot()
        run = plan(config, snapshot, state, timezone.now())
        self.assertTrue(any(isinstance(action, MergeChannels) for action in run.actions))
        before_links = set(ChannelStream.objects.values_list("channel_id", "stream_id"))
        ProgramData.objects.filter(epg=second, title="Programme 6").update(
            title="New regional programme",
        )
        with self.assertRaisesRegex(RuntimeError, "schedule equivalence evidence changed"):
            with transaction.atomic():
                _apply(run, ownership_state=state)
        self.assertEqual(Channel.objects.filter(pk__in=(survivor.pk, redundant.pk)).count(), 2)
        self.assertEqual(set(ChannelStream.objects.values_list("channel_id", "stream_id")), before_links)

    def test_cross_group_schedule_equivalence_revalidates_before_merge_apply(self):
        from django.db import transaction
        from automap_channelarr.planner import MergeChannels, plan
        from automap_channelarr.plugin import _apply

        first = self._epg("cross-revalidate.first")
        second = self._epg("cross-revalidate.second")
        self._programs(first)
        self._programs(second)
        fourk_group = ChannelGroup.objects.create(name="Cross revalidation 4K")
        stream_first = self._stream("Cross revalidation SPORT", "cross-revalidate.first")
        stream_second = Stream.objects.create(
            name="Cross revalidation UHD", tvg_id="cross-revalidate.second",
            m3u_account=self.account, channel_group=fourk_group,
            url="http://example.invalid/cross-revalidation/4k",
        )
        survivor = Channel.objects.create(
            channel_number=5000, name="Cross revalidation keeper",
            tvg_id="cross-revalidate.first", epg_data=first,
            channel_group=self.group, user_level=0,
        )
        redundant = Channel.objects.create(
            channel_number=3000, name="Cross revalidation UHD",
            tvg_id="cross-revalidate.second", epg_data=second,
            channel_group=fourk_group, user_level=0,
        )
        ChannelStream.objects.create(channel=survivor, stream=stream_first, order=0)
        ChannelStream.objects.create(channel=redundant, stream=stream_second, order=0)
        settings = {
            "rules": f"{self.group.name} = 5000\n{fourk_group.name} = 3000",
            "grouping_mode": "epg_identity_name",
        }
        config, errors, _warnings = load_config(settings, {self.account.name})
        self.assertFalse(errors)
        state = (
            MappingState()
            .remember(config.rules[0].pool_id, "cross-revalidate-a", str(survivor.uuid))
            .remember(config.rules[1].pool_id, "cross-revalidate-b", str(redundant.uuid))
        )
        snapshot = _read_snapshot(config)
        run = plan(config, snapshot, state, timezone.now())
        merges = [action for action in run.actions if isinstance(action, MergeChannels)]
        self.assertEqual(len(merges), 1)
        self.assertEqual(merges[0].group_id, self.group.pk)
        before_links = set(ChannelStream.objects.values_list("channel_id", "stream_id"))
        ProgramData.objects.filter(epg=second, title="Programme 6").update(
            title="New cross-group regional programme",
        )
        with self.assertRaisesRegex(RuntimeError, "schedule equivalence evidence changed"):
            with transaction.atomic():
                _apply(run, ownership_state=state)
        self.assertEqual(Channel.objects.filter(pk__in=(survivor.pk, redundant.pk)).count(), 2)
        survivor.refresh_from_db()
        redundant.refresh_from_db()
        self.assertEqual(survivor.channel_group_id, self.group.pk)
        self.assertEqual(redundant.channel_group_id, fourk_group.pk)
        self.assertEqual(set(ChannelStream.objects.values_list("channel_id", "stream_id")), before_links)

    def test_snapshot_performance_with_80_independent_name_candidates(self):
        count = 80
        epgs = []
        streams = []
        for index in range(count):
            for quality in ("HD", "4K"):
                tvg_id = f"perf.{index}.{quality.lower()}"
                epgs.append(EPGData(
                    epg_source=self.source, tvg_id=tvg_id,
                    name=f"Performance Channel {index:03d}",
                ))
        EPGData.objects.bulk_create(epgs)
        epgs = list(EPGData.objects.filter(epg_source=self.source, tvg_id__startswith="perf."))
        account = self.account
        for epg in epgs:
            quality = epg.tvg_id.rsplit(".", 1)[1].upper()
            index = int(epg.tvg_id.split(".")[1])
            streams.append(Stream(
                name=f"Performance Channel {index:03d} {quality}",
                tvg_id=epg.tvg_id, m3u_account=account,
                channel_group=self.group,
                url=f"http://example.invalid/perf/{epg.tvg_id}",
            ))
        Stream.objects.bulk_create(streams)
        now = timezone.now()
        start = now - timedelta(hours=12)
        programs = []
        for epg in epgs:
            for index in range(14):
                at = start + timedelta(hours=2 * index)
                programs.append(ProgramData(
                    epg=epg, start_time=at, end_time=at + timedelta(hours=2),
                    title=f"Performance Programme {index}",
                ))
        ProgramData.objects.bulk_create(programs)

        tracemalloc.start()
        started = time.perf_counter()
        snapshot, _config = self._snapshot()
        elapsed = time.perf_counter() - started
        _current, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        logger = logging.getLogger("automap-official-performance")
        logger.info(
            "EPG equivalence benchmark: %s streams, %s EPG identities, %s programs, "
            "80 same-name candidate pairs; snapshot %.3fs, peak Python allocations %.1f MiB",
            len(streams), len(epgs), len(programs), elapsed, peak / (1024 * 1024),
        )
        self.assertEqual(len(snapshot.streams[(None, self.group.name)]), 2 * count)
        self.assertLess(elapsed, 15.0)

    def test_global_xmltv_fallback_reads_once_for_many_groups_and_100k_programmes(self):
        candidate_groups = 20
        candidate_epgs = []
        new_streams = []
        for index in range(candidate_groups):
            for quality in ("HD", "4K"):
                tvg_id = f"global.candidate.{index:02d}.{quality.lower()}"
                candidate_epgs.append(EPGData(
                    epg_source=self.source, tvg_id=tvg_id,
                    name=f"Global Candidate {index:02d}",
                ))
        EPGData.objects.bulk_create(candidate_epgs)
        candidate_epgs = list(EPGData.objects.filter(
            epg_source=self.source, tvg_id__startswith="global.candidate.",
        ).order_by("tvg_id"))
        for epg in candidate_epgs:
            quality = epg.tvg_id.rsplit(".", 1)[1].upper()
            index = int(epg.tvg_id.split(".")[2])
            new_streams.append(Stream(
                name=f"Global Candidate {index:02d} {quality}",
                tvg_id=epg.tvg_id, m3u_account=self.account,
                channel_group=self.group,
                url=f"http://example.invalid/global/{epg.tvg_id}",
            ))
        Stream.objects.bulk_create(new_streams)

        now = timezone.now().replace(microsecond=0)
        start = now - timedelta(hours=12)
        with tempfile.TemporaryDirectory(prefix="automap-global-xmltv-") as directory:
            path = Path(directory) / "global.xml"
            with path.open("w", encoding="utf-8", buffering=1024 * 1024) as output:
                output.write('<?xml version="1.0" encoding="UTF-8"?><tv>')
                for channel_index in range(1000):
                    channel_id = (
                        candidate_epgs[channel_index].tvg_id
                        if channel_index < len(candidate_epgs)
                        else f"global.unmatched.{channel_index:04d}"
                    )
                    output.write(
                        f'<channel id="{channel_id}"><display-name>Global {channel_index}</display-name></channel>'
                    )
                for channel_index in range(1000):
                    channel_id = (
                        candidate_epgs[channel_index].tvg_id
                        if channel_index < len(candidate_epgs)
                        else f"global.unmatched.{channel_index:04d}"
                    )
                    for programme_index in range(100):
                        at = start + timedelta(minutes=20 * programme_index)
                        stop = at + timedelta(minutes=20)
                        output.write(
                            f'<programme start="{at.strftime("%Y%m%d%H%M%S %z")}" '
                            f'stop="{stop.strftime("%Y%m%d%H%M%S %z")}" '
                            f'channel="{channel_id}"><title>Global group '
                            f'{channel_index // 2} programme {programme_index}</title></programme>'
                        )
                output.write("</tv>")
            self.source.file_path = str(path)
            self.source.status = EPGSource.STATUS_SUCCESS
            self.source.updated_at = timezone.now()
            self.source.save(update_fields=["file_path", "status", "updated_at"])

            with patch(
                "automap_channelarr.epg_equivalence.read_xmltv_evidence",
                wraps=read_xmltv_evidence,
            ) as parse_file:
                started = time.perf_counter()
                snapshot, _config = self._snapshot()
                elapsed = time.perf_counter() - started
            self.assertEqual(parse_file.call_count, 1)
            self.assertEqual(len(parse_file.call_args.args[1]), candidate_groups * 2)
            streams = snapshot.streams[(None, self.group.name)]
            identities = {stream.epg_identity for stream in streams if stream.tvg_id.startswith("global.candidate.")}
            self.assertEqual(len(identities), candidate_groups)
            self.assertTrue(all(identity[0] == "schedule_equivalent" for identity in identities))
            logger = logging.getLogger("automap-global-xmltv-benchmark")
            logger.info(
                "Global XMLTV fallback benchmark: 1,000 channels, 100,000 programs, "
                "%d candidate identities across %d groups; one scan in %.3fs",
                candidate_groups * 2, candidate_groups, elapsed,
            )
            self.assertLess(elapsed, 30.0)

    def test_global_xmltv_fallback_collapses_40_identical_epgs_to_one_identity(self):
        epgs = [
            self._epg(f"identical.clone.{index:02d}", f"Unrelated label {index:02d}")
            for index in range(40)
        ]
        for index, epg in enumerate(epgs):
            self._stream(f"Provider name {index:02d}", epg.tvg_id)

        now = timezone.now().replace(microsecond=0)
        start = now - timedelta(hours=2)
        with tempfile.TemporaryDirectory(prefix="automap-identical-xmltv-") as directory:
            path = Path(directory) / "identical.xml"
            with path.open("w", encoding="utf-8") as output:
                output.write('<?xml version="1.0" encoding="UTF-8"?><tv>')
                for epg in epgs:
                    output.write(f'<channel id="{epg.tvg_id}"><display-name>{epg.name}</display-name></channel>')
                for epg in epgs:
                    for index in range(36):
                        at = start + timedelta(hours=index)
                        stop = at + timedelta(hours=1)
                        output.write(
                            f'<programme start="{at.strftime("%Y%m%d%H%M%S %z")}" '
                            f'stop="{stop.strftime("%Y%m%d%H%M%S %z")}" '
                            f'channel="{epg.tvg_id}"><title>Identical programme {index}</title></programme>'
                        )
                output.write("</tv>")
            self.source.file_path = str(path)
            self.source.updated_at = timezone.now()
            self.source.status = EPGSource.STATUS_SUCCESS
            self.source.save(update_fields=["file_path", "updated_at", "status"])

            with (
                patch(
                    "automap_channelarr.epg_equivalence.read_xmltv_evidence",
                    wraps=read_xmltv_evidence,
                ) as parse_file,
                patch(
                    "automap_channelarr.epg_equivalence.compare_schedules",
                    wraps=compare_schedules,
                ) as compare,
            ):
                snapshot, _config = self._snapshot()

        streams = snapshot.streams[(None, self.group.name)]
        identities = {stream.epg_identity for stream in streams}
        self.assertEqual(len(streams), 40)
        self.assertEqual(len(identities), 1)
        self.assertEqual(parse_file.call_count, 1)
        # One representative comparison for the DB's empty schedules, then
        # one for the local XMLTV evidence; never 40*39/2 pair checks.
        self.assertEqual(compare.call_count, 2)



if __name__ == "__main__":
    import unittest

    unittest.main()
