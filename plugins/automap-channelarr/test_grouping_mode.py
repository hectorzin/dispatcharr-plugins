"""Deterministic regression tests for regular-channel grouping modes."""

from __future__ import annotations

import ast
import sys
import types
import unittest
from dataclasses import fields
from datetime import datetime, timedelta, timezone
from pathlib import Path


# The plugin directory contains a hyphen, so expose it under a valid package
# name for tests without changing the plugin's import layout.
_PLUGIN_DIR = Path(__file__).parent
_package = types.ModuleType("automap_channelarr")
_package.__path__ = [str(_PLUGIN_DIR)]
sys.modules.setdefault("automap_channelarr", _package)

from automap_channelarr.config import load_config  # noqa: E402
from automap_channelarr.names import StreamInfo, build_channel_entries  # noqa: E402
from automap_channelarr.planner import (  # noqa: E402
    ChannelInfo,
    CreateChannel,
    DeleteChannel,
    MergeChannels,
    Snapshot,
    UpdateChannel,
    plan,
)
from automap_channelarr.state import MappingState  # noqa: E402


def make_config(name_only_marker=..., **overrides):
    settings = {"rules": "Source = 100", **overrides}
    if name_only_marker is not ...:
        settings["group_by_normalized_name"] = name_only_marker
    config, errors, _warnings = load_config(settings, set())
    if errors:
        raise AssertionError(errors)
    return config


def stream(identifier, name, tvg_id=None, account=1):
    return StreamInfo(identifier, name, tvg_id, account)


def literal_string(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return literal_string(node.left) + literal_string(node.right)
    raise AssertionError(f"Expected a literal string expression, got {ast.dump(node)}")


def grouped(streams, name_only_marker=...):
    return build_channel_entries(streams, make_config(name_only_marker))


class GroupingModeTests(unittest.TestCase):
    def test_epg_identity_removes_full_hd_as_one_terminal_resolution_suffix(self):
        names = (
            "AXN FULL HD", "M+ DEPORTES FULL HD", "EUROSPORT 2 FULL HD",
            "AMC BREAK FULL HD",
        )
        entries = build_channel_entries(tuple(
            StreamInfo(index, name, epg_identity=("epg", index))
            for index, name in enumerate(names, 1)
        ), make_config(grouping_mode="epg_identity_name"))
        self.assertEqual([entry.name for entry in entries], [
            "AXN", "M+ DEPORTES", "EUROSPORT 2", "AMC BREAK",
        ])

    def test_epg_identity_name_key_strips_terminal_full_and_full_hd(self):
        entries = build_channel_entries((
            StreamInfo(1, "M+ Acción 2"),
            StreamInfo(2, "M+ ACCION 2 FULL HD"),
            StreamInfo(3, "M+ Drama 2"),
            StreamInfo(4, "M+ DRAMA 2 FULL HD"),
        ), make_config(grouping_mode="epg_identity_name"))
        self.assertEqual(len(entries), 2)
        self.assertEqual([len(entry.streams) for entry in entries], [2, 2])

    def test_epg_identity_name_key_keeps_legitimate_full_suffix(self):
        entries = build_channel_entries((
            StreamInfo(1, "Channel Full"),
            StreamInfo(2, "Channel"),
        ), make_config(grouping_mode="epg_identity_name"))
        self.assertEqual(len(entries), 2)

    def test_epg_identity_preserves_legitimate_full_in_channel_name(self):
        entries = build_channel_entries((
            StreamInfo(1, "FULL Channel HD", epg_identity=("epg", "a")),
            StreamInfo(2, "AXN FULL", epg_identity=("epg", "b")),
        ), make_config(grouping_mode="epg_identity_name"))
        self.assertEqual([entry.name for entry in entries], ["FULL Channel", "AXN FULL"])

    def test_epg_identity_claims_legacy_full_channel_without_replacing_epg_or_streams(self):
        config = make_config(grouping_mode="epg_identity_name")
        identity = ("tvg_id", "axn")
        state = MappingState().remember(config.rules[0].pool_id, "old-key", "legacy-uuid")
        result = plan(config, Snapshot(
            streams={(None, "Source"): (
                StreamInfo(11, "AXN FULL HD", "axn", epg_identity=identity),
            )},
            group_ids={"Source": 10},
            channels={7: ChannelInfo(
                7, "legacy-uuid", "AXN FULL", 100, 10,
                tvg_id="assigned-axn", epg_data_id=91, epg_identity=identity,
            )},
            links={7: (11,)},
        ), state, datetime.now(timezone.utc))
        self.assertFalse([action for action in result.actions if isinstance(action, CreateChannel)])
        updates = [action for action in result.actions if isinstance(action, UpdateChannel)]
        self.assertEqual(len(updates), 1)
        self.assertNotIn("epg_data", updates[0].fields)
        self.assertEqual(updates[0].stream_ids, (11,))
        self.assertEqual(updates[0].stream_changes, 0)
        self.assertEqual(result.state.uuid_for(config.rules[0].pool_id, "old-key"), "legacy-uuid")

    def test_epg_identity_across_rules_uses_textual_priority_not_start_number(self):
        config, errors, _warnings = load_config({
            "rules": "SPORT = 5000\n4K = 3000",
            "grouping_mode": "epg_identity_name",
            "allow_cross_group_merging": True,
        }, set())
        self.assertFalse(errors)
        identity = ("schedule_equivalent", ("guide-a", "guide-b"))
        result = plan(config, Snapshot(
            streams={
                (None, "SPORT"): (StreamInfo(1, "DAZN F1", "guide-a", epg_identity=identity),),
                (None, "4K"): (StreamInfo(2, "Completely Different F1", "guide-b", epg_identity=identity),),
            },
            group_ids={"SPORT": 10, "4K": 20},
        ), MappingState(), datetime.now(timezone.utc))
        created = [action for action in result.actions if isinstance(action, CreateChannel)]
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0].group_name, "SPORT")
        self.assertEqual(set(created[0].stream_ids), {1, 2})

    def test_epg_identity_priority_changes_when_rule_order_is_reversed(self):
        identity = ("tvg_id", "same-guide")
        for rules, winner in (("TDT = 1000\n4K = 3000", "TDT"),
                              ("4K = 3000\nTDT = 1000", "4K")):
            config, errors, _warnings = load_config({
                "rules": rules, "grouping_mode": "epg_identity_name",
                "allow_cross_group_merging": True,
            }, set())
            self.assertFalse(errors)
            result = plan(config, Snapshot(
                streams={
                    (None, "TDT"): (StreamInfo(1, "Antena 3", "same-guide", epg_identity=identity),),
                    (None, "4K"): (StreamInfo(2, "A3 UHD", "same-guide", epg_identity=identity),),
                },
                group_ids={"TDT": 10, "4K": 20},
            ), MappingState(), datetime.now(timezone.utc))
            created = [action for action in result.actions if isinstance(action, CreateChannel)]
            self.assertEqual(len(created), 1)
            self.assertEqual(created[0].group_name, winner)

    def test_cross_rule_identity_fuses_owned_channels_into_first_rule_group(self):
        config, errors, _warnings = load_config({
            "rules": "SPORT = 100\n4K = 3000",
            "grouping_mode": "epg_identity_name",
            "allow_cross_group_merging": True,
        }, set())
        self.assertFalse(errors)
        identity = ("schedule_equivalent", ("guide-a", "guide-b"))
        channels = {
            1: ChannelInfo(1, "sport-uuid", "DAZN F1", 100, 10,
                           epg_data_id=51, epg_identity=identity),
            2: ChannelInfo(2, "4k-uuid", "F1 UHD", 3000, 20,
                           epg_data_id=52, epg_identity=identity),
        }
        state = MappingState().remember(config.rules[0].pool_id, "old-sport", "sport-uuid")
        state = state.remember(config.rules[1].pool_id, "old-4k", "4k-uuid")
        result = plan(config, Snapshot(
            streams={
                (None, "SPORT"): (StreamInfo(11, "DAZN F1", "guide-a", epg_identity=identity),),
                (None, "4K"): (StreamInfo(22, "F1 UHD", "guide-b", epg_identity=identity),),
            },
            group_ids={"SPORT": 10, "4K": 20},
            channels=channels,
            links={1: (11,), 2: (22,)},
        ), state, datetime.now(timezone.utc))
        merges = [action for action in result.actions if isinstance(action, MergeChannels)]
        self.assertEqual(len(merges), 1)
        self.assertEqual(merges[0].survivor_id, 1)
        self.assertEqual(merges[0].redundant_id, 2)
        self.assertEqual(merges[0].group_id, 10)
        self.assertEqual(set(merges[0].stream_ids), {11, 22})

    def test_assigned_epg_cross_group_fusion_is_controlled_by_option(self):
        for enabled, expected_merges in ((False, 0), (True, 1)):
            config, errors, _warnings = load_config({
                "rules": "FIRST = 100\nSECOND = 200",
                "grouping_mode": "epg_identity_name",
                "allow_cross_group_merging": enabled,
            }, set())
            self.assertFalse(errors)
            identity = ("id", 77)
            state = MappingState().remember(config.rules[0].pool_id, "first", "uuid-1")
            state = state.remember(config.rules[1].pool_id, "second", "uuid-2")
            result = plan(config, Snapshot(
                streams={
                    (None, "FIRST"): (StreamInfo(11, "Service One", epg_identity=identity),),
                    (None, "SECOND"): (StreamInfo(22, "Other Service", epg_identity=identity),),
                },
                group_ids={"FIRST": 10, "SECOND": 20},
                channels={
                    1: ChannelInfo(1, "uuid-1", "Service One", 100, 10, epg_data_id=77, epg_identity=identity),
                    2: ChannelInfo(2, "uuid-2", "Other Service", 200, 20, epg_data_id=77, epg_identity=identity),
                },
                links={1: (11,), 2: (22,)},
            ), state, datetime.now(timezone.utc))
            merges = [action for action in result.actions if isinstance(action, MergeChannels)]
            self.assertEqual(len(merges), expected_merges)

    def test_epg_equivalence_then_safe_name_merges_third_unidentified_entry(self):
        config, errors, _warnings = load_config({
            "rules": "FIRST = 100\nSECOND = 200\nTHIRD = 300",
            "grouping_mode": "epg_identity_name",
            "allow_cross_group_merging": True,
        }, set())
        self.assertFalse(errors)
        identity = ("schedule_equivalent", ("guide-a", "guide-b"))
        result = plan(config, Snapshot(
            streams={
                (None, "FIRST"): (StreamInfo(1, "Shared Service", "guide-a", epg_identity=identity),),
                (None, "SECOND"): (StreamInfo(2, "Shared Service FULL HD", "guide-b", epg_identity=identity),),
                (None, "THIRD"): (StreamInfo(3, "Shared Service FULL HD"),),
            },
            group_ids={"FIRST": 10, "SECOND": 20, "THIRD": 30},
        ), MappingState(), datetime.now(timezone.utc))
        created = [action for action in result.actions if isinstance(action, CreateChannel)]
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0].group_name, "FIRST")
        self.assertEqual(set(created[0].stream_ids), {1, 2, 3})

    def test_epg_merge_with_multiple_names_and_unidentified_matches_is_stable(self):
        config, errors, _warnings = load_config({
            "rules": "EPG_A = 100\nEPG_B = 200\nNAME_A = 300\nNAME_B = 400",
            "grouping_mode": "epg_identity_name",
            "allow_cross_group_merging": True,
        }, set())
        self.assertFalse(errors)
        identity = ("schedule_equivalent", ("guide-a", "guide-b"))
        snapshot = Snapshot(
            streams={
                (None, "EPG_A"): (StreamInfo(1, "Channel Alpha", "guide-a", epg_identity=identity),),
                (None, "EPG_B"): (StreamInfo(2, "Channel Beta", "guide-b", epg_identity=identity),),
                (None, "NAME_A"): (StreamInfo(3, "Channel Alpha"),),
                (None, "NAME_B"): (StreamInfo(4, "Channel Beta"),),
            },
            group_ids={"EPG_A": 10, "EPG_B": 20, "NAME_A": 30, "NAME_B": 40},
        )
        first = plan(config, snapshot, MappingState(), datetime.now(timezone.utc))
        created = [action for action in first.actions if isinstance(action, CreateChannel)]
        deleted = [action for action in first.actions if isinstance(action, DeleteChannel)]
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0].group_name, "EPG_A")
        self.assertEqual(set(created[0].stream_ids), {1, 2, 3, 4})
        self.assertEqual(deleted, [])

        survivor = ChannelInfo(1, "survivor", created[0].name, created[0].number,
                               10, epg_identity=identity)
        linked_snapshot = Snapshot(
            streams=snapshot.streams,
            group_ids=snapshot.group_ids,
            channels={1: survivor},
            links={1: (1, 2, 3, 4)},
        )
        state = MappingState().remember(config.rules[0].pool_id, created[0].key, "survivor")
        second = plan(config, linked_snapshot, state, datetime.now(timezone.utc))
        self.assertEqual(
            [action for action in second.actions if isinstance(action, CreateChannel)], [],
        )
        self.assertEqual(
            [action for action in second.actions if isinstance(action, DeleteChannel)], [],
        )
        updates = [action for action in second.actions if isinstance(action, UpdateChannel)]
        self.assertLessEqual(len(updates), 1)
        if updates:
            self.assertEqual(set(updates[0].stream_ids), {1, 2, 3, 4})

    def test_existing_owned_name_grouped_channels_plan_atomic_cross_group_fusions(self):
        config, errors, _warnings = load_config({
            "rules": "EPG_A = 100\nEPG_B = 200\nNAME_A = 300\nNAME_B = 400\nOTHER = 500",
            "grouping_mode": "epg_identity_name",
            "allow_cross_group_merging": True,
        }, set())
        self.assertFalse(errors)
        identity = ("schedule_equivalent", ("epg-a", "epg-b"))
        streams = {
            (None, "EPG_A"): (StreamInfo(1, "Channel Alpha", "epg-a", epg_identity=identity),),
            (None, "EPG_B"): (StreamInfo(2, "Channel Beta", "epg-b", epg_identity=identity),),
            (None, "NAME_A"): (StreamInfo(3, "Channel Alpha FULL HD"),),
            (None, "NAME_B"): (StreamInfo(4, "Channel Beta FULL HD"),),
            (None, "OTHER"): (StreamInfo(5, "Unrelated Channel"),),
        }
        channels = {
            1: ChannelInfo(1, "uuid-1", "Channel Alpha", 100, 10, epg_data_id=11, epg_identity=identity),
            2: ChannelInfo(2, "uuid-2", "Channel Beta", 200, 20, epg_data_id=12, epg_identity=identity),
            3: ChannelInfo(3, "uuid-3", "Channel Alpha", 300, 30),
            4: ChannelInfo(4, "uuid-4", "Channel Beta", 400, 40),
        }
        state = MappingState()
        for rule, channel_id in zip(config.rules[:4], range(1, 5)):
            state = state.remember(rule.pool_id, f"old-{channel_id}", f"uuid-{channel_id}")
        result = plan(config, Snapshot(
            streams=streams,
            group_ids={"EPG_A": 10, "EPG_B": 20, "NAME_A": 30, "NAME_B": 40, "OTHER": 50},
            channels=channels,
            links={1: (1,), 2: (2,), 3: (3,), 4: (4,)},
        ), state, datetime.now(timezone.utc))
        merges = [action for action in result.actions if isinstance(action, MergeChannels)]
        self.assertEqual({action.redundant_id for action in merges}, {2, 3, 4})
        self.assertEqual({action.survivor_id for action in merges}, {1})
        self.assertTrue(all(set(action.stream_ids) == {1, 2, 3, 4} for action in merges))
        self.assertTrue(all(action.group_id == 10 for action in merges))
        self.assertFalse(any(warning.startswith("fusion BLOCKED:") for warning in result.warnings))
        self.assertFalse(any(isinstance(action, DeleteChannel) for action in result.actions))

    def test_existing_owned_no_epg_name_matches_are_fused_not_marked_orphans(self):
        config, errors, _warnings = load_config({
            "rules": "BASE_A = 100\nBASE_B = 200\nHD_A = 300\nHD_B = 400",
            "grouping_mode": "epg_identity_name",
            "allow_cross_group_merging": True,
        }, set())
        self.assertFalse(errors)
        streams = {
            (None, "BASE_A"): (StreamInfo(11, "M+ Acción 2"),),
            (None, "BASE_B"): (StreamInfo(12, "M+ Drama 2"),),
            (None, "HD_A"): (StreamInfo(13, "M+ ACCION 2 FULL HD"),),
            (None, "HD_B"): (StreamInfo(14, "M+ DRAMA 2 FULL HD"),),
        }
        channels = {
            10: ChannelInfo(10, "uuid-a", "M+ Acción 2", 100, 10),
            20: ChannelInfo(20, "uuid-b", "M+ Drama 2", 200, 20),
            30: ChannelInfo(30, "uuid-c", "M+ ACCION 2 FULL", 300, 30),
            40: ChannelInfo(40, "uuid-d", "M+ DRAMA 2 FULL", 400, 40),
        }
        state = MappingState()
        for rule, channel, key in zip(config.rules, (10, 20, 30, 40), ("a", "b", "c", "d")):
            state = state.remember(rule.pool_id, f"old-{key}", f"uuid-{key}")
        result = plan(config, Snapshot(
            streams=streams,
            group_ids={"BASE_A": 10, "BASE_B": 20, "HD_A": 30, "HD_B": 40},
            channels=channels,
            links={10: (11,), 20: (12,), 30: (13,), 40: (14,)},
        ), state, datetime.now(timezone.utc))
        merges = [action for action in result.actions if isinstance(action, MergeChannels)]
        self.assertEqual({action.redundant_id for action in merges}, {30, 40})
        self.assertEqual({action.survivor_id for action in merges}, {10, 20})
        self.assertEqual(
            {action.redundant_id: set(action.stream_ids) for action in merges},
            {30: {11, 13}, 40: {12, 14}},
        )
        self.assertEqual(
            {action.redundant_id: action.group_id for action in merges},
            {30: 10, 40: 20},
        )
        self.assertFalse(any(isinstance(action, DeleteChannel) for action in result.actions))
        self.assertFalse(any("gone from provider" in warning for warning in result.warnings))
        second = plan(config, Snapshot(
            streams=streams,
            group_ids={"BASE_A": 10, "BASE_B": 20, "HD_A": 30, "HD_B": 40},
            channels={
                10: channels[10],
                20: channels[20],
            },
            links={10: (11, 13), 20: (12, 14)},
        ), result.state, datetime.now(timezone.utc))
        self.assertFalse(any(isinstance(action, MergeChannels) for action in second.actions))
        self.assertFalse(any(isinstance(action, DeleteChannel) for action in second.actions))
        self.assertFalse(any(isinstance(action, CreateChannel) for action in second.actions))

    def test_epg_merge_with_multiple_names_and_unidentified_matches_is_stable(self):
        config, errors, _warnings = load_config({
            "rules": "EPG_A = 100\nEPG_B = 200\nNAME_A = 300\nNAME_B = 400",
            "grouping_mode": "epg_identity_name",
            "allow_cross_group_merging": True,
        }, set())
        self.assertFalse(errors)
        identity = ("schedule_equivalent", ("guide-a", "guide-b"))
        snapshot = Snapshot(
            streams={
                (None, "EPG_A"): (StreamInfo(1, "Channel Alpha", "guide-a", epg_identity=identity),),
                (None, "EPG_B"): (StreamInfo(2, "Channel Beta", "guide-b", epg_identity=identity),),
                (None, "NAME_A"): (StreamInfo(3, "Channel Alpha"),),
                (None, "NAME_B"): (StreamInfo(4, "Channel Beta"),),
            },
            group_ids={"EPG_A": 10, "EPG_B": 20, "NAME_A": 30, "NAME_B": 40},
        )
        first = plan(config, snapshot, MappingState(), datetime.now(timezone.utc))
        created = [action for action in first.actions if isinstance(action, CreateChannel)]
        deleted = [action for action in first.actions if isinstance(action, DeleteChannel)]
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0].group_name, "EPG_A")
        self.assertEqual(set(created[0].stream_ids), {1, 2, 3, 4})
        self.assertEqual(deleted, [])

        survivor = ChannelInfo(1, "survivor", created[0].name, created[0].number,
                               10, epg_identity=identity)
        linked_snapshot = Snapshot(
            streams=snapshot.streams,
            group_ids=snapshot.group_ids,
            channels={1: survivor},
            links={1: (1, 2, 3, 4)},
        )
        state = MappingState().remember(config.rules[0].pool_id, created[0].key, "survivor")
        second = plan(config, linked_snapshot, state, datetime.now(timezone.utc))
        self.assertEqual(
            [action for action in second.actions if isinstance(action, CreateChannel)], [],
        )
        self.assertEqual(
            [action for action in second.actions if isinstance(action, DeleteChannel)], [],
        )
        updates = [action for action in second.actions if isinstance(action, UpdateChannel)]
        self.assertLessEqual(len(updates), 1)
        if updates:
            self.assertEqual(set(updates[0].stream_ids), {1, 2, 3, 4})

    def test_schedule_equivalence_cross_group_fusion_is_controlled_by_option(self):
        for enabled, expected_creates in ((False, 2), (True, 1)):
            config, errors, _warnings = load_config({
                "rules": "FIRST = 100\nSECOND = 200",
                "grouping_mode": "epg_identity_name",
                "allow_cross_group_merging": enabled,
            }, set())
            self.assertFalse(errors)
            identity = ("schedule_equivalent", ("guide-a", "guide-b"))
            result = plan(config, Snapshot(
                streams={
                    (None, "FIRST"): (StreamInfo(11, "Service One", "guide-a", epg_identity=identity),),
                    (None, "SECOND"): (StreamInfo(22, "Other Service", "guide-b", epg_identity=identity),),
                },
                group_ids={"FIRST": 10, "SECOND": 20},
            ), MappingState(), datetime.now(timezone.utc))
            creates = [action for action in result.actions if isinstance(action, CreateChannel)]
            self.assertEqual(len(creates), expected_creates)

    def test_normalized_name_cross_group_fusion_is_controlled_by_option(self):
        for enabled, expected_creates in ((False, 2), (True, 1)):
            config, errors, _warnings = load_config({
                "rules": "FIRST = 100\nSECOND = 200",
                "grouping_mode": "epg_identity_name",
                "allow_cross_group_merging": enabled,
            }, set())
            self.assertFalse(errors)
            result = plan(config, Snapshot(
                streams={
                    (None, "FIRST"): (StreamInfo(11, "M+ Acci\u00f3n 2"),),
                    (None, "SECOND"): (StreamInfo(22, "M+ ACCION 2 FULL HD"),),
                },
                group_ids={"FIRST": 10, "SECOND": 20},
            ), MappingState(), datetime.now(timezone.utc))
            creates = [action for action in result.actions if isinstance(action, CreateChannel)]
            self.assertEqual(len(creates), expected_creates)

    def test_cross_group_name_merge_handles_real_full_hd_variants(self):
        for base, full in (
            ("M+ Acción 2", "M+ ACCION 2 FULL HD"),
            ("M+ Drama 2", "M+ DRAMA 2 FULL HD"),
        ):
            config, errors, _warnings = load_config({
                "rules": "FIRST = 100\nSECOND = 200",
                "grouping_mode": "epg_identity_name",
                "allow_cross_group_merging": True,
            }, set())
            self.assertFalse(errors)
            result = plan(config, Snapshot(
                streams={
                    (None, "FIRST"): (StreamInfo(1, base),),
                    (None, "SECOND"): (StreamInfo(2, full),),
                },
                group_ids={"FIRST": 10, "SECOND": 20},
            ), MappingState(), datetime.now(timezone.utc))
            created = [action for action in result.actions if isinstance(action, CreateChannel)]
            self.assertEqual(len(created), 1)
            self.assertEqual(created[0].group_name, "FIRST")
            self.assertEqual(set(created[0].stream_ids), {1, 2})

    def test_cross_group_name_merge_allows_one_epg_and_preserves_owned_streams(self):
        config, errors, _warnings = load_config({
            "rules": "FIRST = 100\nSECOND = 200",
            "grouping_mode": "epg_identity_name",
            "allow_cross_group_merging": True,
        }, set())
        self.assertFalse(errors)
        identity = ("id", 7)
        state = MappingState().remember(config.rules[0].pool_id, "owned", "owned-uuid")
        result = plan(config, Snapshot(
            streams={
                (None, "FIRST"): (StreamInfo(11, "Realmadrid TV", epg_identity=identity),),
                (None, "SECOND"): (StreamInfo(22, "Realmadrid TV FULL HD"),),
            },
            group_ids={"FIRST": 10, "SECOND": 20},
            channels={1: ChannelInfo(1, "owned-uuid", "Realmadrid TV", 100, 10,
                                     epg_data_id=7, epg_identity=identity)},
            links={1: (11,)},
        ), state, datetime.now(timezone.utc))
        updates = [action for action in result.actions if isinstance(action, UpdateChannel)]
        self.assertEqual(len(updates), 1)
        self.assertEqual(updates[0].channel_id, 1)
        self.assertEqual(set(updates[0].stream_ids), {11, 22})
        self.assertEqual(updates[0].stream_changes, 2)
        self.assertNotIn("epg_data", updates[0].fields)

    def test_cross_group_merging_is_opt_in_for_epg_identity_mode(self):
        settings = {"rules": "FIRST = 100\nSECOND = 200", "grouping_mode": "epg_identity_name"}
        config, errors, _warnings = load_config(settings, set())
        self.assertFalse(errors)
        self.assertFalse(config.allow_cross_group_merging)
        legacy_config, errors, _warnings = load_config({
            key: value for key, value in settings.items()
            if key != "allow_cross_group_merging"
        }, set())
        self.assertFalse(errors)
        self.assertFalse(legacy_config.allow_cross_group_merging)
        for enabled in (False, True):
            enabled_config, errors, _warnings = load_config({
                **settings, "allow_cross_group_merging": enabled,
            }, set())
            self.assertFalse(errors)
            result = plan(enabled_config, Snapshot(
                streams={
                    (None, "FIRST"): (StreamInfo(1, "Same Name"),),
                    (None, "SECOND"): (StreamInfo(2, "Same Name FULL HD"),),
                },
                group_ids={"FIRST": 10, "SECOND": 20},
            ), MappingState(), datetime.now(timezone.utc))
            created = [action for action in result.actions if isinstance(action, CreateChannel)]
            self.assertEqual(len(created), 1 if enabled else 2)

    def test_cross_group_name_merge_rejects_conflicting_identities(self):
        config, errors, _warnings = load_config({
            "rules": "FIRST = 100\nSECOND = 200",
            "grouping_mode": "epg_identity_name",
            "allow_cross_group_merging": True,
        }, set())
        self.assertFalse(errors)
        result = plan(config, Snapshot(
            streams={
                (None, "FIRST"): (StreamInfo(1, "Same Name", epg_identity=("id", 1)),),
                (None, "SECOND"): (StreamInfo(2, "Same Name FULL HD", epg_identity=("id", 2)),),
            },
            group_ids={"FIRST": 10, "SECOND": 20},
        ), MappingState(), datetime.now(timezone.utc))
        self.assertEqual(sum(isinstance(action, CreateChannel) for action in result.actions), 2)

    def test_name_does_not_bridge_distinct_epg_identity_groups_transitively(self):
        config, errors, _warnings = load_config({
            "rules": "FIRST = 100\nSECOND = 200\nTHIRD = 300",
            "grouping_mode": "epg_identity_name",
            "allow_cross_group_merging": True,
        }, set())
        self.assertFalse(errors)
        result = plan(config, Snapshot(
            streams={
                (None, "FIRST"): (StreamInfo(1, "Shared", epg_identity=("id", 1)),),
                (None, "SECOND"): (StreamInfo(2, "Shared FULL HD", epg_identity=("id", 2)),),
                (None, "THIRD"): (StreamInfo(3, "Shared"),),
            },
            group_ids={"FIRST": 10, "SECOND": 20, "THIRD": 30},
        ), MappingState(), datetime.now(timezone.utc))
        self.assertEqual(sum(isinstance(action, CreateChannel) for action in result.actions), 3)

    def test_turning_cross_group_merging_off_does_not_split_existing_channel(self):
        settings = {"rules": "FIRST = 100\nSECOND = 200", "grouping_mode": "epg_identity_name"}
        config, errors, _warnings = load_config({**settings, "allow_cross_group_merging": True}, set())
        self.assertFalse(errors)
        identity = ("id", 1)
        state = MappingState().remember(config.rules[0].pool_id, "alias-one", "channel-uuid")
        state = state.remember(config.rules[1].pool_id, "alias-two", "channel-uuid")
        snapshot = Snapshot(
            streams={
                (None, "FIRST"): (StreamInfo(11, "Same Name", epg_identity=identity),),
                (None, "SECOND"): (StreamInfo(22, "Same Name FULL HD", epg_identity=identity),),
            },
            group_ids={"FIRST": 10, "SECOND": 20},
            channels={1: ChannelInfo(1, "channel-uuid", "Same Name", 100, 10, epg_identity=identity)},
            links={1: (11, 22)},
        )
        disabled, errors, _warnings = load_config(settings, set())
        self.assertFalse(errors)
        result = plan(disabled, snapshot, state, datetime.now(timezone.utc))
        self.assertFalse(any(isinstance(action, (CreateChannel, DeleteChannel, MergeChannels)) for action in result.actions))
        self.assertFalse(any(isinstance(action, UpdateChannel) for action in result.actions))
        self.assertEqual(result.state.uuid_for(config.rules[0].pool_id, "alias-one"), "channel-uuid")
        self.assertEqual(result.state.uuid_for(config.rules[1].pool_id, "alias-two"), "channel-uuid")

        # A second run against the same snapshot remains stable: both rules
        # must resolve to one existing survivor without competing updates.
        second = plan(disabled, snapshot, result.state, datetime.now(timezone.utc))
        channel_updates = [action for action in second.actions if isinstance(action, UpdateChannel)]
        self.assertEqual(channel_updates, [])
        self.assertFalse(any(isinstance(action, (CreateChannel, DeleteChannel, MergeChannels)) for action in second.actions))

    def test_existing_secondary_only_channel_moves_to_winning_group_and_number_block(self):
        config, errors, _warnings = load_config({
            "rules": "SPORT = 5000\n4K = 3000",
            "grouping_mode": "epg_identity_name",
            "allow_cross_group_merging": True,
        }, set())
        self.assertFalse(errors)
        identity = ("tvg_id", "native-guide")
        state = MappingState().remember(config.rules[1].pool_id, "old-4k", "existing-uuid")
        result = plan(config, Snapshot(
            streams={
                (None, "SPORT"): (StreamInfo(11, "DAZN F1", "provider-a", epg_identity=identity),),
                (None, "4K"): (StreamInfo(22, "F1 UHD", "provider-b", epg_identity=identity),),
            },
            group_ids={"SPORT": 10, "4K": 20},
            channels={6: ChannelInfo(
                6, "existing-uuid", "F1 UHD", 3000, 20,
                tvg_id="channel-private-id", epg_data_id=99,
                epg_identity=identity,
            )},
            links={6: (11, 22)},
        ), state, datetime.now(timezone.utc))
        updates = [action for action in result.actions if isinstance(action, UpdateChannel)]
        self.assertEqual(len(updates), 1)
        self.assertEqual(updates[0].channel_id, 6)
        self.assertEqual(updates[0].group_id, 10)
        self.assertEqual(updates[0].fields["channel_group"], 10)
        self.assertEqual(updates[0].fields["channel_number"], 5000)
        self.assertEqual(set(updates[0].stream_ids), {11, 22})

    def test_exact_four_destination_blocks_follow_textual_identity_priority(self):
        config, errors, _warnings = load_config({
            "rules": "SPORT = 1\nTDT = 1000\nCINE = 2000\n4K = 3000",
            "grouping_mode": "epg_identity_name",
            "allow_cross_group_merging": True,
        }, set())
        self.assertFalse(errors)
        identity = ("tvg_id", "shared-service")
        result = plan(config, Snapshot(
            streams={
                (None, "SPORT"): (StreamInfo(1, "Shared SPORT", "shared-service", epg_identity=identity),),
                (None, "TDT"): (StreamInfo(2, "Shared TDT", "shared-service", epg_identity=identity),),
                (None, "CINE"): (StreamInfo(3, "Shared CINE", "shared-service", epg_identity=identity),),
                (None, "4K"): (StreamInfo(4, "Shared UHD", "shared-service", epg_identity=identity),),
            },
            group_ids={"SPORT": 10, "TDT": 20, "CINE": 30, "4K": 40},
        ), MappingState(), datetime.now(timezone.utc))
        created = [action for action in result.actions if isinstance(action, CreateChannel)]
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0].group_name, "SPORT")
        self.assertEqual(created[0].number, 1)
        self.assertEqual(set(created[0].stream_ids), {1, 2, 3, 4})

    def test_existing_channel_only_in_4k_stays_in_4k_without_earlier_identity(self):
        config, errors, _warnings = load_config({
            "rules": "SPORT = 1\nTDT = 1000\nCINE = 2000\n4K = 3000",
            "grouping_mode": "epg_identity_name",
        }, set())
        self.assertFalse(errors)
        identity = ("tvg_id", "exclusive-4k")
        state = MappingState().remember(config.rules[3].pool_id, "owned-4k", "4k-uuid")
        result = plan(config, Snapshot(
            streams={(None, "4K"): (
                StreamInfo(4, "Exclusive UHD", "exclusive-4k", epg_identity=identity),
            )},
            group_ids={"SPORT": 10, "TDT": 20, "CINE": 30, "4K": 40},
            channels={4: ChannelInfo(
                4, "4k-uuid", "Exclusive UHD", 3000, 40,
                epg_data_id=44, epg_identity=identity,
            )},
            links={4: (4,)},
        ), state, datetime.now(timezone.utc))
        updates = [action for action in result.actions if isinstance(action, UpdateChannel)]
        self.assertEqual(len(updates), 1)
        self.assertEqual(updates[0].group_id, 40)
        self.assertEqual(updates[0].number, 3000)
        self.assertFalse(any(
            isinstance(action, (MergeChannels, DeleteChannel))
            and getattr(action, "redundant_id", getattr(action, "channel_id", None)) == 4
            for action in result.actions
        ))

    def test_cross_rule_rehome_skips_occupied_number_without_collision(self):
        config, errors, _warnings = load_config({
            "rules": "SPORT = 5000\n4K = 3000",
            "grouping_mode": "epg_identity_name",
            "allow_cross_group_merging": True,
            "allow_cross_group_merging": True,
        }, set())
        self.assertFalse(errors)
        identity = ("tvg_id", "shared-guide")
        state = MappingState().remember(config.rules[1].pool_id, "owned-4k", "existing-uuid")
        result = plan(config, Snapshot(
            streams={
                (None, "SPORT"): (StreamInfo(11, "Sports One", "shared-guide", epg_identity=identity),),
                (None, "4K"): (StreamInfo(22, "Sports One UHD", "shared-guide", epg_identity=identity),),
            },
            group_ids={"SPORT": 10, "4K": 20},
            channels={
                6: ChannelInfo(
                    6, "existing-uuid", "Sports One UHD", 3000, 20,
                    epg_data_id=99, epg_identity=identity,
                ),
                7: ChannelInfo(7, "Foreign channel", "Other", 5000, 10),
            },
            links={6: (11, 22)},
        ), state, datetime.now(timezone.utc))
        updates = [action for action in result.actions if isinstance(action, UpdateChannel)]
        self.assertEqual(len(updates), 1)
        self.assertEqual(updates[0].group_id, 10)
        self.assertEqual(updates[0].fields["channel_number"], 5001)
        self.assertNotEqual(updates[0].fields["channel_number"], 5000)

    def test_channel_in_unconfigured_group_is_outside_cross_rule_fusion_scope(self):
        config, errors, _warnings = load_config({
            "rules": "SPORT = 1\n4K = 3000",
            "grouping_mode": "epg_identity_name",
        }, set())
        self.assertFalse(errors)
        identity = ("tvg_id", "outside-scope")
        result = plan(config, Snapshot(
            streams={(None, "SPORT"): (
                StreamInfo(11, "Sports One", "outside-scope", epg_identity=identity),
            )},
            group_ids={"SPORT": 10, "4K": 20},
            channels={9: ChannelInfo(
                9, "unconfigured-uuid", "Sports One UHD", 9000, 99,
                epg_data_id=99, epg_identity=identity,
            )},
            links={9: ()},
        ), MappingState(), datetime.now(timezone.utc))
        self.assertFalse(any(
            isinstance(action, (UpdateChannel, MergeChannels, DeleteChannel))
            and (
                getattr(action, "channel_id", None) == 9
                or getattr(action, "survivor_id", None) == 9
                or getattr(action, "redundant_id", None) == 9
            )
            for action in result.actions
        ))

    def test_cross_rule_fusion_keeps_dependency_blockers_active(self):
        config, errors, _warnings = load_config({
            "rules": "SPORT = 5000\n4K = 3000",
            "grouping_mode": "epg_identity_name",
            "allow_cross_group_merging": True,
            "allow_cross_group_merging": True,
        }, set())
        self.assertFalse(errors)
        identity = ("tvg_id", "dependency-protected")
        state = (
            MappingState()
            .remember(config.rules[0].pool_id, "owned-sport", "sport-uuid")
            .remember(config.rules[1].pool_id, "owned-4k", "4k-uuid")
        )
        result = plan(config, Snapshot(
            streams={
                (None, "SPORT"): (StreamInfo(11, "Sports One", "dependency-protected", epg_identity=identity),),
                (None, "4K"): (StreamInfo(22, "Sports One UHD", "dependency-protected", epg_identity=identity),),
            },
            group_ids={"SPORT": 10, "4K": 20},
            channels={
                1: ChannelInfo(1, "sport-uuid", "Sports One", 5000, 10,
                               epg_data_id=11, epg_identity=identity),
                2: ChannelInfo(2, "4k-uuid", "Sports One UHD", 3000, 20,
                               epg_data_id=22, epg_identity=identity),
            },
            links={1: (11,), 2: (22,)},
            fusion_blockers={2: ("recording dependency",)},
        ), state, datetime.now(timezone.utc))
        self.assertFalse(any(isinstance(action, MergeChannels) for action in result.actions))
        self.assertFalse(any(
            isinstance(action, DeleteChannel) and action.channel_id == 2
            for action in result.actions
        ))

    def test_blocked_epg_fusion_preserves_prior_name_key_ownership_across_runs(self):
        now = datetime(2026, 12, 1, tzinfo=timezone.utc)
        config, errors, _warnings = load_config({"rules": "SPORT = 15"}, set())
        self.assertFalse(errors)
        pool_id = config.rules[0].pool_id
        initial_streams = (
            StreamInfo(11, "Champions HD", "chapio"),
            StreamInfo(12, "Champions 5", "mligadecampeones.es"),
        )

        first = plan(config, Snapshot(
            streams={(None, "SPORT"): initial_streams},
            group_ids={"SPORT": 10},
        ), MappingState(), now)
        created = {action.key: action for action in first.actions if isinstance(action, CreateChannel)}
        self.assertEqual(set(created), {"champions", "champions5"})
        uuids = {"champions": "champions-uuid", "champions5": "champions-5-uuid"}
        state = first.state
        channels = {}
        links = {}
        for channel_id, (key, action) in enumerate(created.items(), start=15):
            channels[channel_id] = ChannelInfo(
                channel_id, uuids[key], action.name, action.number, 10,
            )
            links[channel_id] = action.stream_ids
            state = state.remember(pool_id, action.key, uuids[key])
        persisted_after_creation = MappingState.from_dict(state.to_dict())

        config, errors, _warnings = load_config({
            "rules": "SPORT = 15", "grouping_mode": "epg_identity_name",
        }, set())
        self.assertFalse(errors)
        equivalent = ("schedule_equivalent", ("chapio", "mligadecampeones.es"))
        discovered_streams = (
            StreamInfo(11, "Champions HD", "chapio", epg_identity=equivalent),
            StreamInfo(12, "Champions 5", "mligadecampeones.es", epg_identity=equivalent),
        )
        blocked_snapshot = Snapshot(
            streams={(None, "SPORT"): discovered_streams},
            group_ids={"SPORT": 10},
            channels=channels,
            links=links,
            fusion_blockers={16: ("recording dependency",)},
        )
        blocked = plan(config, blocked_snapshot, persisted_after_creation, now)
        self.assertFalse(any(isinstance(action, MergeChannels) for action in blocked.actions))
        self.assertEqual(blocked.state.uuid_for(pool_id, "champions"), "champions-uuid")
        self.assertEqual(blocked.state.uuid_for(pool_id, "champions5"), "champions-5-uuid")
        self.assertFalse(any(isinstance(action, UpdateChannel) for action in blocked.actions))
        self.assertFalse(any(isinstance(action, DeleteChannel) for action in blocked.actions))

        persisted_after_block = MappingState.from_dict(blocked.state.to_dict())
        after_block = plan(config, blocked_snapshot, persisted_after_block, now)
        self.assertEqual(after_block.state.uuid_for(pool_id, "champions"), "champions-uuid")
        self.assertEqual(after_block.state.uuid_for(pool_id, "champions5"), "champions-5-uuid")
        self.assertFalse(any(isinstance(action, (MergeChannels, UpdateChannel, DeleteChannel)) for action in after_block.actions))

    def test_cross_rule_contradictory_epg_identities_remain_separate(self):
        config, errors, _warnings = load_config({
            "rules": "CINE = 2000\n4K = 3000",
            "grouping_mode": "epg_identity_name",
            "allow_cross_group_merging": True,
            "allow_cross_group_merging": True,
        }, set())
        self.assertFalse(errors)
        result = plan(config, Snapshot(
            streams={
                (None, "CINE"): (StreamInfo(1, "M+ Accion", "guide-a", epg_identity=("id", "a")),),
                (None, "4K"): (StreamInfo(2, "M+ Accion UHD", "guide-b", epg_identity=("id", "b")),),
            },
            group_ids={"CINE": 10, "4K": 20},
        ), MappingState(), datetime.now(timezone.utc))
        created = [action for action in result.actions if isinstance(action, CreateChannel)]
        self.assertEqual({action.group_name for action in created}, {"CINE", "4K"})
        self.assertEqual(len(created), 2)

    def test_epg_identity_cross_rule_combination_keeps_exclusive_secondary_entry(self):
        config, errors, _warnings = load_config({
            "rules": "TDT = 1000\n4K = 3000",
            "grouping_mode": "epg_identity_name",
            "allow_cross_group_merging": True,
            "allow_cross_group_merging": True,
        }, set())
        self.assertFalse(errors)
        identity = ("tvg_id", "antena3")
        result = plan(config, Snapshot(
            streams={
                (None, "TDT"): (StreamInfo(1, "Antena 3", "antena3", epg_identity=identity),),
                (None, "4K"): (
                    StreamInfo(2, "A3 UHD", "antena3", epg_identity=identity),
                    StreamInfo(3, "Solo 4K Service", "other", epg_identity=("tvg_id", "solo")),
                ),
            },
            group_ids={"TDT": 10, "4K": 20},
        ), MappingState(), datetime.now(timezone.utc))
        created = [action for action in result.actions if isinstance(action, CreateChannel)]
        self.assertEqual(len(created), 2)
        merged = next(action for action in created if set(action.stream_ids) == {1, 2})
        exclusive = next(action for action in created if action.stream_ids == (3,))
        self.assertEqual(merged.group_name, "TDT")
        self.assertEqual(exclusive.group_name, "4K")

    def test_epg_identity_equivalence_merges_completely_different_names(self):
        identity = ("schedule_equivalent", ("xml-a", "xml-b"))
        items = build_channel_entries((
            StreamInfo(1, "DAZN LALIGA", "xml-a", epg_identity=identity),
            StreamInfo(2, "Completely Different Service 235", "xml-b",
                       epg_identity=identity),
        ), make_config(grouping_mode="epg_identity_name"))
        self.assertEqual(len(items), 1)
        self.assertEqual({s.id for s in items[0].streams}, {1, 2})

    def test_epg_identity_groups_different_names_with_the_same_native_tvg_id(self):
        items = build_channel_entries((
            StreamInfo(1, "DAZN MOTO", "movistarplus.dazmot",
                       epg_identity=("tvg_id", "movistarplus.dazmot")),
            StreamInfo(2, "DAZN MOTO GP FULL", "movistarplus.dazmot",
                       epg_identity=("tvg_id", "movistarplus.dazmot")),
        ), make_config(grouping_mode="epg_identity_name"))
        self.assertEqual(len(items), 1)
        self.assertEqual({s.id for s in items[0].streams}, {1, 2})

    def test_epg_identity_groups_by_identity_despite_ambiguous_names(self):
        items = build_channel_entries((
            StreamInfo(1, "Same HD", "id-a", epg_identity=("id", "a")),
            StreamInfo(2, "Same HD", "id-b", epg_identity=("id", "b")),
            StreamInfo(3, "No EPG HD"),
            StreamInfo(4, "No EPG"),
        ), make_config(grouping_mode="epg_identity_name"))
        self.assertEqual(len(items), 3)
        self.assertEqual(
            {item.epg_identity: {stream.id for stream in item.streams}
             for item in items if item.epg_identity},
            {("id", "a"): {1}, ("id", "b"): {2}},
        )
        unidentified = next(item for item in items if item.epg_identity is None)
        self.assertEqual({stream.id for stream in unidentified.streams}, {3, 4})

    def test_epg_identity_merges_different_names_and_tvg_ids_inside_configured_groups(self):
        config, errors, _warnings = load_config({
            "rules": "SPORT = 100\n4K = 3000",
            "grouping_mode": "epg_identity_name",
            "allow_cross_group_merging": True,
            "allow_cross_group_merging": True,
        }, set())
        self.assertFalse(errors)
        identity = ("schedule_equivalent", ("guide-a", "guide-b"))
        state = (
            MappingState()
            .remember(config.rules[0].pool_id, "old-sport", "sport-uuid")
            .remember(config.rules[1].pool_id, "old-4k", "4k-uuid")
        )
        result = plan(config, Snapshot(
            streams={
                (None, "SPORT"): (StreamInfo(
                    11, "Sports One HD", "provider-guide-a", epg_identity=identity,
                ),),
                (None, "4K"): (StreamInfo(
                    22, "Completely Different Service UHD", "provider-guide-b",
                    epg_identity=identity,
                ),),
            },
            group_ids={"SPORT": 10, "4K": 20},
            channels={
                1: ChannelInfo(
                    1, "sport-uuid", "Sports One HD", 100, 10,
                    tvg_id="assigned-a", epg_data_id=51, epg_identity=identity,
                ),
                2: ChannelInfo(
                    2, "4k-uuid", "Completely Different Service UHD", 3000, 20,
                    tvg_id="assigned-b", epg_data_id=52, epg_identity=identity,
                ),
            },
            links={1: (11,), 2: (22,)},
        ), state, datetime.now(timezone.utc))
        merges = [action for action in result.actions if isinstance(action, MergeChannels)]
        self.assertEqual(len(merges), 1)
        self.assertEqual((merges[0].survivor_id, merges[0].redundant_id), (1, 2))
        self.assertEqual(merges[0].group_id, 10)
        self.assertEqual(set(merges[0].stream_ids), {11, 22})

    def test_schedule_equivalence_identity_is_not_blocked_by_linked_channel_tvg_id(self):
        config = make_config(grouping_mode="epg_identity_name")
        identity = ("schedule_equivalent", ("chapio", "mligadecampeones.es"))
        state = (
            MappingState()
            .remember(config.rules[0].pool_id, "primary", "primary-uuid")
            .remember(config.rules[0].pool_id, "secondary", "secondary-uuid")
            .remember(config.rules[0].pool_id, "unresolved", "unresolved-uuid")
        )
        result = plan(config, Snapshot(
            streams={(None, "Source"): (
                StreamInfo(11, "Champions HD", "chapio", epg_identity=identity),
                StreamInfo(22, "Liga Campeones UHD", "mligadecampeones.es", epg_identity=identity),
                StreamInfo(33, "Champions Max UHD", "chapio", epg_identity=identity),
            )},
            group_ids={"Source": 10},
            channels={
                15: ChannelInfo(
                    15, "primary-uuid", "Champions HD", 15, 10,
                    tvg_id="chapio", epg_data_id=51, epg_identity=identity,
                ),
                16: ChannelInfo(
                    16, "secondary-uuid", "Liga Campeones 4K", 16, 10,
                    tvg_id="mellav", epg_data_id=52, epg_identity=identity,
                ),
                10015: ChannelInfo(
                    10015, "unresolved-uuid", "Champions Max UHD", 10015, 10,
                    tvg_id="legacy-mellav",
                ),
            },
            links={15: (11,), 16: (22,), 10015: (33,)},
        ), state, datetime.now(timezone.utc))
        merges = [action for action in result.actions if isinstance(action, MergeChannels)]
        self.assertEqual(
            {(action.survivor_id, action.redundant_id) for action in merges},
            {(15, 16), (15, 10015)},
        )
        self.assertEqual({stream_id for action in merges for stream_id in action.stream_ids}, {11, 22, 33})

    def test_name_group_keeps_all_fourteen_streams_when_only_six_have_identity(self):
        items = build_channel_entries(tuple(
            StreamInfo(i, "LA 1 HD" if i % 2 else "LA 1", f"la-{i}",
                       epg_identity=("epg", "la1") if i <= 6 else None)
            for i in range(1, 15)
        ), make_config(grouping_mode="epg_identity_name"))
        self.assertEqual(len(items), 1)
        self.assertEqual(len(items[0].streams), 14)
        self.assertEqual(items[0].epg_identity, ("epg", "la1"))

    def test_one_unidentified_stream_does_not_split_seven_stream_name_group(self):
        items = build_channel_entries(tuple(
            StreamInfo(i, "Telecinco" if i == 7 else "Telecinco HD", f"tele-{i}",
                       epg_identity=None if i == 7 else ("epg", "telecinco"))
            for i in range(1, 8)
        ), make_config(grouping_mode="epg_identity_name"))
        self.assertEqual(len(items), 1)
        self.assertEqual({stream.id for stream in items[0].streams}, set(range(1, 8)))

    def test_ambiguous_name_does_not_bridge_distinct_identity_groups(self):
        items = build_channel_entries((
            StreamInfo(1, "Shared Name", "a", epg_identity=("id", "a")),
            StreamInfo(2, "Shared Name", "b", epg_identity=("id", "b")),
            StreamInfo(3, "Name A", "a", epg_identity=("id", "a")),
            StreamInfo(4, "Name B", "b", epg_identity=("id", "b")),
        ), make_config(grouping_mode="epg_identity_name"))
        self.assertEqual(len(items), 2)
        self.assertEqual({stream.id for entry in items for stream in entry.streams}, {1, 2, 3, 4})

    def test_conflict_warning_count_does_not_scale_with_independent_pool_identities(self):
        config = make_config(grouping_mode="epg_identity_name")
        pool_id = config.rules[0].pool_id
        conflict_streams = (
            StreamInfo(1, "Protected Group HD", "xml-a", epg_identity=("id", "a")),
            StreamInfo(2, "Protected Group", "xml-b", epg_identity=("id", "b")),
        )

        def make_plan(independent_count):
            streams = list(conflict_streams)
            channels = {
                1: ChannelInfo(
                    1, "protected-uuid", "Protected Group", 1,
                    group_id=7, tvg_id="xml-a", epg_identity=("id", "a"),
                    epg_tvg_identity=("id", "a"),
                ),
            }
            links = {1: (1, 2)}
            state = MappingState().remember(pool_id, "old-protected", "protected-uuid")
            next_stream_id = 3
            for index in range(independent_count):
                identity = ("id", f"independent-{index}")
                channel_id = index + 2
                stream_id = next_stream_id
                next_stream_id += 1
                name = f"Independent Channel {index}"
                streams.append(StreamInfo(
                    stream_id, name, f"xml-independent-{index}",
                    epg_identity=identity,
                ))
                uuid = f"independent-uuid-{index}"
                channels[channel_id] = ChannelInfo(
                    channel_id, uuid, name, channel_id,
                    group_id=7, tvg_id=f"xml-independent-{index}",
                    epg_identity=identity, epg_tvg_identity=identity,
                )
                links[channel_id] = (stream_id,)
                state = state.remember(pool_id, f"old-independent-{index}", uuid)
            snapshot = Snapshot(
                streams={(None, "Source"): tuple(streams)},
                group_ids={"Source": 7}, channels=channels, links=links,
            )
            return plan(config, snapshot, state, datetime.now(timezone.utc))

        baseline = make_plan(0)
        expanded = make_plan(40)
        protected_warnings = lambda result: [
            warning for warning in result.warnings
            if warning.startswith("fusion BLOCKED:") and "channel #1 id 1" in warning
        ]
        self.assertEqual(len(protected_warnings(baseline)), 1)
        self.assertEqual(len(protected_warnings(expanded)), 1)
        self.assertEqual(sum(w.startswith("fusion BLOCKED:") for w in expanded.warnings), 1)
        self.assertFalse(any(
            isinstance(action, UpdateChannel) and action.channel_id == 1
            for action in expanded.actions
        ))
        self.assertFalse(any(
            isinstance(action, MergeChannels)
            and 1 in {action.survivor_id, action.redundant_id}
            for action in expanded.actions
        ))

    def test_legacy_config_without_option_defaults_to_original_mode(self):
        self.assertFalse(make_config().group_by_normalized_name)
        self.assertFalse(make_config().allow_cross_group_merging)

    def test_legacy_positional_config_construction_remains_compatible(self):
        config = make_config()
        legacy_values = [
            getattr(config, item.name)
            for item in fields(config)
            if item.name != "group_by_normalized_name"
        ]
        legacy_config = type(config)(*legacy_values)
        self.assertFalse(legacy_config.group_by_normalized_name)

    def test_dispatcharr_checkbox_field_uses_boolean_default_false(self):
        module = ast.parse((_PLUGIN_DIR / "plugin.py").read_text(encoding="utf-8"))
        plugin_class = next(
            node for node in module.body
            if isinstance(node, ast.ClassDef) and node.name == "Plugin"
        )
        fields_node = next(
            node.value for node in plugin_class.body
            if isinstance(node, ast.Assign)
            and any(isinstance(target, ast.Name) and target.id == "fields" for target in node.targets)
        )
        field_node = next(
            item for item in fields_node.elts
            if isinstance(item, ast.Dict)
            and any(
                isinstance(key, ast.Constant) and key.value == "id"
                and isinstance(value, ast.Constant) and value.value == "group_by_normalized_name"
                for key, value in zip(item.keys, item.values)
            )
        )
        field = {
            key.value: ast.literal_eval(value)
            for key, value in zip(field_node.keys, field_node.values)
            if isinstance(key, ast.Constant)
            and key.value in {"label", "type", "default"}
        }
        help_text = next(
            literal_string(value)
            for key, value in zip(field_node.keys, field_node.values)
            if isinstance(key, ast.Constant) and key.value == "help_text"
        )
        self.assertEqual(field["label"], "Group streams exclusively by normalized name")
        self.assertEqual(field["type"], "boolean")
        self.assertIs(field["default"], False)
        self.assertEqual(
            help_text,
            "Enable this option if your IPTV providers use shared, generic or "
            "inconsistent TVG-IDs. Streams will be grouped exclusively by "
            "normalized name, avoiding accidental channel merges caused by "
            "incorrect TVG-IDs.",
        )

    def test_original_mode_merges_different_names_with_shared_tvg_id(self):
        entries = grouped([stream(1, "Alpha HD", "shared"), stream(2, "Beta FHD", "shared")])
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].key, "alpha")
        self.assertEqual([item.id for item in entries[0].streams], [2, 1])

    def test_original_mode_merges_same_name_with_different_tvg_ids(self):
        entries = grouped([stream(1, "Channel HD", "one"), stream(2, "Channel FHD", "two")])
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].key, "channel")

    def test_original_mode_ignores_null_and_empty_ids_but_groups_equal_names(self):
        entries = grouped([
            stream(1, "Channel HD", None),
            stream(2, "Channel FHD", ""),
            stream(3, "Other", "null"),
            stream(4, "Elsewhere", "undefined"),
        ])
        self.assertEqual([entry.key for entry in entries], ["channel", "other", "elsewhere"])
        self.assertEqual([item.id for item in entries[0].streams], [2, 1])

    def test_generic_tvg_ids_are_not_positive_cross_name_grouping_evidence(self):
        from automap_channelarr.names import valid_tvg_id

        self.assertIsNone(valid_tvg_id("ext"))
        self.assertIsNone(valid_tvg_id("generic"))
        entries = grouped([
            stream(1, "Dark", "dark.es"),
            stream(2, "M+ Terror", "ext"),
        ])
        self.assertEqual([entry.key for entry in entries], ["dark", "mterror"])

    def test_original_mode_preserves_transitive_tvg_id_merging(self):
        entries = grouped([
            stream(1, "Alpha", "x"),
            stream(2, "Beta", "x"),
            stream(3, "Beta", "y"),
            stream(4, "Gamma", "y"),
        ])
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].key, "alpha")

    def test_name_only_mode_merges_equal_names_despite_different_ids(self):
        entries = grouped([
            stream(1, "Channel HD", "one"),
            stream(2, "Channel FHD", "two"),
        ], True)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].key, "channel")

    def test_name_only_mode_keeps_different_names_with_same_id_separate(self):
        entries = grouped([stream(1, "Alpha HD", "shared"), stream(2, "Beta FHD", "shared")], True)
        self.assertEqual([entry.key for entry in entries], ["alpha", "beta"])

    def test_name_only_mode_ignores_ids_and_does_not_merge_transitively(self):
        entries = grouped([
            stream(1, "Alpha", "x"),
            stream(2, "Beta", "x"),
            stream(3, "Beta", "y"),
            stream(4, "Gamma", "y"),
            stream(5, "Alpha FHD", None),
            stream(6, "Alpha UHD", ""),
        ], True)
        self.assertEqual([entry.key for entry in entries], ["alpha", "beta", "gamma"])
        self.assertEqual([item.id for item in entries[0].streams], [6, 5, 1])

    def test_name_only_mode_groups_spaced_and_attached_resolution_variants(self):
        variants = [
            "M+ LaLigaTV",
            "M+ LaLigaTV HD",
            "M+ LaLigaTVHD",
            "M+ LaLigaTV SD",
            "M+ LaLigaTVSD",
            "M+ LaLigaTV FHD",
            "M+ LaLigaTVFHD",
            "M+ LaLigaTV UHD",
            "M+ LaLigaTVUHD",
            "M+ LaLigaTV 4K",
            "M+ LaLigaTV4K",
            "M+ LaLigaTV 2160p",
            "M+ LaLigaTV2160p",
            "M+ LaLigaTV 1080p",
            "M+ LaLigaTV1080p",
            "M+ LaLigaTV 720p",
            "M+ LaLigaTV720p",
        ]
        entries = grouped([stream(i, name, f"provider-{i}") for i, name in enumerate(variants, 1)], True)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].key, "mlaligatv")

    def test_name_only_mode_strips_attached_codec_and_fps_suffixes(self):
        variants = [
            "M+ LaLigaTV",
            "M+ LaLigaTVHEVC",
            "M+ LaLigaTVH265",
            "M+ LaLigaTVH.265",
            "M+ LaLigaTV50FPS",
            "M+ LaLigaTV HD HEVC 50FPS",
        ]
        entries = grouped([stream(i, name, f"provider-{i}") for i, name in enumerate(variants, 1)], True)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].key, "mlaligatv")

    def test_name_only_mode_strips_stacked_attached_markers(self):
        entries = grouped([
            stream(1, "LaLigaTV"),
            stream(2, "LaLigaTVHDHEVC50FPS"),
        ], True)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].key, "laligatv")

    def test_name_only_mode_keeps_channel_number_before_trailing_hd(self):
        entries = grouped([
            stream(1, "LaLigaTV"),
            stream(2, "LaLigaTV235"),
            stream(3, "LaLigaTV235HD"),
        ], True)
        self.assertEqual([entry.key for entry in entries], ["laligatv", "laligatv235"])
        self.assertEqual([item.id for item in entries[1].streams], [2, 3])

    def test_name_only_mode_groups_spaced_fhd_and_fps_with_base_name(self):
        entries = grouped([
            stream(1, "LaLigaTV"),
            stream(2, "LaLigaTV FHD 50FPS"),
        ], True)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].key, "laligatv")

    def test_name_only_mode_keeps_nonterminal_hd_marker(self):
        entries = grouped([
            stream(1, "LaLigaTV"),
            stream(2, "LaLigaTVHD235"),
        ], True)
        self.assertEqual([entry.key for entry in entries], ["laligatv", "laligatvhd235"])

    def test_name_only_mode_preserves_fullhd_as_a_whole_word(self):
        entries = grouped([
            stream(1, "FULL"),
            stream(2, "FULLHD"),
        ], True)
        self.assertEqual([entry.key for entry in entries], ["full", "fullhd"])

    def test_name_only_mode_recognizes_hd_plus_as_one_marker(self):
        entries = grouped([
            stream(1, "M+ LaLigaTV", "base"),
            stream(2, "M+ LaLigaTVHD+", "hd-plus"),
        ], True)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].key, "mlaligatv")

        # The grouping-only cleanup must not change the existing display name.
        display_name = grouped([stream(3, "M+ LaLigaTVHD+")], True)[0].name
        legacy_display_name = grouped([stream(4, "M+ LaLigaTVHD+")], False)[0].name
        self.assertEqual(display_name, legacy_display_name)

    def test_name_only_mode_strips_full_and_fullhd_without_losing_channel_number(self):
        entries = grouped([
            stream(1, "M+ LaLigaTV"),
            stream(2, "M+ LaLigaTV FULL"),
            stream(3, "M+ LaLigaTV FULLHD"),
            stream(4, "M+ LaLigaTV 2"),
            stream(5, "M+ LaLigaTV 2 FULL"),
            stream(6, "M+ LaLigaTV 3"),
        ], True)
        self.assertEqual([entry.key for entry in entries], ["mlaligatv", "mlaligatv2", "mlaligatv3"])
        self.assertEqual([item.id for item in entries[0].streams], [1, 2, 3])
        self.assertEqual([item.id for item in entries[1].streams], [4, 5])

    def test_name_only_mode_strips_marker_before_separated_channel_number(self):
        entries = grouped([
            stream(1, "LaLigaTV"),
            stream(2, "LaLigaTV 235"),
            stream(3, "LaLigaTVHD 235"),
            stream(4, "LaLigaTV235"),
            stream(5, "LaLigaTVHD235"),
            stream(6, "LaLigaTVHD+ 235"),
            stream(7, "LaLigaTVFULLHD 235"),
            stream(8, "LaLigaTVHDHEVC50FPS 235"),
        ], True)
        self.assertEqual(
            [entry.key for entry in entries],
            ["laligatv", "laligatv235", "laligatvhd235"],
        )
        self.assertEqual([item.id for item in entries[1].streams], [2, 3, 4, 6, 7, 8])

    def test_name_only_mode_keeps_marker_like_real_text(self):
        entries = grouped([
            stream(1, "M+ LaLigaTV"),
            stream(2, "M+ LaLigaTV FULLNESS"),
            stream(3, "M+ LaLigaTVHDPLUS"),
            stream(4, "M+ LaLigaTV FULL Channel"),
            stream(5, "ChannelFULL"),
            stream(6, "ChannelFULLHDBrand"),
        ], True)
        self.assertEqual(
            [entry.key for entry in entries],
            ["mlaligatv", "mlaligatvfullness", "mlaligatvhdplus",
             "mlaligatvfullchannel", "channelfull", "channelfullhdbrand"],
        )

    def test_original_mode_keeps_its_existing_marker_and_number_behavior(self):
        entries = grouped([
            stream(1, "M+ LaLigaTV", "base"),
            stream(2, "M+ LaLigaTVHD+", "hd-plus"),
            stream(3, "M+ LaLigaTV FULL", "full"),
            stream(4, "M+ LaLigaTV FULLHD", "fullhd"),
            stream(5, "M+ LaLigaTV 2", "two"),
            stream(6, "M+ LaLigaTV 2 FULL", "two-full"),
            stream(7, "LaLigaTV 235", "number"),
            stream(8, "LaLigaTVHD 235", "number-hd"),
        ], False)
        self.assertEqual(
            [entry.key for entry in entries],
            ["mlaligatv", "mlaligatvhd", "mlaligatvfull", "mlaligatvfullhd",
             "mlaligatv2", "mlaligatv2full", "laligatv235", "laligatvhd235"],
        )
        self.assertEqual([item.id for item in entries[0].streams], [1])

    def test_original_mode_retains_original_cleaning_and_tvg_id_grouping(self):
        entries = grouped([
            stream(1, "LaLigaTV", "base"),
            stream(2, "LaLigaTV FHD 50FPS", "other"),
            stream(3, "LaLigaTVHDHEVC50FPS", "stacked"),
            stream(4, "LaLigaTV235HD", "numbered"),
            stream(5, "LaLigaTVHD235", "middle-marker"),
            stream(6, "FULL", "full"),
            stream(7, "FULLHD", "fullhd"),
        ], False)
        self.assertEqual(
            [entry.key for entry in entries],
            ["laligatv", "laligatvhdhevc50fps", "laligatv235hd",
             "laligatvhd235", "full", "fullhd"],
        )
        self.assertEqual([item.id for item in entries[0].streams], [2, 1])

    def test_name_only_mode_preserves_channel_numbers_and_nonterminal_text(self):
        names = [
            "LaLigaTV",
            "LaLigaTV 235",
            "LaLigaTV235",
            "HDMI News",
            "ChannelHDB",
            "ChannelHD2",
            "ChannelHDPlus",
            "ChannelFULL",
            "ChannelFULLHD",
        ]
        entries = grouped([stream(i, name) for i, name in enumerate(names, 1)], True)
        self.assertEqual(
            [entry.key for entry in entries],
            ["laligatv", "laligatv235", "hdminews", "channelhdb",
             "channelhd2", "channelhdplus", "channelfull", "channel"],
        )
        self.assertEqual(entries[1].name, "LaLigaTV235")
        attached = grouped([stream(20, "M+ LaLigaTVHD")], True)
        self.assertEqual(attached[0].name, "M+ LaLigaTVHD")

    def test_name_only_mode_groups_equivalent_provider_names_with_different_ids(self):
        entries = grouped([
            stream(1, "M+ LaLigaTVHD", "provider-one"),
            stream(2, "M+ LaLigaTV UHD", "provider-two"),
        ], True)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].key, "mlaligatv")
        self.assertEqual({item.tvg_id for item in entries[0].streams}, {"provider-one", "provider-two"})

    def test_original_mode_keeps_original_keys_for_attached_markers(self):
        entries = grouped([
            stream(1, "M+ LaLigaTV", "one"),
            stream(2, "M+ LaLigaTVHD", "two"),
        ], False)
        self.assertEqual([entry.key for entry in entries], ["mlaligatv", "mlaligatvhd"])

    def test_failover_quality_order_is_identical_in_both_modes(self):
        variants = [
            stream(1, "Channel HD", "id-a", account=2),
            stream(2, "Channel FHD", "id-b", account=1),
            stream(3, "Channel UHD", "id-c", account=3),
        ]
        for option in (..., True):
            with self.subTest(name_only=option):
                entries = grouped(variants, option)
                self.assertEqual(len(entries), 1)
                self.assertEqual([item.id for item in entries[0].streams], [3, 2, 1])

    def test_failover_ties_use_account_then_stream_id_in_both_modes(self):
        variants = [
            stream(9, "Channel FHD", "same", account=2),
            stream(5, "Channel 1080p", "other", account=1),
            stream(3, "Channel 1080i", "third", account=1),
        ]
        for option in (..., True):
            with self.subTest(name_only=option):
                entries = grouped(variants, option)
                self.assertEqual([item.id for item in entries[0].streams], [3, 5, 9])

    def test_epg_primary_stream_selection_is_unchanged_between_modes(self):
        streams = [
            stream(1, "Channel HD", "lower-priority-id", account=1),
            stream(2, "Channel UHD", "preferred-id", account=2),
        ]
        snapshot = Snapshot(
            streams={(None, "Source"): tuple(streams)},
            group_ids={"Source": 10},
            epg_ids={"lower-priority-id": 20, "preferred-id": 30},
        )
        for option in (..., True):
            with self.subTest(name_only=option):
                result = plan(make_config(option), snapshot, MappingState(), datetime.now(timezone.utc))
                created = next(action for action in result.actions if isinstance(action, CreateChannel))
                self.assertEqual(created.stream_ids, (2, 1))
                self.assertEqual(created.tvg_id, "preferred-id")
                self.assertEqual(created.epg_id, 30)

    def test_planner_group_count_changes_only_with_grouping_mode(self):
        snapshot = Snapshot(
            streams={(None, "Source"): (
                stream(1, "Alpha HD", "shared"),
                stream(2, "Beta FHD", "shared"),
            )},
            group_ids={"Source": 10},
            epg_ids={"shared": 50},
        )
        legacy = plan(make_config(), snapshot, MappingState(), datetime.now(timezone.utc))
        name_only = plan(make_config(True), snapshot, MappingState(), datetime.now(timezone.utc))
        legacy_creates = [a for a in legacy.actions if isinstance(a, CreateChannel)]
        name_only_creates = [a for a in name_only.actions if isinstance(a, CreateChannel)]
        self.assertEqual(len(legacy_creates), 1)
        self.assertEqual(len(name_only_creates), 2)
        self.assertEqual({a.tvg_id for a in name_only_creates}, {"shared"})
        self.assertEqual({a.epg_id for a in name_only_creates}, {50})

    def test_existing_uuid_number_and_failover_links_remain_stable(self):
        for option in (False, True):
            with self.subTest(name_only=option):
                config = make_config(option)
                streams = (stream(1, "Channel HD"), stream(2, "Channel FHD"))
                initial = Snapshot(
                    streams={(None, "Source"): streams},
                    group_ids={"Source": 10},
                )
                first = plan(config, initial, MappingState(), datetime.now(timezone.utc))
                created = next(action for action in first.actions if isinstance(action, CreateChannel))
                self.assertEqual(created.number, 100)
                key = created.key
                state = first.state.remember(created.pool_id, key, "stable-uuid")

                existing = Snapshot(
                    streams={(None, "Source"): streams},
                    group_ids={"Source": 10},
                    channels={5: ChannelInfo(5, "stable-uuid", created.name, created.number, 10)},
                    links={5: created.stream_ids},
                )
                rerun = plan(config, existing, state, datetime.now(timezone.utc))
                self.assertFalse(any(isinstance(action, (CreateChannel, DeleteChannel)) for action in rerun.actions))
                self.assertFalse(any(isinstance(action, UpdateChannel) for action in rerun.actions))
                self.assertEqual(rerun.state.uuid_for(created.pool_id, key), "stable-uuid")

    def test_existing_epg_assignment_is_preserved_when_no_replacement_matches(self):
        config = make_config()
        streams = (stream(1, "Channel HD", "unmapped-id"),)
        snapshot = Snapshot(
            streams={(None, "Source"): streams},
            group_ids={"Source": 10},
            channels={5: ChannelInfo(
                5, "stable-uuid", "Channel", 100, 10,
                tvg_id="previous-id", epg_data_id=777,
            )},
            links={5: (1,)},
            epg_ids={},
        )
        result = plan(config, snapshot, MappingState(), datetime.now(timezone.utc))
        self.assertFalse(any(
            isinstance(action, UpdateChannel) and "epg_data" in action.fields
            for action in result.actions
        ))

    def test_new_channel_uses_exact_epg_display_name_when_tvg_id_is_missing(self):
        result = plan(
            make_config(),
            Snapshot(
                streams={(None, "Source"): (stream(1, "DAZN MOTO GP FULL"),)},
                group_ids={"Source": 10},
                epg_name_ids={"dazn moto gp full": 91},
            ),
            MappingState(),
            datetime.now(timezone.utc),
        )
        created = next(a for a in result.actions if isinstance(a, CreateChannel))
        self.assertEqual(created.epg_id, 91)

    def test_new_channel_uses_exact_alternative_display_name(self):
        result = plan(
            make_config(),
            Snapshot(
                streams={(None, "Source"): (stream(1, "DAZN MOTO"),)},
                group_ids={"Source": 10},
                epg_name_ids={"dazn moto": 92},
            ),
            MappingState(),
            datetime.now(timezone.utc),
        )
        created = next(a for a in result.actions if isinstance(a, CreateChannel))
        self.assertEqual(created.epg_id, 92)

    def test_existing_unassigned_channel_gets_name_match_without_other_changes(self):
        result = plan(
            make_config(),
            Snapshot(
                streams={(None, "Source"): (stream(1, "DAZN RALLY TV", "bad-id"),)},
                group_ids={"Source": 10},
                channels={5: ChannelInfo(5, "stable", "DAZN RALLY TV", 100, 10,
                                         tvg_id="bad-id")},
                links={5: (1,)},
                epg_name_ids={"dazn rally tv": 93},
            ),
            MappingState(),
            datetime.now(timezone.utc),
        )
        update = next(a for a in result.actions if isinstance(a, UpdateChannel))
        self.assertEqual(update.fields, {"epg_data": 93})
        self.assertEqual(update.number, 100)
        self.assertEqual(update.stream_ids, (1,))

    def test_existing_manual_epg_is_never_replaced_by_id_or_name(self):
        result = plan(
            make_config(),
            Snapshot(
                streams={(None, "Source"): (stream(1, "Movistar Plus+", "valid-id"),)},
                group_ids={"Source": 10},
                channels={5: ChannelInfo(5, "stable", "Movistar Plus+", 100, 10,
                                         tvg_id="old-id", epg_data_id=777)},
                links={5: (1,)},
                epg_ids={"valid-id": 94},
                epg_name_ids={"movistar plus+": 95},
            ),
            MappingState(),
            datetime.now(timezone.utc),
        )
        self.assertFalse(any(
            isinstance(a, UpdateChannel) and "epg_data" in a.fields
            for a in result.actions
        ))

    def test_conflicting_exact_tvg_id_and_name_leave_new_channel_unmatched(self):
        result = plan(
            make_config(),
            Snapshot(
                streams={(None, "Source"): (stream(1, "Movistar Plus+", "wrong-guide"),)},
                group_ids={"Source": 10},
                epg_ids={"wrong-guide": 96},
                epg_name_ids={"movistar plus+": 97},
            ),
            MappingState(),
            datetime.now(timezone.utc),
        )
        created = next(a for a in result.actions if isinstance(a, CreateChannel))
        self.assertIsNone(created.epg_id)

    def test_conflicting_existing_tvg_id_and_name_do_not_force_epg_change(self):
        result = plan(
            make_config(),
            Snapshot(
                streams={(None, "Source"): (stream(1, "Movistar Plus+", "wrong-guide"),)},
                group_ids={"Source": 10},
                channels={5: ChannelInfo(5, "stable", "Movistar Plus+", 100, 10,
                                         tvg_id="wrong-guide")},
                links={5: (1,)},
                epg_ids={"wrong-guide": 96},
                epg_name_ids={"movistar plus+": 97},
            ),
            MappingState(),
            datetime.now(timezone.utc),
        )
        self.assertFalse(any(
            isinstance(a, UpdateChannel) and "epg_data" in a.fields
            for a in result.actions
        ))

    def test_ambiguous_exact_names_are_not_assigned(self):
        result = plan(
            make_config(),
            Snapshot(
                streams={(None, "Source"): (stream(1, "LALIGA TV HYPERMOTION"),)},
                group_ids={"Source": 10},
                epg_name_ids={"laliga tv hypermotion": None},
                ambiguous_epg_names=frozenset({"laliga tv hypermotion"}),
            ),
            MappingState(),
            datetime.now(timezone.utc),
        )
        created = next(a for a in result.actions if isinstance(a, CreateChannel))
        self.assertIsNone(created.epg_id)

    def test_numbered_laliga_channels_keep_distinct_exact_epg_identity(self):
        result = plan(
            make_config(True),
            Snapshot(
                streams={(None, "Source"): (
                    stream(1, "LALIGA TV HYPERMOTION 1"),
                    stream(2, "LALIGA TV HYPERMOTION 2"),
                )},
                group_ids={"Source": 10},
                epg_name_ids={
                    "laliga tv hypermotion 1": 101,
                    "laliga tv hypermotion 2": 102,
                },
            ),
            MappingState(),
            datetime.now(timezone.utc),
        )
        created = [a for a in result.actions if isinstance(a, CreateChannel)]
        self.assertEqual({a.name: a.epg_id for a in created}, {
            "LALIGA TV HYPERMOTION 1": 101,
            "LALIGA TV HYPERMOTION 2": 102,
        })

    def test_consecutive_sync_adds_stream_without_changing_channel_identity(self):
        config = make_config()
        original = stream(1, "Channel HD", "guide-id")
        first = plan(
            config,
            Snapshot(streams={(None, "Source"): (original,)}, group_ids={"Source": 10}),
            MappingState(),
            datetime.now(timezone.utc),
        )
        created = next(action for action in first.actions if isinstance(action, CreateChannel))
        state = first.state.remember(created.pool_id, created.key, "retained-uuid")

        new_primary = stream(2, "Channel UHD", "guide-id")
        updated = plan(
            config,
            Snapshot(
                streams={(None, "Source"): (original, new_primary)},
                group_ids={"Source": 10},
                channels={8: ChannelInfo(
                    8, "retained-uuid", created.name, created.number, 10,
                    tvg_id="guide-id", epg_data_id=90,
                )},
                links={8: (1,)},
                epg_ids={"guide-id": 90},
            ),
            state,
            datetime.now(timezone.utc),
        )
        actions = [action for action in updated.actions if isinstance(action, UpdateChannel)]
        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0].channel_id, 8)
        self.assertEqual(actions[0].number, 100)
        self.assertEqual(actions[0].stream_ids, (2, 1))
        self.assertEqual(actions[0].fields, {})
        self.assertFalse(any(isinstance(action, (CreateChannel, DeleteChannel)) for action in updated.actions))
        self.assertEqual(updated.state.uuid_for(created.pool_id, created.key), "retained-uuid")

    def test_transition_from_original_merge_to_name_only_preserves_alpha_and_creates_beta(self):
        now = datetime(2026, 11, 27, tzinfo=timezone.utc)
        streams = (
            stream(1, "Alpha HD", "shared"),
            stream(2, "Beta HD", "shared"),
            stream(3, "Alpha FHD", "shared"),
        )
        snapshot = Snapshot(
            streams={(None, "Source"): streams},
            group_ids={"Source": 10},
        )

        original_plan = plan(make_config(), snapshot, MappingState(), now)
        original_channel = next(
            action for action in original_plan.actions
            if isinstance(action, CreateChannel)
        )
        self.assertEqual(original_channel.key, "alpha")
        self.assertEqual(original_channel.stream_ids, (3, 1, 2))
        state = original_plan.state.remember(
            original_channel.pool_id, original_channel.key, "alpha-uuid"
        )

        transition_snapshot = Snapshot(
            streams={(None, "Source"): streams},
            group_ids={"Source": 10},
            channels={41: ChannelInfo(
                41, "alpha-uuid", "Alpha", original_channel.number, 10,
                tvg_id="shared",
            )},
            links={41: original_channel.stream_ids},
        )
        split_plan = plan(make_config(True), transition_snapshot, state, now)
        updates = [a for a in split_plan.actions if isinstance(a, UpdateChannel)]
        creates = [a for a in split_plan.actions if isinstance(a, CreateChannel)]
        deletes = [a for a in split_plan.actions if isinstance(a, DeleteChannel)]

        self.assertEqual(len(updates), 1)
        self.assertEqual(updates[0].channel_id, 41)
        self.assertEqual(updates[0].number, original_channel.number)
        self.assertEqual(updates[0].stream_ids, (3, 1))
        self.assertEqual(len(creates), 1)
        self.assertEqual(creates[0].name, "Beta")
        self.assertEqual(creates[0].stream_ids, (2,))
        self.assertEqual(creates[0].number, original_channel.number + 1)
        self.assertEqual(deletes, [])
        self.assertEqual(split_plan.state.uuid_for(original_channel.pool_id, "alpha"), "alpha-uuid")

    def test_transition_from_name_only_to_original_merge_respects_orphan_grace(self):
        now = datetime(2026, 11, 27, tzinfo=timezone.utc)
        name_only_config = make_config(True, orphan_grace_days=7)
        streams = (
            stream(1, "Alpha HD", "shared"),
            stream(2, "Beta HD", "shared"),
            stream(3, "Alpha FHD", "shared"),
        )
        initial = plan(
            name_only_config,
            Snapshot(streams={(None, "Source"): streams}, group_ids={"Source": 10}),
            MappingState(),
            now,
        )
        created = [a for a in initial.actions if isinstance(a, CreateChannel)]
        self.assertEqual([a.key for a in created], ["alpha", "beta"])
        self.assertEqual([a.number for a in created], [100, 101])

        state = initial.state
        channels = {}
        links = {}
        channel_id_by_key = {}
        for channel_id, action in enumerate(created, start=41):
            uuid = f"{action.key}-uuid"
            channel_id_by_key[action.key] = channel_id
            channels[channel_id] = ChannelInfo(
                channel_id, uuid, action.name, action.number, 10,
                tvg_id=action.tvg_id, epg_data_id=action.epg_id,
            )
            links[channel_id] = action.stream_ids
            state = state.remember(action.pool_id, action.key, uuid)

        merged_snapshot = Snapshot(
            streams={(None, "Source"): streams},
            group_ids={"Source": 10},
            channels=channels,
            links=links,
        )
        original_config = make_config(orphan_grace_days=7)
        merged = plan(original_config, merged_snapshot, state, now)
        updates = [a for a in merged.actions if isinstance(a, UpdateChannel)]
        self.assertEqual(len(updates), 1)
        self.assertEqual(updates[0].channel_id, channel_id_by_key["alpha"])
        self.assertEqual(updates[0].number, 100)
        self.assertEqual(updates[0].stream_ids, (3, 1, 2))
        self.assertFalse(any(isinstance(a, (CreateChannel, DeleteChannel)) for a in merged.actions))
        self.assertEqual(merged.state.uuid_for("/Source", "alpha"), "alpha-uuid")
        self.assertEqual(merged.state.uuid_for("/Source", "beta"), "beta-uuid")
        self.assertIsNotNone(merged.state.pools["/Source"]["beta"][1])

        # Model the applied stream-link update: the merged Alpha channel owns all
        # streams, while the orphan Beta channel remains present but unlinked.
        post_merge_snapshot = Snapshot(
            streams={(None, "Source"): streams},
            group_ids={"Source": 10},
            channels=channels,
            links={channel_id_by_key["alpha"]: (3, 1, 2), channel_id_by_key["beta"]: ()},
        )
        before_grace = plan(
            original_config, post_merge_snapshot, merged.state, now + timedelta(days=6)
        )
        self.assertFalse(any(isinstance(a, DeleteChannel) for a in before_grace.actions))
        self.assertEqual(before_grace.state.uuid_for("/Source", "beta"), "beta-uuid")

        # Switching back before expiry lets the remembered Beta UUID reclaim
        # the now-unlinked channel and clears its orphan timer.
        switched_back = plan(
            name_only_config, post_merge_snapshot, before_grace.state,
            now + timedelta(days=6),
        )
        restored_beta = next(
            action for action in switched_back.actions
            if isinstance(action, UpdateChannel) and action.channel_id == channel_id_by_key["beta"]
        )
        self.assertEqual(restored_beta.stream_ids, (2,))
        self.assertFalse(any(isinstance(a, (CreateChannel, DeleteChannel)) for a in switched_back.actions))
        self.assertEqual(switched_back.state.uuid_for("/Source", "beta"), "beta-uuid")
        self.assertIsNone(switched_back.state.pools["/Source"]["beta"][1])

        grace_elapsed = plan(
            original_config, post_merge_snapshot, before_grace.state,
            now + timedelta(days=7),
        )
        deleted = [a for a in grace_elapsed.actions if isinstance(a, DeleteChannel)]
        self.assertEqual(len(deleted), 1)
        self.assertEqual(deleted[0].channel_id, channel_id_by_key["beta"])


if __name__ == "__main__":
    unittest.main()
