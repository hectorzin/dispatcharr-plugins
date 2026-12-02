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
sys.modules.setdefault("fcntl", types.ModuleType("fcntl"))

from automap_channelarr.config import load_config  # noqa: E402
from automap_channelarr.names import StreamInfo, build_channel_entries  # noqa: E402
from automap_channelarr.planner import (  # noqa: E402
    ChannelInfo,
    CreateChannel,
    DeleteChannel,
    MergeChannels,
    Snapshot,
    UpdateChannel,
    _channel_identity_relation,
    _suggest_epg_id,
    plan,
)
from automap_channelarr.plugin import _schedule_identity_candidates  # noqa: E402
from automap_channelarr.identity_resolution import (  # noqa: E402
    catalog_name_identity_index,
    catalog_row_identities,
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
    def test_epg_name_index_preserves_primary_and_alternate_name_ambiguity(self):
        catalog = (
            {
                "id": 11, "tvg_id": "guide.a", "name": "Shared Primary",
                "alternative_names": ["Shared Alias"], "epg_source_priority": 10,
                "epg_source_id": 2,
            },
            {
                "id": 12, "tvg_id": "guide.b", "name": "Other Primary",
                "alternative_names": ["Shared Alias"], "epg_source_priority": 5,
                "epg_source_id": 1,
            },
        )
        identities = {11: ("tvg_id", "guide.a"), 12: ("tvg_id", "guide.b")}
        name_ids, ambiguous, candidates = catalog_name_identity_index(catalog, identities)
        self.assertIsNone(name_ids["shared alias"])
        self.assertIn("shared alias", ambiguous)
        self.assertEqual(candidates["shared alias"], frozenset(identities.values()))

        shared = ("schedule_equivalent", ("guide.a", "guide.b"))
        equivalent_ids, equivalent_ambiguous, equivalent_candidates = (
            catalog_name_identity_index(catalog, {11: shared, 12: shared})
        )
        self.assertEqual(equivalent_ids["shared alias"], 11)
        self.assertNotIn("shared alias", equivalent_ambiguous)
        self.assertEqual(equivalent_candidates["shared alias"], frozenset({shared}))
        snapshot = Snapshot(
            epg_ids={"guide.b": 12},
            epg_identity_by_id={11: shared, 12: shared},
            epg_name_ids=equivalent_ids,
            ambiguous_epg_names=equivalent_ambiguous,
        )
        self.assertEqual(_suggest_epg_id("Shared Alias", "guide.b", snapshot), 12)

    def test_epg_name_index_rejects_names_shared_by_incompatible_primary_identities(self):
        catalog = (
            {"id": 21, "tvg_id": "one", "name": "Shared", "alternative_names": []},
            {"id": 22, "tvg_id": "two", "name": "Shared", "alternative_names": []},
        )
        identities = {21: ("tvg_id", "one"), 22: ("tvg_id", "two")}
        name_ids, ambiguous, _candidates = catalog_name_identity_index(catalog, identities)
        self.assertIsNone(name_ids["shared"])
        self.assertIn("shared", ambiguous)
        snapshot = Snapshot(
            epg_ids={"two": 22}, epg_name_ids=name_ids,
            ambiguous_epg_names=ambiguous,
        )
        self.assertEqual(_suggest_epg_id("Shared", "two", snapshot), 22)

    def test_unknown_same_name_streams_fall_back_together_across_raw_ids(self):
        entries = build_channel_entries((
            StreamInfo(1, "M+ Drama 2", "moviestardrama.es"),
            StreamInfo(2, "M+ Drama 2 HD", "moviestardrama.es"),
            StreamInfo(3, "M+ Drama 2 4K", ""),
            StreamInfo(4, "M+ Drama 2 UHD", "ext"),
        ), make_config(grouping_mode="epg_identity_name"))
        self.assertEqual(len(entries), 1)
        self.assertIsNone(entries[0].epg_identity)
        self.assertFalse(entries[0].epg_conflict)
        self.assertEqual({item.id for item in entries[0].streams}, {1, 2, 3, 4})

    def test_unknown_name_fallback_cannot_bridge_two_known_epg_identities(self):
        entries = build_channel_entries((
            StreamInfo(1, "Shared Channel", "guide.a", epg_identity=("tvg_id", "guide.a")),
            StreamInfo(2, "Shared Channel HD", "guide.b", epg_identity=("tvg_id", "guide.b")),
            StreamInfo(3, "Shared Channel 4K", "unknown.a"),
            StreamInfo(4, "Shared Channel UHD", ""),
            StreamInfo(5, "Shared Channel SD", "ext"),
        ), make_config(grouping_mode="epg_identity_name"))
        self.assertEqual(len(entries), 3)
        known = {entry.epg_identity for entry in entries if entry.epg_identity}
        self.assertEqual(known, {("tvg_id", "guide.a"), ("tvg_id", "guide.b")})
        unknown = [entry for entry in entries if entry.epg_identity is None]
        self.assertEqual(len(unknown), 1)
        self.assertTrue(all(entry.epg_conflict for entry in unknown))
        self.assertEqual({stream.id for stream in unknown[0].streams}, {3, 4, 5})

    def test_epg_identity_relation_separates_unknown_from_different(self):
        identity = ("schedule_equivalent", ("epg-a", "epg-b"))
        unknown = ChannelInfo(1, "unknown", "Unknown", 1, epg_data_id=99)
        different = ChannelInfo(
            2, "different", "Different", 2, epg_data_id=98,
            epg_identity=("tvg_id", "unrelated"),
        )
        equivalent = ChannelInfo(
            3, "equivalent", "Equivalent", 3, epg_data_id=97,
            epg_identity=identity,
        )
        self.assertEqual(_channel_identity_relation(unknown, identity), "unknown")
        self.assertEqual(_channel_identity_relation(different, identity), "different")
        self.assertEqual(_channel_identity_relation(equivalent, identity), "equivalent")

    def test_equivalence_source_grants_are_empty_by_default_and_validate_format(self):
        config, errors, _warnings = load_config({"rules": "Source = 100"}, set())
        self.assertEqual(errors, [])
        self.assertEqual(config.authorized_equivalence_sources, ())
        config, errors, _warnings = load_config({
            "rules": "Source = 100",
            "authorized_equivalence_sources": "12:" + ("a" * 64),
        }, set())
        self.assertEqual(errors, [])
        self.assertEqual(config.authorized_equivalence_sources, ((12, "a" * 64),))
        config, errors, _warnings = load_config({
            "rules": "Source = 100", "authorized_equivalence_sources": "12:bad",
        }, set())
        self.assertIsNone(config)
        self.assertTrue(any("source-id:origin-sha256" in error for error in errors))

    def test_conflicted_stream_evidence_cannot_be_voted_into_an_identity(self):
        config = make_config(grouping_mode="epg_identity_name")
        identity = ("tvg_id", "epg-a")
        entries = build_channel_entries((
            StreamInfo(1, "Shared Channel", "a", epg_identity=identity),
            StreamInfo(2, "Shared Channel HD", None, epg_conflict=True),
        ), config)
        self.assertEqual(len(entries), 2)
        unresolved = next(entry for entry in entries if entry.epg_conflict)
        self.assertIsNone(unresolved.epg_identity)

    def test_schedule_candidates_include_assignments_from_all_source_groups(self):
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

    def test_epg_identity_across_rules_uses_textual_priority_not_start_number(self):
        config, errors, _warnings = load_config({
            "rules": "SPORT = 5000\n4K = 3000",
            "grouping_mode": "epg_identity_name",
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

    def test_existing_secondary_only_channel_moves_to_winning_group_and_number_block(self):
        config, errors, _warnings = load_config({
            "rules": "SPORT = 5000\n4K = 3000",
            "grouping_mode": "epg_identity_name",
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

    def test_cross_rule_contradictory_epg_identities_remain_separate(self):
        config, errors, _warnings = load_config({
            "rules": "CINE = 2000\n4K = 3000",
            "grouping_mode": "epg_identity_name",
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

    def test_equal_names_with_incompatible_epg_identities_stay_in_separate_groups(self):
        items = build_channel_entries((
            StreamInfo(1, "Shared", "one", epg_identity=("tvg_id", "one")),
            StreamInfo(2, "Shared HD", "two", epg_identity=("tvg_id", "two")),
        ), make_config(grouping_mode="epg_identity_name"))
        self.assertEqual(len(items), 2)
        self.assertEqual({item.epg_identity for item in items}, {
            ("tvg_id", "one"), ("tvg_id", "two"),
        })

    def test_unidentified_same_name_streams_are_not_assigned_among_multiple_identities(self):
        items = build_channel_entries((
            StreamInfo(1, "Shared", "one", epg_identity=("tvg_id", "one")),
            StreamInfo(2, "Shared", "two", epg_identity=("tvg_id", "two")),
            StreamInfo(3, "Shared", None),
        ), make_config(grouping_mode="epg_identity_name"))
        unresolved = next(item for item in items if 3 in {s.id for s in item.streams})
        self.assertTrue(unresolved.epg_conflict)
        self.assertIsNone(unresolved.epg_identity)
        self.assertEqual({s.id for s in unresolved.streams}, {3})

    def test_unresolved_streams_can_still_group_by_equal_raw_tvg_id(self):
        items = build_channel_entries((
            StreamInfo(1, "Provider Label One", "shared.raw.id"),
            StreamInfo(2, "Provider Label Two", "shared.raw.id"),
        ), make_config(grouping_mode="epg_identity_name"))
        self.assertEqual(len(items), 1)
        self.assertIsNone(items[0].epg_identity)
        self.assertEqual({stream.id for stream in items[0].streams}, {1, 2})

    def test_catalog_casefold_collision_keeps_rows_as_distinct_identities(self):
        identities = catalog_row_identities((
            {"id": 1, "tvg_id": "Channel.ID"},
            {"id": 2, "tvg_id": "channel.id"},
        ))
        self.assertNotEqual(identities[1], identities[2])

    def test_epg_identity_separates_conflicting_ids_and_keeps_unambiguous_name_fallback(self):
        items = build_channel_entries((
            StreamInfo(1, "Same HD", "id-a", epg_identity=("id", "a")),
            StreamInfo(2, "Same HD", "id-b", epg_identity=("id", "b")),
            StreamInfo(3, "No EPG HD"),
            StreamInfo(4, "No EPG"),
        ), make_config(grouping_mode="epg_identity_name"))
        self.assertEqual(len(items), 3)
        self.assertEqual({frozenset(s.id for s in item.streams) for item in items}, {
            frozenset({1}), frozenset({2}), frozenset({3, 4}),
        })
        self.assertEqual({item.epg_identity for item in items if item.epg_identity}, {
            ("id", "a"), ("id", "b"),
        })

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
