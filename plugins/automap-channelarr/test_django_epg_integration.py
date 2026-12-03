"""Django database integration checks against Dispatcharr's native EPG matcher."""

from __future__ import annotations

import sys
import types
import unittest
import logging
import tempfile
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import django

try:
    django.setup()
except RuntimeError:
    pass

from django.test import TestCase  # noqa: E402
from django.utils import timezone as django_timezone  # noqa: E402

from apps.channels import epg_matching  # noqa: E402
from apps.channels.models import (  # noqa: E402
    Channel, ChannelGroup, ChannelGroupM3UAccount, ChannelProfile,
    ChannelProfileMembership, ChannelStream, Logo, Recording,
    RecurringRecordingRule, Stream,
)
from apps.epg.models import EPGData, EPGSource, ProgramData  # noqa: E402
from apps.m3u.models import M3UAccount  # noqa: E402

_plugin_dir = Path(__file__).parent
_package = types.ModuleType("automap_channelarr")
_package.__path__ = [str(_plugin_dir)]
sys.modules.setdefault("automap_channelarr", _package)
from automap_channelarr.config import load_config  # noqa: E402
from automap_channelarr.names import StreamInfo, build_channel_entries  # noqa: E402
from automap_channelarr.plugin import Plugin, _read_snapshot  # noqa: E402
from automap_channelarr.state import MappingState, load_state, save_state  # noqa: E402


class DjangoEPGMatcherIntegrationTests(TestCase):
    def setUp(self):
        self.source = EPGSource.objects.create(
            name="Automap integration XMLTV", source_type="xmltv", priority=10,
        )
        moto_defaults = {
            "epg_source": self.source, "tvg_id": "movistarplus.dazmot",
            "name": "DAZN MOTO",
        }
        if "alternative_names" in {field.name for field in EPGData._meta.fields}:
            moto_defaults["alternative_names"] = ["Moto GP Live"]
        EPGData.objects.create(**moto_defaults)
        EPGData.objects.create(
            epg_source=self.source, tvg_id="dazn.motogp.full", name="DAZN MOTO GP FULL",
        )
        EPGData.objects.create(
            epg_source=self.source, tvg_id="news.one", name="Shared Name",
        )
        EPGData.objects.create(
            epg_source=self.source, tvg_id="news.two", name="Shared Name",
        )

    def test_proven_epg_identity_routes_cross_group_streams_to_first_rule_and_fuses_transactionally(self):
        account = M3UAccount.objects.create(name="Cross-rule account")
        sport_group = ChannelGroup.objects.create(name="Cross SPORT")
        fourk_group = ChannelGroup.objects.create(name="Cross 4K")
        for group in (sport_group, fourk_group):
            ChannelGroupM3UAccount.objects.create(
                channel_group=group, m3u_account=account, enabled=True,
                auto_channel_sync=False,
            )
        epg = EPGData.objects.create(
            epg_source=self.source, tvg_id="cross-rule-service", name="Native service",
        )
        streams = []
        channels = []
        for number, name, group, url_suffix in (
            (5000, "DAZN F1", sport_group, "sport"),
            (3000, "F1 UHD", fourk_group, "4k"),
        ):
            stream = Stream.objects.create(
                name=name,
                tvg_id=("provider-sport-id" if url_suffix == "sport" else "provider-4k-id"),
                m3u_account=account,
                channel_group=group, url=f"http://example.invalid/cross/{url_suffix}",
            )
            channel = Channel.objects.create(
                channel_number=number, name=name,
                tvg_id=("channel-sport-id" if url_suffix == "sport" else "channel-4k-id"),
                epg_data=epg, channel_group=group, user_level=0,
            )
            ChannelStream.objects.create(channel=channel, stream=stream, order=0)
            streams.append(stream)
            channels.append(channel)

        profile = ChannelProfile.objects.create(name="Cross-rule profile")
        for channel in channels:
            membership, _created = ChannelProfileMembership.objects.get_or_create(
                channel=channel, channel_profile=profile,
                defaults={"enabled": True},
            )
            membership.enabled = True
            membership.save(update_fields=("enabled",))
        settings = {
            "rules": "Cross SPORT = 5000\nCross 4K = 3000",
            "grouping_mode": "epg_identity_name",
            "allow_cross_group_merging": True,
            "orphan_grace_days": 0,
        }
        config, errors, _warnings = load_config(settings, {account.name})
        self.assertFalse(errors)
        state = (
            MappingState()
            .remember(config.rules[0].pool_id, "existing-sport", str(channels[0].uuid))
            .remember(config.rules[1].pool_id, "existing-4k", str(channels[1].uuid))
        )

        with tempfile.TemporaryDirectory(prefix="automap-cross-rule-") as data_dir:
            state_path = Path(data_dir) / "state.json"
            save_state(str(state_path), state)
            context = {
                "logger": logging.getLogger("automap-cross-rule"),
                "settings": settings, "data_dir": data_dir,
            }
            before_dry = self._fusion_database_state()
            state_before_dry = state_path.read_bytes()
            dry = Plugin().run("dry_run", {}, context)
            self.assertEqual(dry["status"], "success", dry)
            self.assertEqual(self._fusion_database_state(), before_dry)
            self.assertEqual(state_path.read_bytes(), state_before_dry)

            applied = Plugin().run("run_now", {}, context)
            self.assertEqual(applied["status"], "success", applied)
            channels[0].refresh_from_db()
            self.assertEqual(channels[0].channel_group_id, sport_group.pk)
            self.assertEqual(channels[0].channel_number, 5000)
            self.assertFalse(Channel.objects.filter(pk=channels[1].pk).exists())
            self.assertEqual(
                set(ChannelStream.objects.filter(channel=channels[0]).values_list(
                    "stream_id", flat=True,
                )),
                {stream.pk for stream in streams},
            )
            self.assertEqual(
                ChannelProfileMembership.objects.filter(
                    channel=channels[0], channel_profile=profile, enabled=True,
                ).count(),
                1,
            )
            after_first = self._fusion_database_state()
            repeated = Plugin().run("run_now", {}, context)
            self.assertEqual(repeated["status"], "success", repeated)
            self.assertEqual(self._fusion_database_state(), after_first)

    def test_existing_secondary_group_channel_is_revalidated_and_moved_to_first_rule(self):
        account = M3UAccount.objects.create(name="Cross-rule rehome account")
        sport_group = ChannelGroup.objects.create(name="Rehome SPORT")
        fourk_group = ChannelGroup.objects.create(name="Rehome 4K")
        for group in (sport_group, fourk_group):
            ChannelGroupM3UAccount.objects.create(
                channel_group=group, m3u_account=account, enabled=True,
                auto_channel_sync=False,
            )
        epg = EPGData.objects.create(
            epg_source=self.source, tvg_id="rehome-native-guide", name="Rehome guide",
        )
        streams = [
            Stream.objects.create(
                name=name, tvg_id=f"provider-{index}", m3u_account=account,
                channel_group=group, url=f"http://example.invalid/rehome/{index}",
            )
            for index, (name, group) in enumerate((
                ("DAZN F1", sport_group), ("F1 UHD", fourk_group),
            ))
        ]
        channel = Channel.objects.create(
            channel_number=3000, name="F1 UHD", tvg_id="channel-private",
            epg_data=epg, channel_group=fourk_group, user_level=0,
        )
        for index, stream in enumerate(streams):
            ChannelStream.objects.create(channel=channel, stream=stream, order=index)
        settings = {
            "rules": "Rehome SPORT = 5000\nRehome 4K = 3000",
            "grouping_mode": "epg_identity_name",
            "orphan_grace_days": 0,
        }
        config, errors, _warnings = load_config(settings, {account.name})
        self.assertFalse(errors)
        state = MappingState().remember(
            config.rules[1].pool_id, "legacy-4k", str(channel.uuid),
        )
        with tempfile.TemporaryDirectory(prefix="automap-cross-rehome-") as data_dir:
            save_state(str(Path(data_dir) / "state.json"), state)
            result = Plugin().run("run_now", {}, {
                "logger": logging.getLogger("automap-cross-rehome"),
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
            {stream.pk for stream in streams},
        )

    def test_schedule_equivalent_epgs_from_different_rule_groups_share_one_destination(self):
        account = M3UAccount.objects.create(name="Cross-schedule account")
        first_group = ChannelGroup.objects.create(name="Cross-schedule first")
        second_group = ChannelGroup.objects.create(name="Cross-schedule second")
        third_group = ChannelGroup.objects.create(name="Cross-schedule third")
        self.source.status = EPGSource.STATUS_SUCCESS
        self.source.updated_at = django_timezone.now()
        self.source.save(update_fields=("status", "updated_at"))
        for group in (first_group, second_group, third_group):
            ChannelGroupM3UAccount.objects.create(
                channel_group=group, m3u_account=account, enabled=True,
                auto_channel_sync=False,
            )
        first_epg = EPGData.objects.create(
            epg_source=self.source, tvg_id="cross.schedule.a", name="Guide Alpha",
        )
        second_epg = EPGData.objects.create(
            epg_source=self.source, tvg_id="cross.schedule.b", name="Guide Beta",
        )
        third_epg = EPGData.objects.create(
            epg_source=self.source, tvg_id="cross.schedule.c", name="Guide Gamma",
        )
        now = django_timezone.now().replace(microsecond=0)
        programs = []
        for index in range(14):
            start = now - timedelta(hours=12) + timedelta(hours=2 * index)
            for epg in (first_epg, second_epg, third_epg):
                programs.append(ProgramData(
                    epg=epg, start_time=start, end_time=start + timedelta(hours=2),
                    title=f"Shared programme {index}",
                ))
        ProgramData.objects.bulk_create(programs)
        streams = tuple(
            Stream.objects.create(
                name=name, tvg_id=epg.tvg_id, m3u_account=account,
                channel_group=group, url=f"http://example.invalid/cross-schedule/{suffix}",
            )
            for name, epg, group, suffix in (
                ("Alpha completely unrelated label", first_epg, first_group, "alpha"),
                ("Beta unrelated UHD label", second_epg, second_group, "beta"),
                ("Gamma unrelated service name", third_epg, third_group, "gamma"),
            )
        )
        settings = {
            "rules": (
                "Cross-schedule first = 100\nCross-schedule second = 200\n"
                "Cross-schedule third = 300"
            ),
            "grouping_mode": "epg_identity_name",
            "orphan_grace_days": 0,
        }
        with tempfile.TemporaryDirectory(prefix="automap-cross-schedule-") as data_dir:
            result = Plugin().run("run_now", {}, {
                "logger": logging.getLogger("automap-cross-schedule"),
                "settings": settings, "data_dir": data_dir,
            })

        self.assertEqual(result["status"], "success", result)
        created = list(Channel.objects.filter(
            channel_group=first_group,
        ))
        self.assertEqual(len(created), 1)
        self.assertEqual(Channel.objects.filter(channel_group=second_group).count(), 0)
        self.assertEqual(Channel.objects.filter(channel_group=third_group).count(), 0)
        self.assertEqual(
            set(ChannelStream.objects.filter(channel=created[0]).values_list(
                "stream_id", flat=True,
            )),
            {stream.pk for stream in streams},
        )

    def test_real_xmltv_catalog_keeps_distinct_tvg_identities_and_alias_indexes(self):
        catalog, tvg_index = epg_matching.build_epg_matching_catalog()
        identities = {
            id(row): ("tvg_id", row["tvg_id"].strip().casefold())
            for row in catalog if row.get("tvg_id")
        }
        moto_rows = [row for row in catalog if row.get("tvg_id", "").startswith(("movistar", "dazn.moto"))]
        self.assertEqual(len(moto_rows), 2)
        self.assertNotEqual(identities[id(moto_rows[0])], identities[id(moto_rows[1])])
        self.assertEqual(tvg_index["movistarplus.dazmot"]["id"], moto_rows[0]["id"])

        exact, ambiguous = epg_matching.build_epg_name_matching_indexes(catalog)
        self.assertEqual(exact["dazn moto"]["tvg_id"], "movistarplus.dazmot")
        self.assertEqual(exact["moto gp live"]["tvg_id"], "movistarplus.dazmot")
        # Dispatcharr's native exact-name index selects its priority-ordered
        # representative; ambiguity remains available for normalized fallback.
        self.assertEqual(exact["shared name"]["tvg_id"], "news.one")
        self.assertIn("shared name", ambiguous)

    def test_different_dazn_tvg_ids_are_not_assumed_equivalent(self):
        catalog, _index = epg_matching.build_epg_matching_catalog()
        streams = [
            StreamInfo(1, "DAZN MOTO", "movistarplus.dazmot",
                       epg_identity=("tvg_id", "movistarplus.dazmot")),
            StreamInfo(2, "DAZN MOTO GP FULL", "dazn.motogp.full",
                       epg_identity=("tvg_id", "dazn.motogp.full")),
        ]
        config, errors, _warnings = load_config(
            {"rules": "XMLTV = 100", "grouping_mode": "epg_identity_name"}, set(),
        )
        self.assertFalse(errors)
        entries = build_channel_entries(streams, config)
        self.assertEqual(len(entries), 2)
        self.assertEqual({frozenset(item.id for item in entry.streams) for entry in entries},
                         {frozenset({1}), frozenset({2})})

    def test_name_groups_survive_partial_and_contradictory_epg_identity_in_real_plugin(self):
        account = M3UAccount.objects.create(name="Name base account")
        group = ChannelGroup.objects.create(name="Name base source")
        ChannelGroupM3UAccount.objects.create(
            channel_group=group, m3u_account=account, enabled=True,
            auto_channel_sync=False,
        )
        la_epg = EPGData.objects.create(
            epg_source=self.source, tvg_id="la.one", name="LA 1",
        )
        fixture_names = {
            "LA 1": [("LA 1 HD" if index % 2 else "LA 1", "la.one" if index <= 6 else f"la-unknown-{index}")
                     for index in range(1, 15)],
            "LA 2": [("LA 2 HD", "news.one" if index <= 6 else f"la2-unknown-{index}")
                     for index in range(1, 8)],
            "Shared Name": [("Shared Name HD", "news.one"), ("Shared Name", "news.two"),
                            ("Shared Name FULL", "unlisted.shared")],
        }
        state = MappingState()
        pool_id = f"/{group.name}"
        channels = {}
        expected_streams = {}
        initial_links = {}
        for entry_name, specifications in fixture_names.items():
            created_streams = [
                Stream.objects.create(
                    name=stream_name, tvg_id=tvg_id, m3u_account=account,
                    channel_group=group,
                    url=f"http://example.invalid/{entry_name.replace(' ', '-')}/{index}",
                )
                for index, (stream_name, tvg_id) in enumerate(specifications)
            ]
            channel = Channel.objects.create(
                channel_number=100 + len(channels), name=entry_name,
                tvg_id=specifications[0][1],
                epg_data=la_epg if entry_name == "LA 1" else None,
                channel_group=group, user_level=0,
            )
            ChannelStream.objects.create(channel=channel, stream=created_streams[0], order=0)
            channels[entry_name] = channel
            expected_streams[channel.pk] = (
                {stream.pk for stream in created_streams}
                if entry_name != "Shared Name" else {created_streams[0].pk}
            )
            initial_links.setdefault(channel.pk, set()).add(created_streams[0].pk)
            state = state.remember(pool_id, f"old:{entry_name}", str(channel.uuid))
            if entry_name == "Shared Name":
                contradictory_channel = Channel.objects.create(
                    channel_number=104, name="Shared Name HD", tvg_id="news.two",
                    epg_data=EPGData.objects.get(tvg_id="news.two"),
                    channel_group=group, user_level=0,
                )
                ChannelStream.objects.create(
                    channel=contradictory_channel, stream=created_streams[1], order=0,
                )
                channels["Shared Name conflicting"] = contradictory_channel
                expected_streams[contradictory_channel.pk] = {created_streams[1].pk}
                initial_links.setdefault(contradictory_channel.pk, set()).add(created_streams[1].pk)
                state = state.remember(
                    pool_id, "old:shared-conflict", str(contradictory_channel.uuid)
                )

        config, errors, _warnings = load_config(
            {"rules": f"{group.name} = 100", "grouping_mode": "epg_identity_name"}, set(),
        )
        self.assertFalse(errors)
        with tempfile.TemporaryDirectory(prefix="automap-name-base-") as data_dir:
            save_state(str(Path(data_dir) / "state.json"), state)
            with self.assertLogs("automap-name-base-test", level="WARNING") as captured:
                result = Plugin().run("run_now", {}, {
                    "logger": logging.getLogger("automap-name-base-test"),
                    "settings": {"rules": f"{group.name} = 100", "grouping_mode": "epg_identity_name"},
                    "data_dir": data_dir,
                })

        self.assertEqual(result["status"], "success", result)
        self.assertIn("multiple stream EPG identities are not proven equivalent", "\n".join(captured.output))
        self.assertEqual(set(Channel.objects.filter(channel_group=group).values_list("pk", flat=True)),
                         set(expected_streams))
        for channel_id, stream_ids in expected_streams.items():
            actual = set(ChannelStream.objects.filter(
                channel_id=channel_id
            ).values_list("stream_id", flat=True))
            self.assertTrue(stream_ids.issubset(actual))
        for channel_id, stream_ids in initial_links.items():
            self.assertTrue(stream_ids.issubset(set(ChannelStream.objects.filter(
                channel_id=channel_id
            ).values_list("stream_id", flat=True))))
        self.assertEqual(len(expected_streams[channels["LA 1"].pk]), 14)
        self.assertEqual(len(expected_streams[channels["LA 2"].pk]), 7)
        self.assertEqual(len(fixture_names["Shared Name"]), 3)
        channels["Shared Name"].refresh_from_db()
        self.assertIsNone(channels["Shared Name"].epg_data_id)
        self.assertEqual(channels["Shared Name"].tvg_id, "news.one")
        channels["Shared Name conflicting"].refresh_from_db()
        self.assertEqual(channels["Shared Name conflicting"].epg_data_id,
                         EPGData.objects.get(tvg_id="news.two").id)

    def test_assigned_schedule_equivalence_overrides_conflicting_stream_identity_and_fuses_all_49(self):
        account = M3UAccount.objects.create(name="LaLiga authoritative EPG account")
        group = ChannelGroup.objects.create(name="LaLiga authoritative EPG source")
        ChannelGroupM3UAccount.objects.create(
            channel_group=group, m3u_account=account, enabled=True,
            auto_channel_sync=False,
        )
        self.source.status = EPGSource.STATUS_SUCCESS
        self.source.updated_at = django_timezone.now()
        self.source.save(update_fields=("status", "updated_at"))
        mliga = EPGData.objects.create(
            epg_source=self.source, tvg_id="mliga", name="M+ LaLigaTV",
        )
        mlaliga = EPGData.objects.create(
            epg_source=self.source, tvg_id="mlaliga.es", name="M+ LaLigaTV",
        )
        EPGData.objects.create(
            epg_source=self.source, tvg_id="mliguh", name="M+ LaLigaTV 4K",
        )
        start = django_timezone.now() - timedelta(hours=12)
        ProgramData.objects.bulk_create([
            ProgramData(
                epg=epg,
                start_time=start + timedelta(hours=2 * index),
                end_time=start + timedelta(hours=2 * (index + 1)),
                title=f"LaLiga fixture programme {index}",
            )
            for epg in (mliga, mlaliga)
            for index in range(14)
        ])

        survivor = Channel.objects.create(
            channel_number=1, name="M+ LaLigaTV", tvg_id="provider.la-liga-a",
            epg_data=mliga, channel_group=group, user_level=0,
        )
        redundant = Channel.objects.create(
            channel_number=2, name="M+ LaLigaTVHD 235", tvg_id="provider.la-liga-b",
            epg_data=mlaliga, channel_group=group, user_level=0,
        )
        survivor_identity = (survivor.pk, str(survivor.uuid), survivor.channel_number)
        created_streams = []
        for index in range(42):
            if index == 0:
                name, tvg_id = "M+ LaLigaTV", "mliga"
            elif index == 1:
                # The exact-name fallback finds mliguh, contradicting the
                # assigned EPG identity for channel #1.
                name, tvg_id = "M+ LaLigaTV 4K", "ext"
            else:
                name, tvg_id = f"Provider A LaLiga feed {index}", f"provider.a.{index}"
            stream = Stream.objects.create(
                name=name, tvg_id=tvg_id, m3u_account=account,
                channel_group=group,
                url=f"http://example.invalid/laliga-a/{index}",
            )
            created_streams.append(stream)
            ChannelStream.objects.create(channel=survivor, stream=stream, order=index)
        for index in range(7):
            name, tvg_id = (
                ("M+ LaLigaTV", "mlaliga.es") if index == 0
                else (f"Provider B LaLiga feed {index}", f"provider.b.{index}")
            )
            stream = Stream.objects.create(
                name=name, tvg_id=tvg_id, m3u_account=account,
                channel_group=group,
                url=f"http://example.invalid/laliga-b/{index}",
            )
            created_streams.append(stream)
            ChannelStream.objects.create(channel=redundant, stream=stream, order=index)

        settings = {
            "rules": f"{group.name} = 1",
            "grouping_mode": "epg_identity_name",
        }
        config, errors, _warnings = load_config(settings, {account.name})
        self.assertFalse(errors)
        snapshot = _read_snapshot(config)
        expected_identity = ("schedule_equivalent", ("mlaliga.es", "mliga"))
        self.assertEqual(snapshot.channels[survivor.pk].epg_identity, expected_identity)
        self.assertEqual(snapshot.channels[redundant.pk].epg_identity, expected_identity)
        resolved_streams = {
            stream.id: stream.epg_identity
            for pool_streams in snapshot.streams.values()
            for stream in pool_streams
        }
        self.assertEqual(resolved_streams[created_streams[0].pk], expected_identity)
        self.assertEqual(resolved_streams[created_streams[1].pk], expected_identity)
        preview_streams = {
            stream.id: stream
            for pool_streams in snapshot.streams.values()
            for stream in pool_streams
        }
        self.assertEqual(preview_streams[created_streams[1].pk].epg_identity, expected_identity)

        config_pool = config.rules[0].pool_id
        state = (
            MappingState()
            .remember(config_pool, "old-laliga", str(survivor.uuid))
            .remember(config_pool, "old-laliga-hd", str(redundant.uuid))
        )
        with tempfile.TemporaryDirectory(prefix="automap-laliga-authority-") as data_dir:
            state_path = Path(data_dir) / "state.json"
            save_state(str(state_path), state)
            state_before = state_path.read_bytes()
            before = self._fusion_database_state()
            logger = logging.getLogger("automap-laliga-authority")
            with self.assertLogs(logger, level="INFO") as captured:
                dry = Plugin().run("dry_run", {}, {
                    "logger": logger, "settings": settings, "data_dir": data_dir,
                })
            output = "\n".join(captured.output)
            self.assertEqual(dry["status"], "success", dry)
            self.assertIn("would merge channel #2", output)
            self.assertNotIn("fusion BLOCKED", output)
            self.assertIn("49 stream(s)", output)
            self.assertEqual(self._fusion_database_state(), before)
            self.assertEqual(state_path.read_bytes(), state_before)

            applied = Plugin().run("run_now", {}, {
                "logger": logger, "settings": settings, "data_dir": data_dir,
            })
            self.assertEqual(applied["status"], "success", applied)
            survivor.refresh_from_db()
            self.assertEqual(
                (survivor.pk, str(survivor.uuid), survivor.channel_number),
                survivor_identity,
            )
            self.assertFalse(Channel.objects.filter(pk=redundant.pk).exists())
            linked_ids = list(ChannelStream.objects.filter(
                channel=survivor,
            ).values_list("stream_id", flat=True))
            self.assertEqual(set(linked_ids), {stream.pk for stream in created_streams})
            self.assertEqual(len(linked_ids), 49)
            self.assertEqual(ProgramData.objects.count(), 28)

            after_first = self._fusion_database_state()
            state_after_first = state_path.read_bytes()
            second = Plugin().run("run_now", {}, {
                "logger": logger, "settings": settings, "data_dir": data_dir,
            })
            self.assertEqual(second["status"], "success", second)
            self.assertEqual(self._fusion_database_state(), after_first)
            self.assertEqual(state_path.read_bytes(), state_after_first)

    def test_schedule_equivalent_identity_overrides_linked_channel_tvg_identity_for_fusion(self):
        account = M3UAccount.objects.create(name="Schedule identity precedence account")
        group = ChannelGroup.objects.create(name="Schedule identity precedence source")
        ChannelGroupM3UAccount.objects.create(
            channel_group=group, m3u_account=account, enabled=True,
            auto_channel_sync=False,
        )
        self.source.status = EPGSource.STATUS_SUCCESS
        self.source.updated_at = django_timezone.now()
        self.source.save(update_fields=("status", "updated_at"))
        primary = EPGData.objects.create(
            epg_source=self.source, tvg_id="chapio", name="Liga Champions",
        )
        equivalent = EPGData.objects.create(
            epg_source=self.source, tvg_id="mligadecampeones.es",
            name="M+ Liga de Campeones",
        )
        start = django_timezone.now() - timedelta(hours=12)
        ProgramData.objects.bulk_create([
            ProgramData(
                epg=epg,
                start_time=start + timedelta(hours=2 * index),
                end_time=start + timedelta(hours=2 * (index + 1)),
                title=f"Champions fixture programme {index}",
            )
            for epg in (primary, equivalent)
            for index in range(14)
        ])

        survivor = Channel.objects.create(
            channel_number=15, name="Champions HD", tvg_id="chapio",
            epg_data=primary, channel_group=group, user_level=0,
        )
        redundant = Channel.objects.create(
            channel_number=16, name="Liga Campeones 4K", tvg_id="mellav",
            epg_data=equivalent, channel_group=group, user_level=0,
        )
        unresolved = Channel.objects.create(
            channel_number=10015, name="Champions Max UHD", tvg_id="legacy-mellav",
            epg_data=None, channel_group=group, user_level=0,
        )
        streams = [
            Stream.objects.create(
                name="Champions principal", tvg_id="chapio",
                m3u_account=account, channel_group=group,
                url="http://example.invalid/champions/main",
            ),
            Stream.objects.create(
                name="Liga Campeones UHD", tvg_id="mligadecampeones.es",
                m3u_account=account, channel_group=group,
                url="http://example.invalid/champions/uhd",
            ),
            Stream.objects.create(
                name="Champions Max 4K", tvg_id="chapio",
                m3u_account=account, channel_group=group,
                url="http://example.invalid/champions/max",
            ),
        ]
        ChannelStream.objects.create(channel=survivor, stream=streams[0], order=0)
        ChannelStream.objects.create(channel=redundant, stream=streams[1], order=0)
        ChannelStream.objects.create(channel=unresolved, stream=streams[2], order=0)

        settings = {
            "rules": f"{group.name} = 15",
            "grouping_mode": "epg_identity_name",
        }
        config, errors, _warnings = load_config(settings, {account.name})
        self.assertFalse(errors)
        snapshot = _read_snapshot(config)
        expected_identity = (
            "schedule_equivalent", ("chapio", "mligadecampeones.es"),
        )
        self.assertEqual(snapshot.channels[survivor.pk].epg_identity, expected_identity)
        self.assertEqual(snapshot.channels[redundant.pk].epg_identity, expected_identity)
        self.assertIsNone(snapshot.channels[unresolved.pk].epg_identity)
        self.assertEqual(
            {
                stream.id: stream.epg_identity
                for pool_streams in snapshot.streams.values()
                for stream in pool_streams
            },
            {stream.pk: expected_identity for stream in streams},
        )

        state = (
            MappingState()
            .remember(config.rules[0].pool_id, "primary", str(survivor.uuid))
            .remember(config.rules[0].pool_id, "redundant", str(redundant.uuid))
            .remember(config.rules[0].pool_id, "unresolved", str(unresolved.uuid))
        )
        with tempfile.TemporaryDirectory(prefix="automap-schedule-identity-") as data_dir:
            state_path = Path(data_dir) / "state.json"
            save_state(str(state_path), state)
            state_before = state_path.read_bytes()
            logger = logging.getLogger("automap-schedule-identity")
            before = self._fusion_database_state()
            with self.assertLogs(logger, level="INFO") as captured:
                dry = Plugin().run("dry_run", {}, {
                    "logger": logger, "settings": settings, "data_dir": data_dir,
                })
            output = "\n".join(captured.output)
            self.assertEqual(dry["status"], "success", dry)
            self.assertIn("would merge channel #16", output)
            self.assertIn("would merge channel #10015", output)
            self.assertNotIn("fusion BLOCKED", output)
            self.assertEqual(self._fusion_database_state(), before)
            self.assertEqual(state_path.read_bytes(), state_before)

            applied = Plugin().run("run_now", {}, {
                "logger": logger, "settings": settings, "data_dir": data_dir,
            })
            self.assertEqual(applied["status"], "success", applied)
            self.assertEqual(set(Channel.objects.filter(
                channel_group=group,
            ).values_list("pk", flat=True)), {survivor.pk})
            self.assertEqual(set(ChannelStream.objects.filter(
                channel=survivor,
            ).values_list("stream_id", flat=True)), {stream.pk for stream in streams})

    def test_epg_mode_change_keeps_ownership_when_fusion_is_blocked_then_transfers_it(self):
        account = M3UAccount.objects.create(name="Ownership transition account")
        group = ChannelGroup.objects.create(name="Ownership transition source")
        ChannelGroupM3UAccount.objects.create(
            channel_group=group, m3u_account=account, enabled=True,
            auto_channel_sync=False,
        )
        self.source.status = EPGSource.STATUS_SUCCESS
        self.source.updated_at = django_timezone.now()
        self.source.save(update_fields=("status", "updated_at"))
        streams = [
            Stream.objects.create(
                name="Champions HD", tvg_id="chapio", m3u_account=account,
                channel_group=group, url="http://example.invalid/ownership/champions",
            ),
            Stream.objects.create(
                name="Liga Campeones HD", tvg_id="mligadecampeones.es",
                m3u_account=account, channel_group=group,
                url="http://example.invalid/ownership/liga",
            ),
        ]
        initial_settings = {
            "rules": f"{group.name} = 15", "group_by_normalized_name": True,
        }
        with tempfile.TemporaryDirectory(prefix="automap-ownership-transition-") as data_dir:
            state_path = Path(data_dir) / "state.json"
            logger = logging.getLogger("automap-ownership-transition")
            context = {"logger": logger, "settings": initial_settings, "data_dir": data_dir}
            first = Plugin().run("run_now", {}, context)
            self.assertEqual(first["status"], "success", first)
            channels = list(Channel.objects.filter(channel_group=group).order_by("channel_number"))
            self.assertEqual(len(channels), 2)
            first_state = load_state(str(state_path))
            pool_id = "/" + group.name
            old_uuids = {
                key: first_state.uuid_for(pool_id, key)
                for key in first_state.remembered_keys(pool_id)
            }
            self.assertEqual(set(old_uuids.values()), {str(channel.uuid) for channel in channels})

            epgs = [
                EPGData.objects.create(
                    epg_source=self.source, tvg_id=tvg_id, name=name,
                )
                for tvg_id, name in (
                    ("chapio", "Liga de Campeones"),
                    ("mligadecampeones.es", "M+ Liga de Campeones"),
                )
            ]
            start = django_timezone.now() - timedelta(hours=12)
            ProgramData.objects.bulk_create([
                ProgramData(
                    epg=epg, start_time=start + timedelta(hours=2 * index),
                    end_time=start + timedelta(hours=2 * (index + 1)),
                    title=f"Ownership transition programme {index}",
                )
                for epg in epgs for index in range(14)
            ])
            redundant = next(channel for channel in channels if channel.name == "Liga Campeones")
            recording = Recording.objects.create(
                channel=redundant, start_time=django_timezone.now(),
                end_time=django_timezone.now() + timedelta(hours=1),
            )
            equivalent_settings = {
                "rules": f"{group.name} = 15", "grouping_mode": "epg_identity_name",
            }
            context["settings"] = equivalent_settings
            before_channels = self._fusion_database_state()
            with self.assertLogs(logger, level="INFO") as captured:
                blocked = Plugin().run("run_now", {}, context)
            self.assertEqual(blocked["status"], "success", blocked)
            self.assertIn("fusion BLOCKED", "\n".join(captured.output))
            self.assertEqual(self._fusion_database_state(), before_channels)
            blocked_state = load_state(str(state_path))
            self.assertEqual({
                key: blocked_state.uuid_for(pool_id, key) for key in old_uuids
            }, old_uuids)

            with self.assertLogs(logger, level="INFO"):
                repeated = Plugin().run("run_now", {}, context)
            self.assertEqual(repeated["status"], "success", repeated)
            self.assertEqual({
                key: load_state(str(state_path)).uuid_for(pool_id, key) for key in old_uuids
            }, old_uuids)
            self.assertEqual(self._fusion_database_state(), before_channels)

            recording.delete()
            merged = Plugin().run("run_now", {}, context)
            self.assertEqual(merged["status"], "success", merged)
            survivor = next(channel for channel in channels if channel.name == "Champions")
            survivor = Channel.objects.get(pk=survivor.pk)
            final_state = load_state(str(state_path))
            self.assertEqual({
                key: final_state.uuid_for(pool_id, key) for key in old_uuids
            }, {key: str(survivor.uuid) for key in old_uuids})
            self.assertFalse(Channel.objects.filter(pk=redundant.pk).exists())
            self.assertEqual(
                set(ChannelStream.objects.filter(channel=survivor).values_list("stream_id", flat=True)),
                {stream.pk for stream in streams},
            )

    def test_production_dazn_laliga_5_and_6_merge_despite_names_ids_and_history(self):
        account = M3UAccount.objects.create(name="DAZN LALIGA production account")
        group = ChannelGroup.objects.create(name="DAZN LALIGA production source")
        ChannelGroupM3UAccount.objects.create(
            channel_group=group, m3u_account=account, enabled=True,
            auto_channel_sync=False,
        )
        self.source.status = EPGSource.STATUS_SUCCESS
        self.source.updated_at = django_timezone.now()
        self.source.save(update_fields=("status", "updated_at"))
        first_epg = EPGData.objects.create(
            epg_source=self.source, tvg_id="daznlaliga.es", name="DAZN LALIGA",
        )
        second_epg = EPGData.objects.create(
            epg_source=self.source, tvg_id="daznli", name="DAZN LALIGA 235",
        )
        now = django_timezone.now().replace(microsecond=0)
        shared_start = now - timedelta(hours=2)
        programs = []
        for index in range(36):
            start = shared_start + timedelta(hours=index)
            for epg in (first_epg, second_epg):
                programs.append(ProgramData(
                    epg=epg, start_time=start, end_time=start + timedelta(hours=1),
                    title=f"LALIGA programme {index:02d}",
                ))
        for index in range(8):
            start = shared_start - timedelta(hours=8 - index)
            programs.append(ProgramData(
                epg=first_epg, start_time=start, end_time=start + timedelta(hours=1),
                title=f"Historical programme {index:02d}",
            ))
        ProgramData.objects.bulk_create(programs)

        first_channel = Channel.objects.create(
            channel_number=5, name="DAZN LALIGA", tvg_id="provider.laliga.main",
            epg_data=first_epg, channel_group=group, user_level=0,
        )
        second_channel = Channel.objects.create(
            channel_number=6, name="DAZN LALIGA 235", tvg_id="provider.laliga.235",
            epg_data=second_epg, channel_group=group, user_level=0,
        )
        streams = []
        stream_specs = (
            (first_channel, "DAZN LALIGA FHD", "provider.a.laliga"),
            (first_channel, "Mirror Liga UHD", "provider.b.laliga"),
            (second_channel, "DAZN LALIGA 235 HD", "provider.a.laliga235"),
            (second_channel, "Mirror Liga 235 4K", "provider.b.laliga235"),
        )
        for index, (channel, name, tvg_id) in enumerate(stream_specs):
            stream = Stream.objects.create(
                name=name, tvg_id=tvg_id, m3u_account=account,
                channel_group=group,
                url=f"http://example.invalid/dazn-laliga/{index}",
            )
            streams.append(stream)
            ChannelStream.objects.create(channel=channel, stream=stream, order=index)

        profile = ChannelProfile.objects.create(name="DAZN LALIGA shared profile")
        for channel in (first_channel, second_channel):
            membership, _created = ChannelProfileMembership.objects.get_or_create(
                channel=channel, channel_profile=profile,
                defaults={"enabled": True},
            )
            membership.enabled = True
            membership.save(update_fields=("enabled",))
        settings = {
            "rules": f"{group.name} = 5",
            "grouping_mode": "epg_identity_name",
            "orphan_grace_days": 0,
        }
        config, errors, _warnings = load_config(settings, {account.name})
        self.assertFalse(errors)
        state = (
            MappingState()
            .remember(config.rules[0].pool_id, "legacy-laliga", str(first_channel.uuid))
            .remember(config.rules[0].pool_id, "legacy-laliga-235", str(second_channel.uuid))
        )

        with tempfile.TemporaryDirectory(prefix="automap-dazn-laliga-production-") as data_dir:
            state_path = Path(data_dir) / "state.json"
            save_state(str(state_path), state)
            state_before_dry = state_path.read_bytes()
            logger = logging.getLogger("automap-dazn-laliga-production")
            before_dry = self._fusion_database_state()
            with self.assertLogs(logger, level="INFO") as captured:
                dry = Plugin().run("dry_run", {}, {
                    "logger": logger, "settings": settings, "data_dir": data_dir,
                })
            self.assertEqual(dry["status"], "success", dry)
            self.assertIn("would merge channel #6", "\n".join(captured.output))
            self.assertEqual(self._fusion_database_state(), before_dry)
            self.assertEqual(state_path.read_bytes(), state_before_dry)

            applied = Plugin().run("run_now", {}, {
                "logger": logger, "settings": settings, "data_dir": data_dir,
            })
            self.assertEqual(applied["status"], "success", applied)
            first_channel.refresh_from_db()
            self.assertEqual(first_channel.channel_number, 5)
            self.assertFalse(Channel.objects.filter(pk=second_channel.pk).exists())
            linked = list(ChannelStream.objects.filter(
                channel=first_channel,
            ).order_by("order").values_list("stream_id", flat=True))
            self.assertEqual(set(linked), {stream.pk for stream in streams})
            self.assertEqual(len(linked), 4)
            self.assertEqual(
                ChannelProfileMembership.objects.filter(
                    channel=first_channel, channel_profile=profile, enabled=True,
                ).count(),
                1,
            )
            after_first = self._fusion_database_state()
            second_run = Plugin().run("run_now", {}, {
                "logger": logger, "settings": settings, "data_dir": data_dir,
            })
            self.assertEqual(second_run["status"], "success", second_run)
            self.assertEqual(self._fusion_database_state(), after_first)

    def test_production_dazn_basketball_2_and_3_with_different_games_stay_separate(self):
        account = M3UAccount.objects.create(name="DAZN basketball account")
        group = ChannelGroup.objects.create(name="DAZN basketball source")
        ChannelGroupM3UAccount.objects.create(
            channel_group=group, m3u_account=account, enabled=True,
            auto_channel_sync=False,
        )
        self.source.status = EPGSource.STATUS_SUCCESS
        self.source.updated_at = django_timezone.now()
        self.source.save(update_fields=("status", "updated_at"))
        first_epg = EPGData.objects.create(
            epg_source=self.source, tvg_id="dazn-basketball-2",
            name="DAZN Baloncesto 2",
        )
        second_epg = EPGData.objects.create(
            epg_source=self.source, tvg_id="dazn-basketball-3",
            name="DAZN Baloncesto 3",
        )
        start = django_timezone.now() - timedelta(hours=12)
        rows = []
        for index in range(14):
            at = start + timedelta(hours=2 * index)
            first_title = "Bilbao Basket - UCAM Murcia" if index == 6 else f"Shared studio {index}"
            second_title = (
                "Fundación CB Canarias - Casademont Zaragoza"
                if index == 6 else f"Shared studio {index}"
            )
            for epg, title in ((first_epg, first_title), (second_epg, second_title)):
                rows.append(ProgramData(
                    epg=epg, start_time=at, end_time=at + timedelta(hours=2),
                    title=title,
                ))
        ProgramData.objects.bulk_create(rows)

        channels = []
        streams = []
        for index, (name, epg) in enumerate((
            ("DAZN Baloncesto 2", first_epg),
            ("DAZN Baloncesto 3", second_epg),
        )):
            stream = Stream.objects.create(
                name=name, tvg_id=epg.tvg_id, m3u_account=account,
                channel_group=group,
                url=f"http://example.invalid/dazn-basketball/{index}",
            )
            channel = Channel.objects.create(
                channel_number=index + 2, name=name, tvg_id=epg.tvg_id,
                epg_data=epg, channel_group=group, user_level=0,
            )
            ChannelStream.objects.create(channel=channel, stream=stream, order=0)
            channels.append(channel)
            streams.append(stream)
        settings = {
            "rules": f"{group.name} = 2",
            "grouping_mode": "epg_identity_name",
            "orphan_grace_days": 0,
        }
        config, errors, _warnings = load_config(settings, {account.name})
        self.assertFalse(errors)
        state = MappingState()
        for key, channel in zip(("basketball-2", "basketball-3"), channels):
            state = state.remember(config.rules[0].pool_id, key, str(channel.uuid))

        with tempfile.TemporaryDirectory(prefix="automap-dazn-basketball-") as data_dir:
            save_state(str(Path(data_dir) / "state.json"), state)
            result = Plugin().run("run_now", {}, {
                "logger": logging.getLogger("automap-dazn-basketball"),
                "settings": settings, "data_dir": data_dir,
            })

        self.assertEqual(result["status"], "success", result)
        self.assertEqual(
            set(Channel.objects.filter(channel_group=group).values_list("pk", flat=True)),
            {channel.pk for channel in channels},
        )
        self.assertEqual(
            set(ChannelStream.objects.filter(channel__in=channels).values_list("stream_id", flat=True)),
            {stream.pk for stream in streams},
        )
        from automap_channelarr.epg_equivalence import compare_schedules
        first_rows = list(ProgramData.objects.filter(epg=first_epg).order_by("start_time").values(
            "start_time", "end_time", "title",
        ))
        second_rows = list(ProgramData.objects.filter(epg=second_epg).order_by("start_time").values(
            "start_time", "end_time", "title",
        ))
        self.assertEqual(compare_schedules(first_rows, second_rows, django_timezone.now()).result, "different")

    def test_same_assigned_epg_overrides_conflicting_42_stream_identities(self):
        account = M3UAccount.objects.create(name="Conflicting 42 stream account")
        group = ChannelGroup.objects.create(name="Conflicting 42 stream source")
        ChannelGroupM3UAccount.objects.create(
            channel_group=group, m3u_account=account, enabled=True,
            auto_channel_sync=False,
        )
        epg_primary = EPGData.objects.create(
            epg_source=self.source, tvg_id="mlaliga.es", name="M+ LaLigaTV",
        )
        EPGData.objects.create(
            epg_source=self.source, tvg_id="other.laliga", name="M+ LaLigaTV",
        )
        conflicting_streams = []
        for index in range(42):
            if index < 6:
                tvg_id = "mlaliga.es"
            elif index < 12:
                tvg_id = "other.laliga"
            else:
                tvg_id = f"unknown.laliga.{index}"
            conflicting_streams.append(Stream.objects.create(
                name="M+ LaLigaTV", tvg_id=tvg_id, m3u_account=account,
                channel_group=group,
                url=f"http://example.invalid/laliga-conflict/{index}",
            ))
        identity_streams = [Stream.objects.create(
            name="M+ LaLigaTV Extra", tvg_id="mlaliga.es", m3u_account=account,
            channel_group=group,
            url=f"http://example.invalid/laliga-extra/{index}",
        ) for index in range(7)]
        conflict_channel = Channel.objects.create(
            channel_number=1, name="M+ LaLigaTV", tvg_id="mlaliga.es",
            epg_data=epg_primary, channel_group=group, user_level=0,
        )
        identity_channel = Channel.objects.create(
            channel_number=2, name="M+ LaLigaTV Extra", tvg_id="mlaliga.es",
            epg_data=epg_primary, channel_group=group, user_level=0,
        )
        ChannelStream.objects.bulk_create([
            ChannelStream(channel=conflict_channel, stream=stream, order=index)
            for index, stream in enumerate(conflicting_streams)
        ] + [
            ChannelStream(channel=identity_channel, stream=stream, order=index)
            for index, stream in enumerate(identity_streams)
        ])
        config, errors, _warnings = load_config(
            {"rules": f"{group.name} = 1", "grouping_mode": "epg_identity_name"}, set(),
        )
        self.assertFalse(errors)
        state = (
            MappingState()
            .remember(config.rules[0].pool_id, "legacy-conflict", str(conflict_channel.uuid))
            .remember(config.rules[0].pool_id, "legacy-extra", str(identity_channel.uuid))
        )
        with tempfile.TemporaryDirectory(prefix="automap-conflict-42-") as data_dir:
            state_path = Path(data_dir) / "state.json"
            save_state(str(state_path), state)
            before = self._fusion_database_state()
            state_before = state_path.read_bytes()
            with self.assertLogs("automap-conflict-42-test", level="INFO") as captured:
                result = Plugin().run("dry_run", {}, {
                    "logger": logging.getLogger("automap-conflict-42-test"),
                    "settings": {
                        "rules": f"{group.name} = 1",
                        "grouping_mode": "epg_identity_name",
                    },
                    "data_dir": data_dir,
                })
            state_after = state_path.read_bytes()
        output = "\n".join(captured.output)
        self.assertEqual(result["status"], "success", result)
        self.assertIn("would update 'M+ LaLigaTV' (#1): streams (49 stream(s))", output)
        self.assertIn("would merge channel #2", output)
        self.assertNotIn("fusion BLOCKED", output)
        self.assertEqual(self._fusion_database_state(), before)
        self.assertEqual(state_after, state_before)
        self.assertEqual(ChannelStream.objects.filter(channel=conflict_channel).count(), 42)
        self.assertEqual(ChannelStream.objects.filter(channel=identity_channel).count(), 7)

    def test_wrong_single_stream_tvg_id_cannot_mix_dark_and_terror_in_any_mode(self):
        """A single stale provider TVG-ID must not move another channel's
        failover stream into Dark, under either legacy grouping or EPG mode."""
        dark_epg = EPGData.objects.create(
            epg_source=self.source, tvg_id="dark.es", name="Dark",
        )
        for mode in ("original", "name", "epg_identity_name"):
            with self.subTest(mode=mode):
                account = M3UAccount.objects.create(name=f"Dark Terror {mode}")
                group = ChannelGroup.objects.create(name=f"Dark Terror source {mode}")
                ChannelGroupM3UAccount.objects.create(
                    channel_group=group, m3u_account=account, enabled=True,
                    auto_channel_sync=False,
                )
                dark_streams = [Stream.objects.create(
                    name="Dark HD" if index % 2 else "Dark",
                    tvg_id="dark.es", m3u_account=account, channel_group=group,
                    url=f"http://example.invalid/dark/{mode}/{index}",
                ) for index in range(5)]
                dark_generic = Stream.objects.create(
                    name="Dark SD", tvg_id="ext", m3u_account=account,
                    channel_group=group, url=f"http://example.invalid/dark/{mode}/ext",
                )
                terror_streams = [Stream.objects.create(
                    name="M+ Terror HD" if index % 2 else "M+ Terror",
                    tvg_id="cima.es.cine.terror", m3u_account=account,
                    channel_group=group,
                    url=f"http://example.invalid/terror/{mode}/{index}",
                ) for index in range(5)]
                terror_generic = Stream.objects.create(
                    name="M+ Terror SD", tvg_id="ext", m3u_account=account,
                    channel_group=group,
                    url=f"http://example.invalid/terror/{mode}/ext",
                )
                incorrect = Stream.objects.create(
                    name="M+ Terror HD", tvg_id="dark.es", m3u_account=account,
                    channel_group=group,
                    url=f"http://example.invalid/terror/{mode}/stale-id",
                )
                dark = Channel.objects.create(
                    channel_number=2024, name="Dark", tvg_id="dark.es",
                    epg_data=dark_epg, channel_group=group, user_level=0,
                )
                terror = Channel.objects.create(
                    channel_number=2030, name="M+ Terror",
                    tvg_id="cima.es.cine.terror", channel_group=group, user_level=0,
                )
                dark_ids = {stream.pk for stream in (*dark_streams, dark_generic)}
                terror_ids = {stream.pk for stream in (*terror_streams, terror_generic, incorrect)}
                ChannelStream.objects.bulk_create([
                    ChannelStream(channel=dark, stream=stream, order=index)
                    for index, stream in enumerate((*dark_streams, dark_generic))
                ] + [
                    ChannelStream(channel=terror, stream=stream, order=index)
                    for index, stream in enumerate((*terror_streams, terror_generic, incorrect))
                ])
                settings = {
                    "rules": f"{group.name} = 1000",
                    "grouping_mode": mode,
                    "orphan_grace_days": 0,
                }
                pool_id = f"/{group.name}"
                owned_state = (
                    MappingState()
                    .remember(pool_id, "dark-previous", str(dark.uuid))
                    .remember(pool_id, "terror-previous", str(terror.uuid))
                )
                with tempfile.TemporaryDirectory(prefix=f"automap-dark-terror-{mode}-") as data_dir:
                    save_state(str(Path(data_dir) / "state.json"), owned_state)
                    context = {
                        "logger": logging.getLogger(f"automap-dark-terror-{mode}"),
                        "settings": settings, "data_dir": data_dir,
                    }
                    before = self._fusion_database_state()
                    state_before = (Path(data_dir) / "state.json").read_bytes()
                    with self.assertLogs(context["logger"], level="WARNING") as captured:
                        dry = Plugin().run("dry_run", {}, context)
                    dry_output = "\n".join(captured.output)
                    self.assertEqual(dry["status"], "success", dry)
                    self.assertIn("not proven equivalent", dry_output.casefold())
                    self.assertEqual(self._fusion_database_state(), before)
                    self.assertEqual((Path(data_dir) / "state.json").read_bytes(), state_before)

                    with self.assertLogs(context["logger"], level="WARNING"):
                        applied = Plugin().run("run_now", {}, context)
                    self.assertEqual(applied["status"], "success", applied)
                    self.assertEqual(set(Channel.objects.filter(
                        channel_group=group
                    ).values_list("pk", flat=True)), {dark.pk, terror.pk})
                    self.assertEqual(set(ChannelStream.objects.filter(
                        channel=dark
                    ).values_list("stream_id", flat=True)), dark_ids)
                    self.assertEqual(set(ChannelStream.objects.filter(
                        channel=terror
                    ).values_list("stream_id", flat=True)), terror_ids)
                    self.assertEqual(ChannelStream.objects.filter(
                        stream_id=incorrect.pk
                    ).count(), 1)

    def test_resolved_epg_identity_accepts_unindexed_channel_tvg_aliases(self):
        cases = (
            ("Estrenos", "movistarestrenos.es", "mv1"),
            ("Cine Español", "movistardcine.es", "dcesp"),
            ("Acción", "movistaraccion.es", "cpacci"),
            ("Comedia", "movistarcomedia.es", "cpcome"),
            ("Drama", "moviestardrama.es", "cpcole"),
            ("Clásicos", "movistarclasicos.es", "mclas"),
        )
        for index, (name, channel_tvg_id, epg_tvg_id) in enumerate(cases):
            with self.subTest(name=name):
                account = M3UAccount.objects.create(name=f"Alias account {index}")
                group = ChannelGroup.objects.create(name=f"Alias source {index}")
                ChannelGroupM3UAccount.objects.create(
                    channel_group=group, m3u_account=account, enabled=True,
                    auto_channel_sync=False,
                )
                epg = EPGData.objects.create(
                    epg_source=self.source, tvg_id=epg_tvg_id, name=name,
                )
                streams = [Stream.objects.create(
                    name=f"{name} {quality}", tvg_id=epg_tvg_id,
                    m3u_account=account, channel_group=group,
                    url=f"http://example.invalid/epg-alias/{index}/{quality}",
                ) for quality in ("HD", "UHD")]
                survivor = Channel.objects.create(
                    channel_number=100 + index * 10, name=f"{name} keeper",
                    tvg_id=channel_tvg_id, epg_data=epg,
                    channel_group=group, user_level=0,
                )
                redundant = Channel.objects.create(
                    channel_number=101 + index * 10, name=name,
                    tvg_id=channel_tvg_id, epg_data=epg,
                    channel_group=group, user_level=0,
                )
                ChannelStream.objects.create(channel=survivor, stream=streams[0], order=0)
                ChannelStream.objects.create(channel=redundant, stream=streams[1], order=0)
                settings = {
                    "rules": f"{group.name} = {survivor.channel_number}",
                    "grouping_mode": "epg_identity_name",
                }
                pool_id = f"/{group.name}"
                state = (
                    MappingState()
                    .remember(pool_id, "old-primary", str(survivor.uuid))
                    .remember(pool_id, "old-secondary", str(redundant.uuid))
                )
                with tempfile.TemporaryDirectory(prefix="automap-resolved-alias-") as data_dir:
                    state_path = Path(data_dir) / "state.json"
                    save_state(str(state_path), state)
                    context = {
                        "logger": logging.getLogger(f"automap-resolved-alias-{index}"),
                        "settings": settings, "data_dir": data_dir,
                    }
                    before = self._fusion_database_state()
                    state_before = state_path.read_bytes()
                    with self.assertLogs(context["logger"], level="INFO") as captured:
                        dry = Plugin().run("dry_run", {}, context)
                    self.assertEqual(dry["status"], "success", dry)
                    self.assertIn(
                        f"would merge channel #{redundant.channel_number:g}",
                        "\n".join(captured.output),
                    )
                    self.assertNotIn("fusion BLOCKED", "\n".join(captured.output))
                    self.assertEqual(self._fusion_database_state(), before)
                    self.assertEqual(state_path.read_bytes(), state_before)

                    applied = Plugin().run("run_now", {}, context)
                    self.assertEqual(applied["status"], "success", applied)
                    self.assertTrue(Channel.objects.filter(
                        pk=survivor.pk, uuid=survivor.uuid,
                        channel_number=survivor.channel_number,
                    ).exists())
                    self.assertFalse(Channel.objects.filter(pk=redundant.pk).exists())
                    self.assertEqual(set(ChannelStream.objects.filter(
                        channel=survivor
                    ).values_list("stream_id", flat=True)), {stream.pk for stream in streams})

    def test_production_aliases_unindexed_stream_ids_recover_ten_identity_fusions(self):
        """Reproduce and protect the reported production catalog/stream shape.

        Existing channels have canonical EPG associations, but their six linked
        streams use five TVG IDs absent from XMLTV plus the generic `ext` ID.
        This differs from the older alias regression, where stream TVG IDs were
        the canonical XMLTV IDs and therefore resolved directly.
        """
        cases = (
            ("M+ Estrenos", "movistarestrenos.es", "mv1", 1147),
            ("M+ Estrenos 2", "movistarestrenos.es", "mv1", 1147),
            ("M+ Cine", "movistarestrenos.es", "mv1", 1147),
            ("M+ Cine Selección", "movistarestrenos.es", "mv1", 1147),
            ("M+ Cine Español", "movistardcine.es", "dcesp", 1086),
            ("M+ Cine Español 2", "movistardcine.es", "dcesp", 1086),
            ("M+ Cine Español 3", "movistardcine.es", "dcesp", 1086),
            ("M+ Acción", "movistaraccion.es", "cpacci", 1074),
            ("M+ Acción 3", "movistaraccion.es", "cpacci", 1074),
            ("M+ Comedia", "movistarcomedia.es", "cpcome", 1076),
            ("M+ Comedia 2", "movistarcomedia.es", "cpcome", 1076),
            ("M+ Drama 3", "moviestardrama.es", "cpcole", 1075),
            ("M+ Drama 2", "moviestardrama.es", None, None),
            ("M+ Drama", "moviestardrama.es", "cpcole", 1075),
            ("M+ Clásicos 3", "movistarclasicos.es", "mclas", 1123),
            ("M+ Clásicos 2", "movistarclasicos.es", "mclas", 1123),
            ("M+ Clásicos", "movistarclasicos.es", "mclas", 1123),
        )
        account = M3UAccount.objects.create(name="Production alias fixture account")
        group = ChannelGroup.objects.create(name="Production alias fixture source")
        ChannelGroupM3UAccount.objects.create(
            channel_group=group, m3u_account=account, enabled=True,
            auto_channel_sync=False,
        )
        catalog = {
            "mv1": (1147, "M+ Estrenos"),
            "dcesp": (1086, "M+ Cine Español"),
            "cpacci": (1074, "M+ Acción"),
            "cpcome": (1076, "M+ Comedia"),
            "cpcole": (1075, "M+ Drama"),
            "mclas": (1123, "M+ Clásicos"),
        }
        epgs = {}
        for tvg_id, (epg_pk, epg_name) in catalog.items():
            epgs[tvg_id] = EPGData.objects.create(
                pk=epg_pk, epg_source=self.source, tvg_id=tvg_id,
                name=epg_name,
                alternative_names=[f"{epg_name} FULL HD", f"{epg_name} 4K"],
            )

        production_numbers = (
            2000, 2002, 2007, 2008, 2004, 2005, 2009, 2011, 2012,
            2013, 2014, 2015, 2016, 2017, 2018, 2019, 2020,
        )
        created = []
        channel_streams = {}
        for index, (name, raw_tvg_id, canonical_id, _production_pk) in enumerate(cases):
            channel = Channel.objects.create(
                channel_number=production_numbers[index], name=name, tvg_id=raw_tvg_id,
                epg_data=epgs.get(canonical_id), channel_group=group, user_level=0,
            )
            linked = []
            for stream_index in range(6):
                stream = Stream.objects.create(
                    # This deliberately does not match an EPG primary or alias
                    # exactly; identity comes from the existing channel link
                    # and matching non-generic provider TVG-ID.
                    name=f"{name} provider feed",
                    tvg_id=raw_tvg_id if stream_index < 5 else "ext",
                    m3u_account=account, channel_group=group,
                    url=f"http://example.invalid/prod-alias/{index}/{stream_index}",
                )
                linked.append(stream)
                ChannelStream.objects.create(
                    channel=channel, stream=stream, order=stream_index,
                )
            created.append(channel)
            channel_streams[channel.pk] = linked

        settings = {
            "rules": f"{group.name} = 2000",
            "grouping_mode": "epg_identity_name",
        }
        config, errors, _warnings = load_config(settings, {account.name})
        self.assertFalse(errors)
        snapshot = _read_snapshot(config)

        # All raw feed IDs are absent from the XMLTV index. The five meaningful
        # IDs resolve through their exact linked channel; generic ext stays unknown.
        for channel, (name, raw_tvg_id, canonical_id, _production_pk) in zip(created, cases):
            with self.subTest(channel=name):
                actual_channel = snapshot.channels[channel.pk]
                expected = ("tvg_id", canonical_id) if canonical_id else None
                self.assertEqual(actual_channel.epg_identity, expected)
                resolved = [
                    stream.epg_identity
                    for pool_streams in snapshot.streams.values()
                    for stream in pool_streams
                    if stream.id in {item.pk for item in channel_streams[channel.pk]}
                ]
                self.assertEqual(
                    resolved,
                    ([("tvg_id", canonical_id)] * 6
                     if canonical_id else [None] * 6),
                )
                self.assertNotIn(raw_tvg_id, snapshot.epg_ids)

        # Run the real plugin Dry Run with all existing channels tracked as
        # owned. It must report exactly ten merges; Drama 2 stays independent.
        state = MappingState()
        for index, channel in enumerate(created):
            state = state.remember(
                config.rules[0].pool_id, f"existing:{index}", str(channel.uuid),
            )
        expected_survivors = {
            number: (channel.pk, channel.uuid)
            for number, channel in zip(
                (2000, 2004, 2011, 2013, 2015, 2016, 2018),
                (created[0], created[4], created[7], created[9], created[11], created[12], created[14]),
            )
        }
        with tempfile.TemporaryDirectory(prefix="automap-prod-alias-repro-") as data_dir:
            state_path = Path(data_dir) / "state.json"
            save_state(str(state_path), state)
            state_before = state_path.read_bytes()
            logger = logging.getLogger("automap-prod-alias-repro")
            before = self._fusion_database_state()
            with self.assertLogs(logger, level="INFO") as captured:
                result = Plugin().run("dry_run", {}, {
                    "logger": logger, "settings": settings, "data_dir": data_dir,
                })
            output = "\n".join(captured.output)
            self.assertEqual(self._fusion_database_state(), before)
            self.assertEqual(state_path.read_bytes(), state_before)
            self.assertEqual(output.count("would merge channel"), 10, output)
            self.assertNotIn("fusion BLOCKED", output)

            applied = Plugin().run("run_now", {}, {
                "logger": logger, "settings": settings, "data_dir": data_dir,
            })
        self.assertEqual(result["status"], "success", result)
        self.assertEqual(applied["status"], "success", applied)
        self.assertEqual(
            set(Channel.objects.filter(channel_group=group).values_list("channel_number", flat=True)),
            {2000, 2004, 2011, 2013, 2015, 2016, 2018},
        )
        for number, (channel_id, channel_uuid) in expected_survivors.items():
            self.assertTrue(Channel.objects.filter(
                pk=channel_id, uuid=channel_uuid, channel_number=number,
            ).exists())
        expected_stream_ids = {
            stream.pk for channel_stream_set in channel_streams.values()
            for stream in channel_stream_set
        }
        actual_stream_ids = list(ChannelStream.objects.filter(
            channel__channel_group=group,
        ).values_list("stream_id", flat=True))
        self.assertEqual(set(actual_stream_ids), expected_stream_ids)
        self.assertEqual(len(actual_stream_ids), len(expected_stream_ids))

    def test_real_plugin_dry_run_preserves_database_and_existing_channel_links(self):
        account = M3UAccount.objects.create(name="Automap Dry Run Account")
        group = ChannelGroup.objects.create(name="Automap Dry Run Source")
        ChannelGroupM3UAccount.objects.create(
            channel_group=group, m3u_account=account, enabled=True,
            auto_channel_sync=False,
        )
        moto = EPGData.objects.get(tvg_id="movistarplus.dazmot")
        first = Stream.objects.create(
            name="DAZN MOTO", tvg_id="movistarplus.dazmot", m3u_account=account,
            channel_group=group, url="http://example.invalid/moto-1",
        )
        second = Stream.objects.create(
            name="DAZN MOTO GP FULL", tvg_id="dazn.motogp.full", m3u_account=account,
            channel_group=group, url="http://example.invalid/moto-2",
        )
        pending = Stream.objects.create(
            name="Preview Only News HD", tvg_id="news.preview", m3u_account=account,
            channel_group=group, url="http://example.invalid/news",
        )
        existing = Channel.objects.create(
            channel_number=100, name="DAZN MOTO", tvg_id="movistarplus.dazmot",
            epg_data=moto, channel_group=group, user_level=0,
        )
        ChannelStream.objects.create(channel=existing, stream=first, order=0)

        tracked_models = (
            M3UAccount, ChannelGroup, ChannelGroupM3UAccount, Stream, Channel,
            ChannelStream, ChannelProfile, ChannelProfileMembership, Logo,
            EPGSource, EPGData,
        )

        def database_state():
            return {
                model._meta.label: tuple(
                    tuple(row)
                    for row in model.objects.order_by("pk").values_list(
                        *(field.attname for field in model._meta.concrete_fields)
                    )
                )
                for model in tracked_models
            }

        before = database_state()
        with tempfile.TemporaryDirectory(prefix="automap-dry-run-") as data_dir:
            result = Plugin().run(
                "dry_run",
                {},
                {
                    "logger": logging.getLogger("automap-dry-run-test"),
                    "settings": {
                        "rules": "Automap Dry Run Source = 100",
                        "grouping_mode": "epg_identity_name",
                    },
                    "data_dir": data_dir,
                },
            )
            self.assertFalse((Path(data_dir) / "state.json").exists())

        self.assertEqual(result["status"], "success", result)
        self.assertIn("DRY RUN", result["message"])
        self.assertEqual(database_state(), before)
        existing.refresh_from_db()
        self.assertEqual(existing.name, "DAZN MOTO")
        self.assertEqual(existing.channel_number, 100)
        self.assertEqual(existing.epg_data_id, moto.id)
        self.assertEqual(
            tuple(ChannelStream.objects.filter(channel=existing).order_by("order").values_list("stream_id", flat=True)),
            (first.id,),
        )
        self.assertFalse(Channel.objects.filter(name="Preview Only News").exists())

    def _managed_moto_pair(self, *, manual_redundant=False, contradictory_epg=False):
        account = M3UAccount.objects.create(name=f"Fusion account {Channel.objects.count()}")
        group = ChannelGroup.objects.create(name=f"Fusion group {Channel.objects.count()}")
        ChannelGroupM3UAccount.objects.create(
            channel_group=group, m3u_account=account, enabled=True,
            auto_channel_sync=False,
        )
        epg_by_id = {
            row.tvg_id: row
            for row in EPGData.objects.filter(epg_source=self.source)
        }
        first = Stream.objects.create(
            name="DAZN MOTO", tvg_id="movistarplus.dazmot", m3u_account=account,
            channel_group=group, url=f"http://example.invalid/{group.id}/moto",
        )
        second = Stream.objects.create(
            name="DAZN MOTO UHD", tvg_id="movistarplus.dazmot", m3u_account=account,
            channel_group=group, url=f"http://example.invalid/{group.id}/moto-uhd",
        )
        survivor = Channel.objects.create(
            channel_number=101, name="Keeper Label", tvg_id="movistarplus.dazmot",
            epg_data=epg_by_id["movistarplus.dazmot"], channel_group=group,
            user_level=0,
        )
        redundant_epg = epg_by_id["movistarplus.dazmot"]
        if contradictory_epg:
            redundant_epg = EPGData.objects.create(
                epg_source=self.source, tvg_id="unrelated.epg", name="Unrelated Guide",
            )
        redundant = Channel.objects.create(
            channel_number=102, name="DAZN MOTO GP FULL",
            tvg_id="movistarplus.dazmot", epg_data=redundant_epg,
            channel_group=group, user_level=0,
        )
        ChannelStream.objects.create(channel=survivor, stream=second, order=0)
        ChannelStream.objects.create(channel=redundant, stream=first, order=0)

        config, errors, _warnings = load_config(
            {
                "rules": f"{group.name} = 101",
                "grouping_mode": "epg_identity_name",
                "orphan_grace_days": 0,
            }, set(),
        )
        self.assertFalse(errors)
        data_dir_obj = tempfile.TemporaryDirectory(prefix="automap-fusion-")
        self.addCleanup(data_dir_obj.cleanup)
        data_dir = Path(data_dir_obj.name)
        if manual_redundant:
            state = MappingState().remember(config.rules[0].pool_id, "legacy-moto", str(survivor.uuid))
        else:
            state = (
                MappingState()
                .remember(config.rules[0].pool_id, "legacy-moto", str(survivor.uuid))
                .remember(config.rules[0].pool_id, "legacy-full", str(redundant.uuid))
            )
        state_path = data_dir / "state.json"
        save_state(str(state_path), state)
        settings = {
            "rules": f"{group.name} = 101",
            "grouping_mode": "epg_identity_name",
            "orphan_grace_days": 0,
        }
        context = {"logger": logging.getLogger("automap-fusion-test"),
                   "settings": settings, "data_dir": str(data_dir)}
        return {
            "account": account, "group": group, "first": first, "second": second,
            "survivor": survivor, "redundant": redundant, "context": context,
            "state_path": state_path, "config": config,
        }

    @staticmethod
    def _fusion_database_state():
        models = (
            M3UAccount, ChannelGroup, ChannelGroupM3UAccount, Stream, Channel,
            ChannelStream, ChannelProfile, ChannelProfileMembership, Logo,
            Recording, RecurringRecordingRule, EPGSource, EPGData, ProgramData,
        )
        return {
            model._meta.label: tuple(
                tuple(row)
                for row in model.objects.order_by("pk").values_list(
                    *(field.attname for field in model._meta.concrete_fields)
                )
            )
            for model in models
        }

    def _run_plugin(self, fixture, action="run_now"):
        return Plugin().run(action, {}, fixture["context"])

    def test_fusion_removes_only_the_redundant_dazn_channel(self):
        fixture = self._managed_moto_pair()
        result = self._run_plugin(fixture)
        self.assertEqual(result["status"], "success", result)
        self.assertEqual(Channel.objects.filter(pk=fixture["survivor"].pk).count(), 1)
        self.assertFalse(Channel.objects.filter(pk=fixture["redundant"].pk).exists())

    def test_fusion_preserves_survivor_id_uuid_number_epg_and_configuration(self):
        fixture = self._managed_moto_pair()
        survivor = fixture["survivor"]
        preserved = (survivor.pk, survivor.uuid, survivor.channel_number,
                     survivor.name, survivor.tvg_id, survivor.epg_data_id)
        self.assertEqual(self._run_plugin(fixture)["status"], "success")
        survivor.refresh_from_db()
        self.assertEqual(
            (survivor.pk, survivor.uuid, survivor.channel_number, survivor.name,
             survivor.tvg_id, survivor.epg_data_id), preserved,
        )

    def test_fusion_keeps_every_stream_once_in_quality_priority_order(self):
        fixture = self._managed_moto_pair()
        self.assertEqual(self._run_plugin(fixture)["status"], "success")
        links = list(ChannelStream.objects.filter(
            channel_id=fixture["survivor"].pk
        ).order_by("order").values_list("stream_id", "order"))
        self.assertEqual(links, [(fixture["second"].id, 0), (fixture["first"].id, 1)])
        self.assertEqual(len({stream_id for stream_id, _order in links}), 2)

    def test_multiple_redundant_channels_merge_into_one_survivor_without_losing_streams(self):
        fixture = self._managed_moto_pair()
        third_stream = Stream.objects.create(
            name="DAZN MOTO 4K", tvg_id="movistarplus.dazmot",
            m3u_account=fixture["account"], channel_group=fixture["group"],
            url=f"http://example.invalid/{fixture['group'].id}/moto-4k",
        )
        third_channel = Channel.objects.create(
            channel_number=103, name="DAZN MOTO 4K", tvg_id="movistarplus.dazmot",
            epg_data=EPGData.objects.get(tvg_id="movistarplus.dazmot"),
            channel_group=fixture["group"], user_level=0,
        )
        ChannelStream.objects.create(channel=third_channel, stream=third_stream, order=0)
        state = load_state(str(fixture["state_path"])).remember(
            fixture["config"].rules[0].pool_id, "legacy-four-k", str(third_channel.uuid)
        )
        save_state(str(fixture["state_path"]), state)

        result = self._run_plugin(fixture)

        self.assertEqual(result["status"], "success", result)
        self.assertEqual(Channel.objects.filter(channel_group=fixture["group"]).count(), 1)
        survivor = Channel.objects.get(pk=fixture["survivor"].pk)
        stream_ids = list(ChannelStream.objects.filter(channel=survivor).order_by("order").values_list(
            "stream_id", flat=True
        ))
        self.assertEqual(set(stream_ids), {fixture["first"].pk, fixture["second"].pk, third_stream.pk})
        self.assertEqual(len(stream_ids), len(set(stream_ids)))

    def test_fusion_is_blocked_by_recordings_and_recurring_rules(self):
        for dependency in ("recording", "recurring"):
            with self.subTest(dependency=dependency):
                fixture = self._managed_moto_pair()
                redundant = fixture["redundant"]
                now = datetime.now(timezone.utc)
                if dependency == "recording":
                    Recording.objects.create(
                        channel=redundant, start_time=now,
                        end_time=now + timedelta(hours=1),
                    )
                else:
                    RecurringRecordingRule.objects.create(
                        channel=redundant, days_of_week=[0],
                        start_time=time(20), end_time=time(21),
                    )
                result = self._run_plugin(fixture)
                self.assertEqual(result["status"], "success", result)
                self.assertTrue(Channel.objects.filter(pk=redundant.pk).exists())

    def test_fusion_is_blocked_by_conflicting_profile_memberships(self):
        fixture = self._managed_moto_pair()
        profile = ChannelProfile.objects.create(name="Conflict profile")
        survivor_membership, _created = ChannelProfileMembership.objects.get_or_create(
            channel_profile=profile, channel=fixture["survivor"], defaults={"enabled": True},
        )
        survivor_membership.enabled = True
        survivor_membership.save(update_fields=["enabled"])
        redundant_membership, _created = ChannelProfileMembership.objects.get_or_create(
            channel_profile=profile, channel=fixture["redundant"], defaults={"enabled": False},
        )
        redundant_membership.enabled = False
        redundant_membership.save(update_fields=["enabled"])
        self.assertEqual(self._run_plugin(fixture)["status"], "success")
        self.assertTrue(Channel.objects.filter(pk=fixture["redundant"].pk).exists())
        self.assertFalse(ChannelProfileMembership.objects.filter(
            channel=fixture["survivor"], channel_profile=profile, enabled=False
        ).exists())

    def test_shared_assigned_epg_is_authoritative_even_without_stream_identity_evidence(self):
        account = M3UAccount.objects.create(name="Assignment only account")
        group = ChannelGroup.objects.create(name="Assignment only group")
        ChannelGroupM3UAccount.objects.create(
            channel_group=group, m3u_account=account, enabled=True,
            auto_channel_sync=False,
        )
        epg = EPGData.objects.get(tvg_id="movistarplus.dazmot")
        first = Stream.objects.create(
            name="Sports One", tvg_id="movistarplus.dazmot", m3u_account=account,
            channel_group=group, url="http://example.invalid/assignment-one",
        )
        second = Stream.objects.create(
            name="Sports Extra", tvg_id="movistarplus.dazmot", m3u_account=account,
            channel_group=group, url="http://example.invalid/assignment-two",
        )
        first_channel = Channel.objects.create(
            channel_number=91, name="Sports One", tvg_id="", epg_data=epg,
            channel_group=group, user_level=0,
        )
        second_channel = Channel.objects.create(
            channel_number=92, name="Another Label", tvg_id="", epg_data=epg,
            channel_group=group, user_level=0,
        )
        config, errors, _warnings = load_config(
            {"rules": f"{group.name} = 90", "grouping_mode": "epg_identity_name"}, set(),
        )
        self.assertFalse(errors)
        state = (
            MappingState()
            .remember(config.rules[0].pool_id, "old-one", str(first_channel.uuid))
            .remember(config.rules[0].pool_id, "old-two", str(second_channel.uuid))
        )
        with tempfile.TemporaryDirectory(prefix="automap-assignment-only-") as data_dir:
            state_path = Path(data_dir) / "state.json"
            save_state(str(state_path), state)
            with self.assertLogs("automap-assignment-only-test", level="INFO") as captured:
                result = Plugin().run("run_now", {}, {
                    "logger": logging.getLogger("automap-assignment-only-test"),
                    "settings": {
                        "rules": f"{group.name} = 90",
                        "grouping_mode": "epg_identity_name",
                    },
                    "data_dir": data_dir,
                })
        self.assertEqual(result["status"], "success", result)
        self.assertNotIn("fusion BLOCKED", "\n".join(captured.output))
        self.assertIn("merge channel #92", "\n".join(captured.output))
        self.assertEqual(set(Channel.objects.filter(channel_group=group).values_list("pk", flat=True)),
                         {first_channel.pk})
        self.assertEqual(
            set(ChannelStream.objects.filter(channel=first_channel).values_list("stream_id", flat=True)),
            {first.pk, second.pk},
        )

    def test_manually_owned_channel_is_never_fused_or_deleted(self):
        fixture = self._managed_moto_pair(manual_redundant=True)
        manual = fixture["redundant"]
        self.assertEqual(self._run_plugin(fixture)["status"], "success")
        self.assertTrue(Channel.objects.filter(pk=manual.pk, uuid=manual.uuid).exists())

    def test_contradictory_epg_association_blocks_fusion_and_is_preserved(self):
        fixture = self._managed_moto_pair(contradictory_epg=True)
        redundant_epg_id = fixture["redundant"].epg_data_id
        self.assertEqual(self._run_plugin(fixture)["status"], "success")
        fixture["redundant"].refresh_from_db()
        self.assertEqual(fixture["redundant"].epg_data_id, redundant_epg_id)
        self.assertTrue(Channel.objects.filter(pk=fixture["redundant"].pk).exists())

    def test_assigned_epgs_with_contradictory_schedules_do_not_fuse_by_name(self):
        fixture = self._managed_moto_pair(contradictory_epg=True)
        self.source.status = EPGSource.STATUS_SUCCESS
        self.source.updated_at = django_timezone.now()
        self.source.save(update_fields=("status", "updated_at"))
        start = django_timezone.now() - timedelta(hours=12)
        primary = EPGData.objects.get(tvg_id="movistarplus.dazmot")
        secondary = EPGData.objects.get(tvg_id="unrelated.epg")
        ProgramData.objects.bulk_create([
            ProgramData(
                epg=epg,
                start_time=start + timedelta(hours=2 * index),
                end_time=start + timedelta(hours=2 * (index + 1)),
                title=f"{'Primary' if epg == primary else 'Unrelated'} programme {index}",
            )
            for epg in (primary, secondary)
            for index in range(14)
        ])

        before = self._fusion_database_state()
        result = self._run_plugin(fixture)

        self.assertEqual(result["status"], "success", result)
        self.assertEqual(
            set(Channel.objects.filter(channel_group=fixture["group"]).values_list("pk", flat=True)),
            {fixture["survivor"].pk, fixture["redundant"].pk},
        )
        self.assertEqual(
            self._fusion_database_state(), before,
            "contradictory assigned schedules must block all channel writes",
        )

    def test_exception_during_fusion_rolls_back_database_and_mapping_state(self):
        fixture = self._managed_moto_pair()
        before = self._fusion_database_state()
        state_before = fixture["state_path"].read_bytes()
        from automap_channelarr import plugin as plugin_module
        original_merge = plugin_module._merge_channel

        def merge_then_fail(action, ownership_state):
            original_merge(action, ownership_state)
            raise RuntimeError("injected fusion failure")

        with patch.object(plugin_module, "_merge_channel", side_effect=merge_then_fail):
            result = self._run_plugin(fixture)
        self.assertEqual(result["status"], "error")
        self.assertEqual(self._fusion_database_state(), before)
        self.assertEqual(fixture["state_path"].read_bytes(), state_before)

    def test_fusion_revalidates_dependencies_after_planning(self):
        fixture = self._managed_moto_pair()
        from automap_channelarr import plugin as plugin_module
        original_apply = plugin_module._apply

        def add_recording_then_apply(run, ownership_state=None, config=None):
            now = datetime.now(timezone.utc)
            Recording.objects.create(
                channel=fixture["redundant"], start_time=now,
                end_time=now + timedelta(hours=1),
            )
            return original_apply(run, ownership_state=ownership_state, config=config)

        with patch.object(plugin_module, "_apply", side_effect=add_recording_then_apply):
            result = self._run_plugin(fixture)
        self.assertEqual(result["status"], "error")
        self.assertEqual(Channel.objects.filter(pk__in=(
            fixture["survivor"].pk, fixture["redundant"].pk
        )).count(), 2)
        self.assertFalse(Recording.objects.filter(channel=fixture["redundant"]).exists())

    def test_second_fusion_run_is_idempotent(self):
        fixture = self._managed_moto_pair()
        self.assertEqual(self._run_plugin(fixture)["status"], "success")
        after_first = self._fusion_database_state()
        self.assertEqual(self._run_plugin(fixture)["status"], "success")
        self.assertEqual(self._fusion_database_state(), after_first)

    def test_fusion_dry_run_does_not_partially_merge_when_a_duplicate_is_blocked(self):
        fixture = self._managed_moto_pair()
        third_stream = Stream.objects.create(
            name="DAZN MOTO FULL", tvg_id="movistarplus.dazmot",
            m3u_account=fixture["account"], channel_group=fixture["group"],
            url=f"http://example.invalid/{fixture['group'].id}/moto-full",
        )
        third_channel = Channel.objects.create(
            channel_number=103, name="DAZN MOTO FULL", tvg_id="movistarplus.dazmot",
            epg_data=EPGData.objects.get(tvg_id="movistarplus.dazmot"),
            channel_group=fixture["group"], user_level=0,
        )
        ChannelStream.objects.create(channel=third_channel, stream=third_stream, order=0)
        state = load_state(str(fixture["state_path"])).remember(
            fixture["config"].rules[0].pool_id, "legacy-third", str(third_channel.uuid)
        )
        save_state(str(fixture["state_path"]), state)
        now = datetime.now(timezone.utc)
        Recording.objects.create(
            channel=fixture["redundant"], start_time=now,
            end_time=now + timedelta(hours=1),
        )
        before = self._fusion_database_state()
        state_before = fixture["state_path"].read_bytes()
        with self.assertLogs("automap-fusion-test", level="INFO") as captured:
            result = self._run_plugin(fixture, action="dry_run")
        self.assertEqual(result["status"], "success")
        output = "\n".join(captured.output)
        self.assertIn("fusion BLOCKED", output)
        self.assertNotIn("would merge channel", output)
        self.assertIn("Recording dependency", output)
        self.assertIn(str(fixture["redundant"].id), output)
        self.assertEqual(self._fusion_database_state(), before)
        self.assertEqual(fixture["state_path"].read_bytes(), state_before)

    def test_blocked_fusion_channel_is_protected_from_orphan_cleanup(self):
        fixture = self._managed_moto_pair()
        redundant = fixture["redundant"]
        now = datetime.now(timezone.utc)
        Recording.objects.create(
            channel=redundant, start_time=now,
            end_time=now + timedelta(hours=1),
        )
        original_links = {}
        for channel_id, stream_id in ChannelStream.objects.filter(
            channel_id__in=(fixture["survivor"].pk, redundant.pk)
        ).values_list("channel_id", "stream_id"):
            original_links.setdefault(channel_id, set()).add(stream_id)
        channel_ids = {fixture["survivor"].pk, redundant.pk}
        self.assertEqual(self._run_plugin(fixture)["status"], "success")
        self.assertEqual(self._run_plugin(fixture)["status"], "success")
        self.assertTrue(Channel.objects.filter(pk=redundant.pk).exists())
        self.assertEqual(set(Channel.objects.filter(pk__in=channel_ids).values_list("pk", flat=True)), channel_ids)
        for channel_id, stream_ids in original_links.items():
            self.assertTrue(stream_ids.issubset(set(ChannelStream.objects.filter(
                channel_id=channel_id
            ).values_list("stream_id", flat=True))))


if __name__ == "__main__":
    unittest.main()
