"""Program-sequence equivalence rules, independent of Django."""

from __future__ import annotations

import unittest
import io
import tempfile
import zipfile
from datetime import datetime, timedelta, timezone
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
    compare_tvg_id_pairs,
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

    def test_six_long_identical_blocks_covering_72_hours_are_equivalent(self):
        start = self.now - timedelta(hours=18)
        rows = [
            {"start_time": start + timedelta(hours=12 * i),
             "end_time": start + timedelta(hours=12 * (i + 1)),
             "title": "M+ Deportes 2"}
            for i in range(6)
        ]
        result = compare_schedules(rows, rows, self.now)
        self.assertEqual(result.result, EQUIVALENT)
        self.assertEqual(result.matched_programs, 6)
        candidate_rows = [
            {**row,
             "start_time": row["start_time"] + timedelta(seconds=30),
             "end_time": row["end_time"] + timedelta(seconds=30)}
            for row in rows
        ]
        self.assertEqual(
            _schedule_candidate_pairs((('arthur', 'mdeportes2.es'),),
                                      {'arthur': rows, 'mdeportes2.es': candidate_rows}, self.now),
            {('arthur', 'mdeportes2.es')},
        )

    def test_many_short_matches_cannot_replace_24_hours(self):
        start = self.now - timedelta(hours=20)
        rows = [
            {"start_time": start + timedelta(hours=i),
             "end_time": start + timedelta(hours=i, minutes=30),
             "title": f"Short {i}"}
            for i in range(20)
        ]
        self.assertEqual(compare_schedules(rows, rows, self.now).result, UNKNOWN)

    def test_matching_schedule_with_holes_counts_only_effective_hours(self):
        start = self.now - timedelta(hours=18)
        rows = [
            {"start_time": start + timedelta(hours=4 * i),
             "end_time": start + timedelta(hours=4 * i + 2),
             "title": f"Block {i}"}
            for i in range(8)
        ]
        result = compare_schedules(rows, rows, self.now)
        self.assertEqual(result.overlap_hours, 30)
        self.assertEqual(result.result, UNKNOWN)

    def test_identifying_duration_keeps_correct_titles_when_match_has_empty_interval(self):
        start = self.now - timedelta(hours=18)
        left = [
            {"start_time": start, "end_time": start + timedelta(hours=12),
             "title": "Sin emisión"},
            {"start_time": start + timedelta(hours=12),
             "end_time": start + timedelta(hours=24), "title": "Sin emisión"},
            {"start_time": start + timedelta(hours=24),
             "end_time": start + timedelta(hours=36), "title": "Identifying show"},
        ]
        right = [dict(row) for row in left]
        # This second match precedes the identifying match but is clipped away
        # by the common window, which previously shifted zip(intervals, matches).
        left.insert(0, {"start_time": start - timedelta(hours=2),
                        "end_time": start - timedelta(hours=1), "title": "Earlier"})
        right.insert(0, {"start_time": start - timedelta(hours=2),
                         "end_time": start - timedelta(hours=1), "title": "Earlier"})
        result = compare_schedules(left, right, self.now)
        self.assertEqual(result.result, UNKNOWN)

    def test_conflicting_dense_schedules_can_be_different_under_24_matched_hours(self):
        start = self.now - timedelta(hours=18)
        left = [
            {"start_time": start + timedelta(hours=6 * i),
             "end_time": start + timedelta(hours=6 * (i + 1)),
             "title": f"Left programme {i}"}
            for i in range(6)
        ]
        right = [dict(row, title=f"Right programme {i}") for i, row in enumerate(left)]
        result = compare_schedules(left, right, self.now)
        self.assertEqual(result.result, DIFFERENT)
        self.assertLess(result.coverage, 0.35)

    def test_generic_titles_alone_do_not_prove_equivalence(self):
        start = self.now - timedelta(hours=18)
        rows = [
            {"start_time": start + timedelta(hours=12 * i),
             "end_time": start + timedelta(hours=12 * (i + 1)),
             "title": title}
            for i, title in enumerate(("Sin emisión", "Programa por determinar", "Sin emisión"))
        ]
        self.assertEqual(compare_schedules(rows, rows, self.now).result, UNKNOWN)

    def test_generic_titles_do_not_create_candidate_pairs(self):
        rows = [
            {"start_time": self.now - timedelta(hours=12 * i),
             "end_time": self.now - timedelta(hours=12 * (i - 1)),
             "title": "Sin emisión"}
            for i in range(1, 4)
        ]
        self.assertEqual(
            _schedule_candidate_pairs((('first', 'second'),),
                                      {'first': rows, 'second': rows}, self.now),
            set(),
        )

    def test_short_contradictory_schedule_remains_unknown(self):
        left = self.baseline[:4]
        right = [dict(row, title="Other regional show") for row in left]
        self.assertNotEqual(compare_schedules(left, right, self.now).result, EQUIVALENT)

    def test_sparse_matches_across_more_than_24_hours_are_not_dense(self):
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
        self.assertLess(result.overlap_hours, 24)
        self.assertEqual(result.matched_programs, 0)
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
