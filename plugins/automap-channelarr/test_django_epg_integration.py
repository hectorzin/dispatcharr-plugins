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

from apps.channels import epg_matching  # noqa: E402
from apps.channels.models import (  # noqa: E402
    Channel, ChannelGroup, ChannelGroupM3UAccount, ChannelProfile,
    ChannelProfileMembership, ChannelStream, Logo, Recording,
    RecurringRecordingRule, Stream,
)
from apps.epg.models import EPGData, EPGSource  # noqa: E402
from apps.m3u.models import M3UAccount  # noqa: E402

_plugin_dir = Path(__file__).parent
_package = types.ModuleType("automap_channelarr")
_package.__path__ = [str(_plugin_dir)]
sys.modules.setdefault("automap_channelarr", _package)
from automap_channelarr.config import load_config  # noqa: E402
from automap_channelarr.names import StreamInfo, build_channel_entries  # noqa: E402
from automap_channelarr.plugin import Plugin  # noqa: E402
from automap_channelarr.state import MappingState, load_state, save_state  # noqa: E402


class DjangoEPGMatcherIntegrationTests(TestCase):
    def setUp(self):
        self.source = EPGSource.objects.create(
            name="Automap integration XMLTV", source_type="xmltv", priority=10,
        )
        EPGData.objects.create(
            epg_source=self.source, tvg_id="movistarplus.dazmot", name="DAZN MOTO",
            alternative_names=["DAZN MOTO GP FULL", "Moto GP Live"],
            equivalent_tvg_ids=["dazn.motogp.full"],
        )
        EPGData.objects.create(
            epg_source=self.source, tvg_id="dazn.motogp.full", name="DAZN MOTO GP FULL",
            alternative_names=["DAZN MOTO"],
            equivalent_tvg_ids=["movistarplus.dazmot"],
        )
        EPGData.objects.create(
            epg_source=self.source, tvg_id="news.one", name="Shared Name",
        )
        EPGData.objects.create(
            epg_source=self.source, tvg_id="news.two", name="Shared Name",
        )

    def test_real_xmltv_catalog_builds_equivalent_identity_and_alias_indexes(self):
        catalog, tvg_index = epg_matching.build_epg_matching_catalog()
        identities = epg_matching._epg_identity_map(catalog)
        moto_rows = [row for row in catalog if row.get("tvg_id", "").startswith(("movistar", "dazn.moto"))]
        self.assertEqual(len(moto_rows), 2)
        self.assertEqual(identities[id(moto_rows[0])], identities[id(moto_rows[1])])
        self.assertEqual(tvg_index["movistarplus.dazmot"]["id"], moto_rows[0]["id"])

        exact, ambiguous = epg_matching.build_epg_name_matching_indexes(catalog)
        self.assertEqual(exact["dazn moto"]["tvg_id"], "movistarplus.dazmot")
        self.assertEqual(exact["moto gp live"]["tvg_id"], "movistarplus.dazmot")
        self.assertIsNone(exact["shared name"])
        self.assertIn("shared name", ambiguous)

    def test_dazn_moto_and_full_names_group_by_native_xmltv_identity(self):
        catalog, _index = epg_matching.build_epg_matching_catalog()
        identities = epg_matching._epg_identity_map(catalog)
        by_tvg_id = {row["tvg_id"]: identities[id(row)] for row in catalog}
        streams = [
            StreamInfo(1, "DAZN MOTO", "movistarplus.dazmot",
                       epg_identity=by_tvg_id["movistarplus.dazmot"]),
            StreamInfo(2, "DAZN MOTO GP FULL", "dazn.motogp.full",
                       epg_identity=by_tvg_id["dazn.motogp.full"]),
        ]
        config, errors, _warnings = load_config(
            {"rules": "XMLTV = 100", "grouping_mode": "epg_identity_name"}, set(),
        )
        self.assertFalse(errors)
        entries = build_channel_entries(streams, config)
        self.assertEqual(len(entries), 1)
        self.assertEqual({item.id for item in entries[0].streams}, {1, 2})

    def test_conflicting_xmltv_equivalence_declarations_do_not_merge(self):
        catalog = [
            {"id": 101, "tvg_id": "a", "equivalent_tvg_ids": ["b"], "name": "A"},
            {"id": 102, "tvg_id": "b", "equivalent_tvg_ids": ["c"], "name": "B"},
            {"id": 103, "tvg_id": "c", "equivalent_tvg_ids": ["b"], "name": "C"},
        ]
        identities = epg_matching._epg_identity_map(catalog)
        self.assertNotEqual(identities[id(catalog[0])], identities[id(catalog[1])])
        self.assertEqual(identities[id(catalog[1])], identities[id(catalog[2])])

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
            name="DAZN MOTO UHD", tvg_id="dazn.motogp.full", m3u_account=account,
            channel_group=group, url=f"http://example.invalid/{group.id}/moto-uhd",
        )
        survivor = Channel.objects.create(
            channel_number=101, name="Keeper Label", tvg_id="movistarplus.dazmot",
            epg_data=epg_by_id["movistarplus.dazmot"], channel_group=group,
            user_level=0,
        )
        redundant_epg = epg_by_id["dazn.motogp.full"]
        if contradictory_epg:
            redundant_epg = EPGData.objects.create(
                epg_source=self.source, tvg_id="unrelated.epg", name="Unrelated Guide",
            )
        redundant = Channel.objects.create(
            channel_number=102, name="DAZN MOTO GP FULL",
            tvg_id="dazn.motogp.full", epg_data=redundant_epg,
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
            Recording, RecurringRecordingRule, EPGSource, EPGData,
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

        def add_recording_then_apply(run, ownership_state=None):
            now = datetime.now(timezone.utc)
            Recording.objects.create(
                channel=fixture["redundant"], start_time=now,
                end_time=now + timedelta(hours=1),
            )
            return original_apply(run, ownership_state=ownership_state)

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

    def test_fusion_dry_run_reports_allowed_and_blocked_without_writes(self):
        fixture = self._managed_moto_pair()
        third_stream = Stream.objects.create(
            name="DAZN MOTO FULL", tvg_id="dazn.motogp.full",
            m3u_account=fixture["account"], channel_group=fixture["group"],
            url=f"http://example.invalid/{fixture['group'].id}/moto-full",
        )
        third_channel = Channel.objects.create(
            channel_number=103, name="DAZN MOTO FULL", tvg_id="dazn.motogp.full",
            epg_data=EPGData.objects.get(tvg_id="dazn.motogp.full"),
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
        self.assertIn("would merge channel", output)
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
        self.assertEqual(self._run_plugin(fixture)["status"], "success")
        self.assertEqual(self._run_plugin(fixture)["status"], "success")
        self.assertTrue(Channel.objects.filter(pk=redundant.pk).exists())


if __name__ == "__main__":
    unittest.main()
