"""Program-sequence equivalence rules, independent of Django."""

from __future__ import annotations

import unittest
import io
import json
from types import SimpleNamespace
import sys
import tempfile
import types
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from epg_equivalence import (
    DIFFERENT,
    EQUIVALENT,
    UNKNOWN,
    ScheduleComparison,
    _BoundedReader,
    _schedule_candidate_pairs,
    _validate_zip_directory,
    compare_schedules,
    compare_declared_schedule_coherence,
    compare_tvg_id_pairs,
    read_xmltv_evidence,
    _source_grant_key,
)


def schedule(now, *, shift=timedelta(0), changed=None, count=14):
    start = now - timedelta(hours=12)
    rows = []
    for index in range(count):
        at = start + timedelta(hours=index * 2) + shift
        title = f"Programme {index}"
        if index == changed:
            title = "Different regional programme"
        rows.append({
            "start_time": at,
            "end_time": at + timedelta(hours=2),
            "title": title,
        })
    return rows


class ScheduleEquivalenceTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 3, 15, 12, tzinfo=timezone.utc)
        self.baseline = schedule(self.now)

    def test_dense_two_day_sequences_match_with_small_time_and_title_format_drift(self):
        equivalent = [
            {
                **row,
                "start_time": row["start_time"] + timedelta(seconds=45),
                "end_time": row["end_time"] + timedelta(seconds=45),
                "title": row["title"].upper(),
            }
            for row in self.baseline
        ]
        result = compare_schedules(self.baseline, equivalent, self.now)
        self.assertEqual(result.result, EQUIVALENT)
        self.assertGreaterEqual(result.matched_programs, 8)
        self.assertGreaterEqual(result.matched_days, 2)

    def test_shared_single_sports_broadcast_is_not_enough(self):
        event = self.baseline[2]
        result = compare_schedules([event], [event], self.now)
        self.assertEqual(result.result, UNKNOWN)

    def test_material_regional_disconnect_blocks_equivalence(self):
        result = compare_schedules(
            self.baseline, schedule(self.now, changed=6), self.now,
        )
        self.assertEqual(result.result, DIFFERENT)

    def test_large_schedule_time_shift_is_a_contradiction(self):
        result = compare_schedules(
            self.baseline, schedule(self.now, shift=timedelta(hours=1)), self.now,
        )
        self.assertEqual(result.result, DIFFERENT)

    def test_one_day_or_partial_schedule_remains_unknown(self):
        result = compare_schedules(
            self.baseline[:5], self.baseline[:5], self.now,
        )
        self.assertEqual(result.result, UNKNOWN)

    def test_eight_sparse_matches_across_more_than_eighteen_hours_are_not_dense(self):
        start = self.now - timedelta(hours=18)
        sparse = [
            {
                "start_time": start + timedelta(hours=3 * index),
                "end_time": start + timedelta(hours=3 * index, minutes=15),
                "title": f"Sparse programme {index}",
            }
            for index in range(8)
        ]
        result = compare_schedules(sparse, sparse, self.now)
        self.assertGreaterEqual(result.overlap_hours, 18)
        self.assertEqual(result.matched_programs, 8)
        self.assertEqual(result.result, UNKNOWN)

    def test_matching_fragment_cannot_hide_incomplete_schedule_coverage(self):
        start = self.now - timedelta(hours=18)
        sparse = [
            {
                "start_time": start + timedelta(hours=3 * index),
                "end_time": start + timedelta(hours=3 * index, minutes=15),
                "title": f"Sparse programme {index}",
            }
            for index in range(8)
        ]
        complete = schedule(self.now)
        result = compare_schedules(complete, sparse, self.now)
        self.assertNotEqual(result.result, EQUIVALENT)

    def test_title_normalization_handles_accents_and_punctuation(self):
        left = schedule(self.now)
        right = [
            {**row, "title": row["title"].replace("Programme", "Programmé!")}
            for row in left
        ]
        self.assertEqual(compare_schedules(left, right, self.now).result, EQUIVALENT)

    def test_identical_current_and_future_schedule_ignores_extra_history(self):
        future = [
            {
                "start_time": self.now + timedelta(hours=2 * index),
                "end_time": self.now + timedelta(hours=2 * (index + 1)),
                "title": f"Future programme {index}",
            }
            for index in range(14)
        ]
        history = [
            {
                "start_time": self.now - timedelta(hours=18) + timedelta(hours=2 * index),
                "end_time": self.now - timedelta(hours=16) + timedelta(hours=2 * index),
                "title": f"Historical programme {index}",
            }
            for index in range(9)
        ]
        history.extend(future)
        result = compare_schedules(history, future, self.now)
        self.assertEqual(result.result, EQUIVALENT)

    def test_schedule_absence_is_not_a_contradiction(self):
        partial = self.baseline[:9]
        result = compare_schedules(self.baseline, partial, self.now)
        self.assertNotEqual(result.result, DIFFERENT)

    def test_explicit_generator_declaration_proves_sparse_but_complete_clone_group(self):
        left, right = "sports.original", "sports.clone"
        group = [left, right]
        marker = "dispatcharr-equivalent-ids-v1:" + json.dumps(
            group, ensure_ascii=True, separators=(",", ":"),
        ).encode("utf-8").hex()
        rows = [
            (left, f'<channel id="{left}"><display-name>A</display-name><!--{marker}--></channel>'),
            (right, f'<channel id="{right}"><display-name>B</display-name><!--{marker}--></channel>'),
        ]
        start = (self.now - timedelta(hours=1)).strftime("%Y%m%d%H%M%S %z")
        stop = (self.now + timedelta(hours=1)).strftime("%Y%m%d%H%M%S %z")
        programmes = "".join(
            f'<programme start="{start}" stop="{stop}" '
            f'channel="{tvg_id}"><title>Generic sports</title></programme>'
            for tvg_id in group
        )
        data = ('<?xml version="1.0"?><tv>' + "".join(value for _key, value in rows)
                + programmes + "</tv>").encode()
        fake_tasks = types.ModuleType("apps.epg.tasks")
        fake_tasks._HTML_ENTITY_DOCTYPE = b""
        fake_tasks.parse_xmltv_time = lambda value: datetime.strptime(
            value, "%Y%m%d%H%M%S %z",
        ).replace(tzinfo=timezone.utc)
        fake_apps = types.ModuleType("apps")
        fake_epg = types.ModuleType("apps.epg")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "guide.xml"
            path.write_bytes(data)
            with patch.dict(sys.modules, {
                "apps": fake_apps, "apps.epg": fake_epg, "apps.epg.tasks": fake_tasks,
            }):
                schedules, declarations = read_xmltv_evidence(path, set(group), self.now)
        self.assertEqual(len(schedules[left]), 1)
        self.assertEqual(declarations, (tuple(sorted(group)),))

    def test_sparse_explicit_equivalence_maps_only_after_verified_declaration(self):
        left, right = "sports.original", "sports.clone"
        rows = {left: {"id": 1, "tvg_id": left}, right: {"id": 2, "tvg_id": right}}
        sparse = schedule(self.now, count=3)
        with (
            patch("epg_equivalence._load_database_schedules",
                  return_value=({left: sparse, right: sparse}, {})),
            patch("epg_equivalence._load_local_xmltv_schedules",
                  return_value=({left: sparse, right: sparse}, {left, right}, ((left, right),))),
        ):
            identities = compare_tvg_id_pairs(((left, right),), rows, self.now)
        self.assertEqual(set(identities.values()), {
            ("schedule_equivalent", tuple(sorted((left, right)))),
        })

    def test_authorized_candidate_sources_are_scanned_even_with_dense_database_rows(self):
        left, right = "dense.first", "dense.clone"
        source = SimpleNamespace(pk=71, source_type="xmltv", url="https://guide.test/one.xml")
        grants = (_source_grant_key(source),)
        rows = {
            left: {"id": 1, "tvg_id": left, "epg_source_id": source.pk},
            right: {"id": 2, "tvg_id": right, "epg_source_id": source.pk},
        }
        dense = schedule(self.now)
        with (
            patch("epg_equivalence._load_database_schedules",
                  return_value=({left: dense, right: dense}, {source.pk: source})),
            patch("epg_equivalence._load_local_xmltv_schedules",
                  return_value=({}, {left, right}, ())) as load_local,
        ):
            identities = compare_tvg_id_pairs(((left, right),), rows, self.now, grants)
        self.assertEqual(load_local.call_args.args[0], {left, right})
        self.assertEqual(len(set(identities.values())), 1)

    def test_incomplete_xmltv_fallback_preserves_database_schedule_evidence(self):
        left, right = "fallback.first", "fallback.clone"
        source = SimpleNamespace(pk=72, source_type="xmltv", url="https://guide.test/two.xml")
        grants = (_source_grant_key(source),)
        rows = {
            left: {"id": 1, "tvg_id": left, "epg_source_id": source.pk},
            right: {"id": 2, "tvg_id": right, "epg_source_id": source.pk},
        }
        dense = schedule(self.now)
        with (
            patch("epg_equivalence._load_database_schedules",
                  return_value=({left: dense, right: dense}, {source.pk: source})),
            patch("epg_equivalence._load_local_xmltv_schedules",
                  return_value=({}, {left, right}, ())),
        ):
            identities = compare_tvg_id_pairs(((left, right),), rows, self.now, grants)
        self.assertEqual(len(set(identities.values())), 1)

    def test_source_grant_changes_when_source_origin_changes(self):
        original = SimpleNamespace(
            pk=12, source_type="xmltv", url="https://guide.test/one.xml",
        )
        changed = SimpleNamespace(
            pk=12, source_type="xmltv", url="https://guide.test/two.xml",
        )
        replacement = SimpleNamespace(
            pk=13, source_type="xmltv", url=original.url,
        )
        self.assertNotEqual(_source_grant_key(original), _source_grant_key(changed))
        self.assertNotEqual(_source_grant_key(original), _source_grant_key(replacement))

    def test_xmltv_casefold_collisions_reject_schedules_and_declarations(self):
        left, right = "sports.id", "SPORTS.ID"
        marker = "dispatcharr-equivalent-ids-v1:" + json.dumps(
            [left, right], separators=(",", ":"),
        ).encode().hex()
        start = (self.now - timedelta(hours=1)).strftime("%Y%m%d%H%M%S %z")
        stop = (self.now + timedelta(hours=1)).strftime("%Y%m%d%H%M%S %z")
        data = (
            f'<tv><channel id="{left}"><!--{marker}--></channel>'
            f'<channel id="{right}"><!--{marker}--></channel>'
            f'<programme start="{start}" stop="{stop}" channel="{left}"><title>A</title></programme>'
            f'<programme start="{start}" stop="{stop}" channel="{right}"><title>A</title></programme></tv>'
        ).encode()
        fake_tasks = types.ModuleType("apps.epg.tasks")
        fake_tasks._HTML_ENTITY_DOCTYPE = b""
        fake_tasks.parse_xmltv_time = lambda value: datetime.strptime(
            value, "%Y%m%d%H%M%S %z",
        ).replace(tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "guide.xml"
            path.write_bytes(data)
            with patch.dict(sys.modules, {
                "apps": types.ModuleType("apps"),
                "apps.epg": types.ModuleType("apps.epg"),
                "apps.epg.tasks": fake_tasks,
            }):
                schedules, declarations = read_xmltv_evidence(path, {left, right}, self.now)
        self.assertEqual(schedules, {})
        self.assertEqual(declarations, ())

    def test_current_contradictory_schedule_vetoes_explicit_equivalence(self):
        left, right = "sports.original", "sports.clone"
        rows = {left: {"id": 1, "tvg_id": left}, right: {"id": 2, "tvg_id": right}}
        first = schedule(self.now)
        conflicting = schedule(self.now, changed=6)
        with (
            patch("epg_equivalence._load_database_schedules",
                  return_value=({left: first, right: conflicting}, {})),
            patch("epg_equivalence._load_local_xmltv_schedules",
                  return_value=({left: first, right: first}, {left, right}, ((left, right),))),
        ):
            identities = compare_tvg_id_pairs(((left, right),), rows, self.now)
        self.assertNotIn(left, identities)
        self.assertNotIn(right, identities)

    def test_sparse_declared_schedule_still_rejects_an_overlapping_conflicting_title(self):
        left = schedule(self.now, count=3)
        right = schedule(self.now, count=3, changed=1)
        result = compare_declared_schedule_coherence(left, right, self.now)
        self.assertEqual(result.result, DIFFERENT)

    def test_shared_time_with_different_programme_is_a_contradiction(self):
        result = compare_schedules(
            self.baseline, schedule(self.now, changed=6), self.now,
        )
        self.assertEqual(result.result, DIFFERENT)

    def test_candidate_index_counts_repeated_title_occurrences(self):
        left = [
            {
                "start_time": self.now - timedelta(hours=12) + timedelta(hours=2 * index),
                "end_time": self.now - timedelta(hours=10) + timedelta(hours=2 * index),
                "title": f"Show {index % 3}",
            }
            for index in range(14)
        ]
        right = [
            {
                **row,
                "start_time": row["start_time"] + timedelta(seconds=30),
                "end_time": row["end_time"] + timedelta(seconds=30),
            }
            for row in left
        ]
        self.assertEqual(compare_schedules(left, right, self.now).result, EQUIVALENT)
        self.assertEqual(
            _schedule_candidate_pairs((("daznlaliga.es", "daznli"),),
                                      {"daznlaliga.es": left, "daznli": right}, self.now),
            {("daznlaliga.es", "daznli")},
        )

    def test_512_identical_epgs_use_one_representative_comparison(self):
        ids = tuple(f"clone.{index:03d}" for index in range(512))
        catalog = {
            tvg_id: {"id": index, "tvg_id": tvg_id, "epg_source_id": 1}
            for index, tvg_id in enumerate(ids)
        }
        identical = schedule(self.now)
        schedules = {tvg_id: identical for tvg_id in ids}
        with (
            patch("epg_equivalence._load_database_schedules",
                  return_value=(schedules, {})),
            patch("epg_equivalence._load_local_xmltv_schedules",
                  return_value=({}, set())),
            patch("epg_equivalence.compare_schedules",
                  wraps=compare_schedules) as compare,
        ):
            identities = compare_tvg_id_pairs((ids,), catalog, self.now)
        self.assertEqual(len(set(identities.values())), 1)
        self.assertEqual(len(identities), 512)
        self.assertEqual(compare.call_count, 1)

    def test_equivalent_schedules_with_extra_history_remain_candidates(self):
        future = [
            {
                "start_time": self.now + timedelta(hours=2 * index),
                "end_time": self.now + timedelta(hours=2 * (index + 1)),
                "title": f"Future programme {index}",
            }
            for index in range(14)
        ]
        history = [
            {
                "start_time": self.now - timedelta(hours=18) + timedelta(hours=2 * index),
                "end_time": self.now - timedelta(hours=16) + timedelta(hours=2 * index),
                "title": f"Old programme {index}",
            }
            for index in range(9)
        ]
        with (
            patch(
                "epg_equivalence._load_database_schedules",
                return_value=({"first": history + future, "second": future}, {}),
            ),
            patch("epg_equivalence._load_local_xmltv_schedules", return_value=({}, set())),
        ):
            identities = compare_tvg_id_pairs(
                (("first", "second"),),
                {
                    "first": {"id": 1, "tvg_id": "first", "epg_source_id": 1},
                    "second": {"id": 2, "tvg_id": "second", "epg_source_id": 1},
                },
                self.now,
            )
        self.assertEqual(set(identities.values()), {("schedule_equivalent", ("first", "second"))})

    def test_partial_conflict_remains_an_edge_contradiction(self):
        left = schedule(self.now)
        right = schedule(self.now, changed=6)
        self.assertEqual(compare_schedules(left, right, self.now).result, DIFFERENT)
        self.assertEqual(
            _schedule_candidate_pairs((("first.id", "second.id"),),
                                      {"first.id": left, "second.id": right}, self.now),
            {("first.id", "second.id")},
        )

    def test_overlapping_pairwise_classes_are_not_closed_transitively(self):
        fake_rows = {
            key: {"id": index, "tvg_id": key, "epg_source_id": 1}
            for index, key in enumerate(("a", "b", "c"), 1)
        }
        pair_results = {
            ("a", "b"): EQUIVALENT,
            ("b", "c"): EQUIVALENT,
            ("a", "c"): DIFFERENT,
        }

        def compare(left, right, _now):
            left_id, right_id = left[-1]["title"], right[-1]["title"]
            if left_id == right_id:
                return ScheduleComparison(EQUIVALENT, "same representative")
            key = tuple(sorted((left_id, right_id)))
            return ScheduleComparison(pair_results[key], "fixture")

        fake_schedules = {
            key: [
                {
                    "start_time": self.now - timedelta(hours=12) + timedelta(hours=2 * index),
                    "end_time": self.now - timedelta(hours=10) + timedelta(hours=2 * index),
                    "title": key if index == 13 else "Common programme",
                }
                for index in range(14)
            ]
            for key in fake_rows
        }
        with (
            patch("epg_equivalence._load_database_schedules", return_value=(fake_schedules, {})),
            patch("epg_equivalence._load_local_xmltv_schedules", return_value=({}, set())),
            patch("epg_equivalence.compare_schedules", side_effect=compare),
        ):
            result = compare_tvg_id_pairs(
                (("a", "b"), ("b", "c")), fake_rows,
                self.now,
            )
        self.assertEqual(result, {})

    def test_bounded_reader_rejects_size_and_elapsed_time_overruns(self):
        reader = _BoundedReader(io.BytesIO(b"12345"), 4, float("inf"))
        with self.assertRaisesRegex(ValueError, "size limit"):
            reader.read(8)
        expired = _BoundedReader(io.BytesIO(b"x"), 10, 0)
        with self.assertRaisesRegex(TimeoutError, "time limit"):
            expired.read(1)

    def test_zip_member_count_is_rejected_before_archive_expansion(self):
        with tempfile.TemporaryDirectory(prefix="automap-zip-cap-") as directory:
            path = f"{directory}/many.zip"
            with zipfile.ZipFile(path, "w") as archive:
                for index in range(1025):
                    archive.writestr(f"member-{index}.txt", "x")
            with self.assertRaisesRegex(ValueError, "too many members"):
                _validate_zip_directory(path)


if __name__ == "__main__":
    unittest.main()
