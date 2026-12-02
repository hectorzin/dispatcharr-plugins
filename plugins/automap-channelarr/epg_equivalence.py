"""Conservative schedule evidence for EPG IDs that share a channel-name group.

The module has no Dispatcharr fork dependencies. ORM access and local XMLTV
fallbacks use only official EPGSource, EPGData, and ProgramData data.
"""

from __future__ import annotations

import gzip
import hashlib
import html
import io
import json
import lzma
import os
import re
import struct
import time
import unicodedata
import zipfile
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path


UNKNOWN = "unknown"
EQUIVALENT = "equivalent"
DIFFERENT = "different"

MAX_TVG_IDS_PER_XMLTV_SOURCE = 512
MAX_XMLTV_BYTES = 256 * 1024 * 1024
MAX_XMLTV_SECONDS = 30.0
MAX_XMLTV_PROGRAMMES_SCANNED = 250_000
MAX_XMLTV_ZIP_MEMBERS = 1024
MAX_XMLTV_ZIP_DIRECTORY_BYTES = 8 * 1024 * 1024
MAX_PROGRAMS_PER_TVG_ID = 160
MAX_XMLTV_ROWS_PER_SOURCE = MAX_TVG_IDS_PER_XMLTV_SOURCE * MAX_PROGRAMS_PER_TVG_ID
START_TOLERANCE = timedelta(minutes=2)
END_TOLERANCE = timedelta(minutes=4)
EVIDENCE_LOOKBACK = timedelta(hours=18)
EVIDENCE_LOOKAHEAD = timedelta(hours=54)
MIN_OVERLAP = timedelta(hours=18)
MIN_MATCHED_PROGRAMS = 8
MIN_MATCHED_DAYS = 2
MIN_SCHEDULE_COVERAGE = 0.55
MAX_XMLTV_FILE_FUTURE_SKEW = timedelta(minutes=2)

_TITLE_PUNCTUATION = re.compile(r"[^\w\s]+", re.UNICODE)
_WHITESPACE = re.compile(r"\s+")
EQUIVALENCE_COMMENT_PREFIX = "dispatcharr-equivalent-ids-v1:"
MAX_DECLARED_EQUIVALENCE_IDS = 512
MAX_DECLARED_EQUIVALENCE_PAYLOAD_CHARS = 1_048_576
_TVG_ID_PLACEHOLDERS = frozenset((
    "0", "default", "ext", "generic", "n/a", "na", "none", "null", "undefined", "unknown",
))


def _normalize_declared_tvg_id(value):
    normalized = value.strip().casefold() if isinstance(value, str) else ""
    return normalized if normalized and normalized not in _TVG_ID_PLACEHOLDERS else None


@dataclass(frozen=True)
class ScheduleComparison:
    result: str
    reason: str
    matched_programs: int = 0
    matched_days: int = 0
    overlap_hours: float = 0.0
    coverage: float = 0.0


def is_schedule_identity(identity):
    return (
        isinstance(identity, tuple)
        and len(identity) == 2
        and identity[0] == "schedule_equivalent"
        and isinstance(identity[1], tuple)
    )


def schedule_identity(tvg_ids):
    return ("schedule_equivalent", tuple(sorted(set(tvg_ids))))


def normalize_program_title(title):
    if not isinstance(title, str):
        return ""
    value = unicodedata.normalize("NFKD", html.unescape(title))
    value = "".join(char for char in value if not unicodedata.combining(char))
    value = _TITLE_PUNCTUATION.sub(" ", value.casefold())
    return _WHITESPACE.sub(" ", value).strip()


def compare_schedules(left, right, now):
    """Classify two bounded schedules without treating a shared show as proof.

    Equivalence requires a dense, multi-day, near-complete one-to-one sequence
    of matching titles and times. A material unmatched programme is treated as
    a contradiction; sparse or ambiguous schedules remain unknown.
    """
    low = now - EVIDENCE_LOOKBACK
    high = now + EVIDENCE_LOOKAHEAD
    left_items = _clean_schedule(left, low, high)
    right_items = _clean_schedule(right, low, high)
    if len(left_items) < MIN_MATCHED_PROGRAMS or len(right_items) < MIN_MATCHED_PROGRAMS:
        return ScheduleComparison(UNKNOWN, "insufficient programme rows")

    start = max(left_items[0][0], right_items[0][0], low)
    end = min(max(item[1] for item in left_items), max(item[1] for item in right_items), high)
    overlap = end - start
    overlap_hours = max(0.0, overlap.total_seconds() / 3600)
    if overlap < MIN_OVERLAP:
        return ScheduleComparison(UNKNOWN, "insufficient shared time coverage", overlap_hours=overlap_hours)

    left_items = [item for item in left_items if item[0] < end and item[1] > start]
    right_items = [item for item in right_items if item[0] < end and item[1] > start]
    matches, unmatched_left, unmatched_right = _match_programmes(left_items, right_items)
    matched_days = len({item[0].astimezone(timezone.utc).date() for item, _other in matches})
    matched_intervals = [
        (
            max(a[0], b[0], start),
            min(a[1], b[1], end),
            "",
        )
        for a, b in matches
        if min(a[1], b[1], end) > max(a[0], b[0], start)
    ]
    matched_seconds = _union_duration(matched_intervals, start, end)
    left_seconds = _union_duration(left_items, start, end)
    right_seconds = _union_duration(right_items, start, end)
    # Compare against the larger schedule footprint so a short fragment cannot
    # look complete merely because the other feed is much more comprehensive.
    denominator = max(left_seconds, right_seconds)
    coverage = matched_seconds / denominator if denominator else 0.0
    unmatched = unmatched_left + unmatched_right
    # A row missing from the other feed is a coverage gap, not a conflict.
    # Call it contradictory only when the other feed schedules a different
    # programme over the same time span.
    material_unmatched = []
    for item in unmatched_left:
        if any(
            other[2] != item[2]
            and min(item[1], other[1], end) - max(item[0], other[0], start)
            >= timedelta(minutes=12)
            for other in right_items
        ):
            material_unmatched.append(item)
    for item in unmatched_right:
        if any(
            other[2] != item[2]
            and min(item[1], other[1], end) - max(item[0], other[0], start)
            >= timedelta(minutes=12)
            for other in left_items
        ):
            material_unmatched.append(item)
    dense = (
        len(left_items) >= MIN_MATCHED_PROGRAMS
        and len(right_items) >= MIN_MATCHED_PROGRAMS
        and left_seconds >= overlap.total_seconds() * MIN_SCHEDULE_COVERAGE
        and right_seconds >= overlap.total_seconds() * MIN_SCHEDULE_COVERAGE
    )

    if (
        dense
        and len(matches) >= MIN_MATCHED_PROGRAMS
        and matched_days >= MIN_MATCHED_DAYS
        and coverage >= 0.94
        and not material_unmatched
    ):
        return ScheduleComparison(
            EQUIVALENT, "dense multi-day schedule sequence matches",
            len(matches), matched_days, overlap_hours, coverage,
        )
    if dense and material_unmatched:
        return ScheduleComparison(
            DIFFERENT, "material unmatched programmes in shared coverage",
            len(matches), matched_days, overlap_hours, coverage,
        )
    if dense and len(matches) < MIN_MATCHED_PROGRAMS and coverage < 0.35:
        return ScheduleComparison(
            DIFFERENT, "programme sequences substantially differ",
            len(matches), matched_days, overlap_hours, coverage,
        )
    return ScheduleComparison(
        UNKNOWN, "schedule evidence is partial or inconclusive",
        len(matches), matched_days, overlap_hours, coverage,
    )


def compare_declared_schedule_coherence(left, right, now):
    """Find material conflicts in short schedules for a declared clone pair."""
    comparison = compare_schedules(left, right, now)
    if comparison.result != UNKNOWN:
        return comparison
    low = now - EVIDENCE_LOOKBACK
    high = now + EVIDENCE_LOOKAHEAD
    left_items = _clean_schedule(left, low, high)
    right_items = _clean_schedule(right, low, high)
    if not left_items or not right_items:
        return comparison
    for item in left_items:
        if any(
            other[2] != item[2]
            and min(item[1], other[1], high) - max(item[0], other[0], low)
            >= timedelta(minutes=12)
            for other in right_items
        ):
            return ScheduleComparison(
                DIFFERENT, "declared clone schedules contain conflicting programmes",
            )
    for item in right_items:
        if any(
            other[2] != item[2]
            and min(item[1], other[1], high) - max(item[0], other[0], low)
            >= timedelta(minutes=12)
            for other in left_items
        ):
            return ScheduleComparison(
                DIFFERENT, "declared clone schedules contain conflicting programmes",
            )
    return comparison


def _clean_schedule(rows, low, high):
    result = {}
    for row in rows or ():
        start = row.get("start_time")
        end = row.get("end_time")
        title = normalize_program_title(row.get("title"))
        sub_title = normalize_program_title(row.get("sub_title"))
        if not isinstance(start, datetime) or not isinstance(end, datetime) or not title:
            continue
        if start.tzinfo is None:
            start = start.replace(tzinfo=timezone.utc)
        if end.tzinfo is None:
            end = end.replace(tzinfo=timezone.utc)
        if end <= start or end <= low or start >= high:
            continue
        result[(start, end, title, sub_title)] = (start, end, title, sub_title)
    return sorted(result.values())[:MAX_PROGRAMS_PER_TVG_ID]


def _match_programmes(left, right):
    unused = set(range(len(right)))
    matches = []
    unmatched_left = []
    for item in left:
        start, end, title, sub_title = item
        candidates = [
            index for index in unused
            if right[index][2] == title
            and not (sub_title and right[index][3] and sub_title != right[index][3])
            and abs(right[index][0] - start) <= START_TOLERANCE
            and abs(right[index][1] - end) <= END_TOLERANCE
        ]
        if not candidates:
            unmatched_left.append(item)
            continue
        best = min(
            candidates,
            key=lambda index: (
                abs((right[index][0] - start).total_seconds())
                + abs((right[index][1] - end).total_seconds()),
                index,
            ),
        )
        unused.remove(best)
        matches.append((item, right[best]))
    return matches, unmatched_left, [right[index] for index in sorted(unused)]


def _union_duration(items, start, end):
    intervals = sorted(
        (max(item[0], start), min(item[1], end))
        for item in items
        if item[0] < end and item[1] > start
    )
    total = 0.0
    current_start = current_end = None
    for interval_start, interval_end in intervals:
        if current_start is None:
            current_start, current_end = interval_start, interval_end
        elif interval_start <= current_end:
            current_end = max(current_end, interval_end)
        else:
            total += (current_end - current_start).total_seconds()
            current_start, current_end = interval_start, interval_end
    if current_start is not None:
        total += (current_end - current_start).total_seconds()
    return total


def compare_tvg_id_pairs(candidate_groups, catalog, now, authorized_sources=()):
    """Return complete, non-overlapping cliques proven by schedules.

    Exact normalized schedule sequences are collapsed into mathematical
    equivalence classes before comparisons. Distinct sequences are compared
    only when their programme-title multisets could satisfy the comparator's
    minimum match count. That index is a safe superset filter: timing and
    subtitle checks remain exclusively in compare_schedules. Unknown pairs may
    use an already stored local XMLTV file, at most once per source. This never
    downloads or writes.
    """
    groups = [tuple(sorted(set(group))) for group in candidate_groups]
    groups = [group for group in groups if len(group) > 1]
    if not groups:
        return {}

    by_tvg = {key: row for key, row in catalog.items() if key}
    requested = {tvg_id for group in groups for tvg_id in group if tvg_id in by_tvg}
    if len(requested) < 2:
        return {}

    schedules, source_rows = _load_database_schedules(
        requested, by_tvg, now,
    )
    analysis = _analyze_schedule_candidates(groups, schedules, now)
    unresolved_tvg_ids = set()
    for (left_id, right_id), result in analysis["pair_results"].items():
        if result.result == UNKNOWN:
            unresolved_tvg_ids.update(analysis["members"][left_id])
            unresolved_tvg_ids.update(analysis["members"][right_id])

    file_check_ids = unresolved_tvg_ids | {
        tvg_id for tvg_id in requested
        if len(schedules.get(tvg_id, ())) < MIN_MATCHED_PROGRAMS
    }
    grants = set(authorized_sources or ())
    if grants:
        file_check_ids.update(
            tvg_id for tvg_id in requested
            if _source_grant_key(source_rows.get(by_tvg[tvg_id].get("epg_source_id"))) in grants
        )
    scanned_file_ids = set()
    file_schedules = {}
    declared_groups = ()
    database_differences = _expanded_different_pairs(analysis)
    if file_check_ids:
        local_result = _load_local_xmltv_schedules(
            file_check_ids, by_tvg, source_rows, now, grants,
        )
        file_schedules, scanned_file_ids = local_result[:2]
        if len(local_result) > 2:
            declared_groups = local_result[2]
        # A local XMLTV file may be the only available schedule evidence.
        # Index its schedules too, including pairs that had no database rows.
        evidence_schedules = dict(schedules)
        for tvg_id in scanned_file_ids:
            local_rows = file_schedules.get(tvg_id, ())
            if local_rows:
                # Preserve valid database evidence when a bounded or partial
                # local file has no rows for an ID; merge duplicate records
                # deterministically rather than replacing that evidence.
                combined = {}
                for row in (*schedules.get(tvg_id, ()), *local_rows):
                    key = (row.get("start_time"), row.get("end_time"),
                           row.get("title"), row.get("sub_title"))
                    combined[key] = row
                evidence_schedules[tvg_id] = list(combined.values())
        analysis = _analyze_schedule_candidates(groups, evidence_schedules, now)
        # A local file may fill absent or inconclusive database evidence, but
        # cannot erase a contradiction already demonstrated by current DB rows.
        _apply_database_contradictions(analysis, database_differences)

    proven_groups = []
    for group in groups:
        if any(tvg_id not in analysis["representative"] for tvg_id in group):
            continue
        representatives = sorted({analysis["representative"][tvg_id] for tvg_id in group})
        usable = {
            rep for rep in representatives
            if analysis["self_results"].get(
                rep, ScheduleComparison(UNKNOWN, "missing schedule"),
            ).result == EQUIVALENT
        }
        neighbors = {rep: set() for rep in usable}
        for (left, right), result in analysis["pair_results"].items():
            if left in usable and right in usable and result.result == EQUIVALENT:
                neighbors[left].add(right)
                neighbors[right].add(left)

        for clique in _maximal_cliques(usable, neighbors):
            members = set().union(*(analysis["members"][rep] for rep in clique))
            if len(members) > 1:
                proven_groups.append(frozenset(members))

    # Explicit declarations are admissible only as complete classes: every
    # member must exist in the active EPG catalog and be declared by the same
    # current XMLTV source. A material schedule contradiction always wins.
    contradictory = {
        pair for pair, result in analysis["pair_results"].items()
        if result.result == DIFFERENT
    }
    for group in declared_groups:
        relevant = tuple(tvg_id for tvg_id in group if tvg_id in analysis["representative"])
        if len(relevant) < 2 or not set(group).issubset(by_tvg):
            continue
        for index, left in enumerate(relevant):
            for right in relevant[index + 1:]:
                left_rep = analysis["representative"][left]
                right_rep = analysis["representative"][right]
                if left_rep == right_rep:
                    continue
                pair = tuple(sorted((left_rep, right_rep)))
                comparison = analysis["pair_results"].get(pair)
                if comparison is None or comparison.result == UNKNOWN:
                    comparison = compare_declared_schedule_coherence(
                        schedules.get(left, ()), schedules.get(right, ()), now,
                    )
                if comparison.result == UNKNOWN:
                    comparison = compare_declared_schedule_coherence(
                        file_schedules.get(left, ()), file_schedules.get(right, ()), now,
                    )
                if comparison.result == DIFFERENT:
                    contradictory.add(tuple(sorted((left, right))))
        if any(
            tuple(sorted((left, right))) in contradictory
            for index, left in enumerate(relevant)
            for right in relevant[index + 1:]
        ):
            continue
        proven_groups.append(frozenset(relevant))

    # Do not use transitive closure: if independently proven cliques overlap
    # without being identical or nested, leave their shared IDs unmerged.
    invalid = set()
    for i, left in enumerate(proven_groups):
        for right in proven_groups[i + 1:]:
            if left & right and not (left <= right or right <= left):
                invalid.update((left, right))
    selected = [group for group in proven_groups if group not in invalid]
    selected = [
        group for group in selected
        if not any(group < other for other in selected)
    ]
    mapping = {}
    for group in selected:
        identity = schedule_identity(group)
        for tvg_id in group:
            mapping[tvg_id] = identity
    return mapping


def _schedule_fingerprint(rows, now):
    """Canonical sequence over exactly the bounded data the comparator sees."""
    return tuple(_clean_schedule(
        rows, now - EVIDENCE_LOOKBACK, now + EVIDENCE_LOOKAHEAD,
    ))


def _schedule_candidate_pairs(groups, schedules, now=None):
    """Return a safe superset of class pairs the comparator could equate.

    Eight matched emissions necessarily imply at least eight shared title
    occurrences. Counting multiplicity (rather than distinct titles) is a
    necessary condition only; timestamps and subtitles are left to the actual
    comparator. Exact schedule copies are represented once.
    """
    now = now or datetime.now(timezone.utc)
    requested = {tvg_id for group in groups for tvg_id in group}
    fingerprint_by_id = {
        tvg_id: _schedule_fingerprint(schedules.get(tvg_id, ()), now)
        for tvg_id in requested
    }
    members_by_fingerprint = defaultdict(set)
    for tvg_id, fingerprint in fingerprint_by_id.items():
        members_by_fingerprint[fingerprint].add(tvg_id)
    representative = {
        tvg_id: min(members)
        for members in members_by_fingerprint.values()
        for tvg_id in members
    }
    pairs_by_group = set()
    for group in groups:
        reps = sorted({representative[tvg_id] for tvg_id in group})
        title_counts = {
            rep: Counter(row[2] for row in fingerprint_by_id[rep] if row[2])
            for rep in reps
        }
        postings = defaultdict(list)
        for rep, counts in title_counts.items():
            for title, count in counts.items():
                postings[title].append((rep, count))
        shared_occurrences = Counter()
        for title, owners in postings.items():
            for index, (left, left_count) in enumerate(owners):
                for right, right_count in owners[index + 1:]:
                    shared_occurrences[(left, right)] += min(left_count, right_count)
        pairs_by_group.update(
            pair for pair, count in shared_occurrences.items()
            if count >= MIN_MATCHED_PROGRAMS
        )
    return pairs_by_group


def _analyze_schedule_candidates(groups, schedules, now):
    requested = {tvg_id for group in groups for tvg_id in group}
    fingerprint_by_id = {
        tvg_id: _schedule_fingerprint(schedules.get(tvg_id, ()), now)
        for tvg_id in requested
    }
    members_by_fingerprint = defaultdict(set)
    for tvg_id, fingerprint in fingerprint_by_id.items():
        members_by_fingerprint[fingerprint].add(tvg_id)
    representative = {}
    members = {}
    representative_schedule = {}
    for fingerprint, tvg_ids in members_by_fingerprint.items():
        rep = min(tvg_ids)
        members[rep] = frozenset(tvg_ids)
        representative_schedule[rep] = schedules.get(rep, ())
        representative.update({tvg_id: rep for tvg_id in tvg_ids})

    representatives = sorted(members)
    self_results = {
        rep: compare_schedules(representative_schedule[rep], representative_schedule[rep], now)
        for rep in representatives
    }
    pairs = _schedule_candidate_pairs(groups, schedules, now)
    pair_results = {
        pair: compare_schedules(
            representative_schedule[pair[0]], representative_schedule[pair[1]], now,
        )
        for pair in pairs
    }
    return {
        "representative": representative,
        "members": members,
        "self_results": self_results,
        "pair_results": pair_results,
    }


def _expanded_different_pairs(analysis):
    return tuple(
        (analysis["members"][left], analysis["members"][right])
        for (left, right), result in analysis["pair_results"].items()
        if result.result == DIFFERENT
    )


def _apply_database_contradictions(analysis, database_differences):
    for rep, result in tuple(analysis["self_results"].items()):
        members = analysis["members"][rep]
        if any(
            bool(left & members) and bool(right & members)
            for left, right in database_differences
        ):
            analysis["self_results"][rep] = ScheduleComparison(
                DIFFERENT, "current database schedules already contradict",
            )
    for left, right in analysis["pair_results"]:
        if any(
            (left_members & analysis["members"][left]
             and right_members & analysis["members"][right])
            or (left_members & analysis["members"][right]
                and right_members & analysis["members"][left])
            for left_members, right_members in database_differences
        ):
            analysis["pair_results"][(left, right)] = ScheduleComparison(
                DIFFERENT, "current database schedules already contradict",
            )


def _maximal_cliques(vertices, neighbors):
    """Enumerate exact maximal cliques without inferring transitive identity."""
    output = []

    def visit(current, possible, excluded):
        if not possible and not excluded:
            output.append(frozenset(current))
            return
        pivot_pool = possible | excluded
        pivot = max(pivot_pool, key=lambda node: len(possible & neighbors[node])) if pivot_pool else None
        candidates = possible - (neighbors[pivot] if pivot is not None else set())
        for node in tuple(candidates):
            visit(
                current | {node},
                possible & neighbors[node],
                excluded & neighbors[node],
            )
            possible.remove(node)
            excluded.add(node)

    visit(set(), set(vertices), set())
    return tuple(output)


def _load_database_schedules(tvg_ids, catalog, now):
    from apps.epg.models import EPGSource, ProgramData

    low = now - EVIDENCE_LOOKBACK
    high = now + EVIDENCE_LOOKAHEAD
    epg_ids = {tvg_id: catalog[tvg_id]["id"] for tvg_id in tvg_ids}
    source_ids = {
        catalog[tvg_id].get("epg_source_id")
        for tvg_id in tvg_ids
        if catalog[tvg_id].get("epg_source_id") is not None
    }
    sources = {
        source.id: source
        for source in EPGSource.objects.filter(id__in=source_ids)
    }
    epg_to_tvg = {epg_id: tvg_id for tvg_id, epg_id in epg_ids.items()}
    schedules = {tvg_id: [] for tvg_id in tvg_ids}
    active_epgs = {
        epg_id for tvg_id, epg_id in epg_ids.items()
        if _source_database_evidence_is_current(
            sources.get(catalog[tvg_id].get("epg_source_id")), now,
        )
    }
    rows = ProgramData.objects.filter(
        epg_id__in=active_epgs,
        start_time__lt=high,
        end_time__gt=low,
    ).order_by("epg_id", "start_time", "end_time").values(
        "epg_id", "start_time", "end_time", "title", "sub_title",
    )
    for row in rows.iterator(chunk_size=1000):
        tvg_id = epg_to_tvg.get(row["epg_id"])
        if tvg_id and len(schedules[tvg_id]) < MAX_PROGRAMS_PER_TVG_ID:
            schedules[tvg_id].append(row)
    fresh_sources = {
        source.id: source
        for source in EPGSource.objects.filter(id__in=source_ids)
    }
    for tvg_id, epg_id in epg_ids.items():
        source_id = catalog[tvg_id].get("epg_source_id")
        before = sources.get(source_id)
        after = fresh_sources.get(source_id)
        if (
            before is None or after is None
            or (before.is_active, before.status, before.updated_at, before.source_type)
            != (after.is_active, after.status, after.updated_at, after.source_type)
            or not _source_database_evidence_is_current(after, now)
        ):
            schedules[tvg_id] = []
    sources = fresh_sources
    return schedules, sources


def _load_local_xmltv_schedules(tvg_ids, catalog, sources, now, authorized_sources=()):
    by_source = {}
    for tvg_id in tvg_ids:
        row = catalog.get(tvg_id)
        if not row or not row.get("epg_source_id"):
            continue
        source = sources.get(row["epg_source_id"])
        if (
            not source or source.source_type != "xmltv"
            or not _source_is_current_success(source, now)
        ):
            continue
        path = source.extracted_file_path or source.file_path
        if not path or not os.path.isfile(path):
            continue
        by_source.setdefault(source.id, {"source": source, "tvg_ids": set()})["tvg_ids"].add(tvg_id)

    result = {}
    scanned_ids = set()
    declared_groups = set()
    for item in by_source.values():
        source = item["source"]
        path = source.extracted_file_path or source.file_path
        try:
            before = _xmltv_source_signature(source, path)
            if before is None:
                continue
            parsed, declarations = read_xmltv_evidence(path, item["tvg_ids"], now)
            fresh_source = type(source).objects.filter(pk=source.pk).first()
            after = _xmltv_source_signature(fresh_source, path)
            if before != after:
                continue
            result.update(parsed)
            scanned_ids.update(item["tvg_ids"])
            if _source_grant_key(source) in set(authorized_sources or ()):
                declared_groups.update(
                    group for group in declarations
                if set(group).issubset(catalog)
                and all(
                    catalog[tvg_id].get("epg_source_id") == source.pk
                    for tvg_id in group
                )
                )
        except Exception:
            # Local feeds can be stale, truncated, corrupt, or in an unknown
            # format. They are evidence only when parsing finishes safely.
            continue
    return result, scanned_ids, tuple(sorted(declared_groups))


def _source_grant_key(source):
    """Stable persisted grant: database ID plus a digest of source origin."""
    if (
        source is None or source.source_type != "xmltv"
        or not isinstance(source.url, str) or not source.url.strip()
    ):
        return None
    origin = f"{source.source_type}\0{source.url.strip()}".encode("utf-8")
    return source.pk, hashlib.sha256(origin).hexdigest()


def _source_is_current_success(source, now):
    if source is None or not source.is_active or source.status != "success":
        return False
    updated_at = source.updated_at
    if updated_at is None:
        return False
    age = now - updated_at
    return timedelta(0) <= age <= timedelta(days=3)


def _source_database_evidence_is_current(source, now):
    if not _source_is_current_success(source, now):
        return False
    if source.source_type != "xmltv":
        return True
    path = source.extracted_file_path or source.file_path
    if not path:
        return True
    try:
        file_mtime = datetime.fromtimestamp(os.stat(path).st_mtime, tz=timezone.utc)
    except OSError:
        return True
    # An on-disk guide changed after Dispatcharr's last successful parse. The
    # database may now represent an older schedule, so it cannot prove a merge.
    return file_mtime <= source.updated_at + MAX_XMLTV_FILE_FUTURE_SKEW


def _xmltv_source_signature(source, path):
    if (
        source is None or source.source_type != "xmltv"
        or not source.is_active or source.status != "success"
        or source.updated_at is None
        or (source.extracted_file_path or source.file_path) != path
    ):
        return None
    try:
        stat = os.stat(path)
    except OSError:
        return None
    if not os.path.isfile(path):
        return None
    file_mtime = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc)
    if file_mtime > source.updated_at + MAX_XMLTV_FILE_FUTURE_SKEW:
        # The bytes may be from an in-progress/newer refresh not reflected by
        # the source's last-successful metadata yet.
        return None
    return (
        source.pk, source.source_type, source.is_active, source.status,
        source.updated_at, _source_grant_key(source), path,
        stat.st_size, stat.st_mtime_ns,
    )


class _BoundedReader:
    def __init__(self, stream, byte_limit, deadline):
        self.stream = stream
        self.byte_limit = byte_limit
        self.bytes_read = 0
        self.deadline = deadline

    def read(self, size=-1):
        if time.monotonic() > self.deadline:
            raise TimeoutError("XMLTV schedule scan time limit exceeded")
        remaining = self.byte_limit - self.bytes_read
        if remaining < 0:
            raise ValueError("XMLTV uncompressed size limit exceeded")
        if size < 0 or size > remaining + 1:
            size = remaining + 1
        size = min(size, 64 * 1024)
        chunk = self.stream.read(size)
        self.bytes_read += len(chunk)
        if time.monotonic() > self.deadline:
            raise TimeoutError("XMLTV schedule scan time limit exceeded")
        if self.bytes_read > self.byte_limit:
            raise ValueError("XMLTV uncompressed size limit exceeded")
        return chunk


class _PrefixReader:
    def __init__(self, prefix, stream):
        self.prefix = io.BytesIO(prefix)
        self.stream = stream

    def read(self, size=-1):
        prefix = self.prefix.read(size)
        if size < 0:
            return prefix + self.stream.read()
        if len(prefix) == size:
            return prefix
        return prefix + self.stream.read(size - len(prefix))


def read_xmltv_schedules(path, tvg_ids, now):
    """Compatibility wrapper returning only bounded programme schedules."""
    schedules, _declarations = read_xmltv_evidence(path, tvg_ids, now)
    return schedules


def read_xmltv_evidence(path, tvg_ids, now):
    """Read relevant schedules and corroborated generator declarations."""
    from lxml import etree
    from apps.epg.tasks import _HTML_ENTITY_DOCTYPE, parse_xmltv_time

    path = os.fspath(path)
    if not os.path.isfile(path) or os.path.getsize(path) <= 0:
        raise ValueError("XMLTV file is unavailable")
    if len(tvg_ids) > MAX_TVG_IDS_PER_XMLTV_SOURCE:
        raise ValueError("too many candidate TVG IDs for one XMLTV source")
    low = now - EVIDENCE_LOOKBACK
    high = now + EVIDENCE_LOOKAHEAD
    schedule = {tvg_id: [] for tvg_id in tvg_ids}
    declarations_by_channel = {}
    channel_ids = set()
    raw_ids_by_normalized = defaultdict(set)
    deadline = time.monotonic() + MAX_XMLTV_SECONDS
    programmes_scanned = 0
    relevant_rows = 0

    with _open_existing_xmltv(path) as raw:
        if time.monotonic() > deadline:
            raise TimeoutError("XMLTV schedule scan time limit exceeded")
        bounded = _BoundedReader(raw, MAX_XMLTV_BYTES, deadline)
        prefix = bounded.read(512)
        if b"<!DOCTYPE" not in prefix.upper():
            prefix = _insert_doctype(prefix, bounded, _HTML_ENTITY_DOCTYPE)
            stream = _PrefixReader(prefix, bounded)
        else:
            stream = _PrefixReader(prefix, bounded)
        parser = etree.iterparse(
            stream,
            events=("end",),
            tag=("channel", "programme"),
            recover=False,
            resolve_entities="internal",
            no_network=True,
            huge_tree=False,
        )
        for _event, element in parser:
            if time.monotonic() > deadline:
                raise TimeoutError("XMLTV schedule scan time limit exceeded")
            if element.tag == "channel":
                channel_id = (element.get("id") or "").strip()
                if channel_id:
                    normalized_channel_id = _normalize_declared_tvg_id(channel_id)
                    channel_ids.add(normalized_channel_id)
                    raw_ids_by_normalized[normalized_channel_id].add(channel_id)
                    found = []
                    for child in element:
                        if not isinstance(child, etree._Comment):
                            continue
                        text = child.text or ""
                        if not text.startswith(EQUIVALENCE_COMMENT_PREFIX):
                            continue
                        payload = text[len(EQUIVALENCE_COMMENT_PREFIX):]
                        if len(payload) > MAX_DECLARED_EQUIVALENCE_PAYLOAD_CHARS:
                            found = []
                            break
                        try:
                            raw_ids = json.loads(bytes.fromhex(payload).decode("utf-8"))
                        except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
                            found = []
                            break
                        if (
                            not isinstance(raw_ids, list)
                            or len(raw_ids) < 2
                            or len(raw_ids) > MAX_DECLARED_EQUIVALENCE_IDS
                            or any(not isinstance(value, str) or not _normalize_declared_tvg_id(value)
                                   for value in raw_ids)
                        ):
                            found = []
                            break
                        normalized = tuple(sorted(set(
                            _normalize_declared_tvg_id(value) for value in raw_ids
                        )))
                        if (
                            len(normalized) != len(raw_ids)
                            or normalized_channel_id not in normalized
                        ):
                            found = []
                            break
                        found.append(normalized)
                    if len(set(found)) == 1:
                        declarations_by_channel[normalized_channel_id] = found[0]
                element.clear()
                parent = element.getparent()
                if parent is not None:
                    while element.getprevious() is not None:
                        del parent[0]
                continue
            programmes_scanned += 1
            if programmes_scanned > MAX_XMLTV_PROGRAMMES_SCANNED:
                raise ValueError("XMLTV programme row limit exceeded")
            channel_id = _normalize_declared_tvg_id(element.get("channel") or "")
            if channel_id in schedule and len(schedule[channel_id]) < MAX_PROGRAMS_PER_TVG_ID:
                start_time = parse_xmltv_time(element.get("start"))
                end_time = parse_xmltv_time(element.get("stop"))
                title_element = element.find("title")
                title = " ".join(title_element.itertext()).strip() if title_element is not None else ""
                subtitle_element = element.find("sub-title")
                sub_title = (
                    " ".join(subtitle_element.itertext()).strip()
                    if subtitle_element is not None else ""
                )
                if (
                    start_time is not None and end_time is not None
                    and start_time < high and end_time > low
                ):
                    if relevant_rows >= MAX_XMLTV_ROWS_PER_SOURCE:
                        raise ValueError("XMLTV relevant programme row limit exceeded")
                    schedule[channel_id].append({
                        "start_time": start_time,
                        "end_time": end_time,
                        "title": title,
                        "sub_title": sub_title,
                    })
                    relevant_rows += 1
            element.clear()
            parent = element.getparent()
            if parent is not None:
                while element.getprevious() is not None:
                    del parent[0]
    verified = {
        group for channel_id, group in declarations_by_channel.items()
        if len(raw_ids_by_normalized.get(channel_id, ())) == 1
        if set(group).issubset(channel_ids)
        and all(len(raw_ids_by_normalized.get(member, ())) == 1 for member in group)
        and all(declarations_by_channel.get(member) == group for member in group)
    }
    for ambiguous_id in (
        key for key, raw_ids in raw_ids_by_normalized.items() if len(raw_ids) > 1
    ):
        schedule.pop(ambiguous_id, None)
    return {key: value for key, value in schedule.items() if value}, tuple(sorted(verified))


def _insert_doctype(prefix, bounded, doctype):
    data = prefix + bounded.read(512 - len(prefix))
    xml_pos = data.find(b"<?xml")
    if xml_pos >= 0:
        decl_end = data.find(b"?>", xml_pos)
        if decl_end >= 0:
            return data[:decl_end + 2] + b"\n" + doctype + data[decl_end + 2:]
    return doctype + data


class _ExistingXmltvContext:
    def __init__(self, path):
        self.path = path
        self.stack = None
        self.stream = None

    def __enter__(self):
        path = Path(self.path)
        if os.path.getsize(path) > MAX_XMLTV_BYTES:
            raise ValueError("XMLTV file exceeds size limit")
        with open(path, "rb") as probe:
            magic = probe.read(6)
        if magic.startswith(b"\x1f\x8b") or path.suffix.lower() == ".gz":
            self.stream = gzip.open(path, "rb")
        elif magic.startswith(b"\xfd7zXZ\x00") or path.suffix.lower() == ".xz":
            self.stream = lzma.open(path, "rb")
        elif magic.startswith(b"PK") or path.suffix.lower() == ".zip":
            _validate_zip_directory(path)
            archive = zipfile.ZipFile(path)
            members = [item for item in archive.infolist() if not item.is_dir()]
            if len(members) > MAX_XMLTV_ZIP_MEMBERS:
                archive.close()
                raise ValueError("XMLTV archive has too many members")
            xml_members = [item for item in members if item.filename.lower().endswith((".xml", ".xmltv"))]
            if len(xml_members) != 1 or xml_members[0].file_size > MAX_XMLTV_BYTES:
                archive.close()
                raise ValueError("XMLTV archive must contain one bounded XML file")
            self.stack = archive
            self.stream = archive.open(xml_members[0], "r")
        else:
            if os.path.getsize(path) > MAX_XMLTV_BYTES:
                raise ValueError("XMLTV file exceeds size limit")
            self.stream = open(path, "rb")
        return self

    def read(self, size=-1):
        return self.stream.read(size)

    def __exit__(self, *_exc):
        if self.stream is not None:
            self.stream.close()
        if self.stack is not None:
            self.stack.close()


def _open_existing_xmltv(path):
    return _ExistingXmltvContext(path)


def _validate_zip_directory(path):
    """Bound ZIP central-directory parsing before zipfile allocates ZipInfo rows."""
    size = os.path.getsize(path)
    tail_size = min(size, 22 + 65_535)
    with open(path, "rb") as archive:
        archive.seek(size - tail_size)
        tail = archive.read(tail_size)
    marker = tail.rfind(b"PK\x05\x06")
    if marker < 0 or len(tail) - marker < 22:
        raise ValueError("XMLTV ZIP end-of-central-directory record is missing")
    (_signature, disk, directory_disk, entries_disk, entries_total,
     directory_size, directory_offset, comment_size) = struct.unpack_from(
        "<4s4H2LH", tail, marker,
    )
    if (
        disk != 0 or directory_disk != 0 or entries_disk != entries_total
        or entries_total == 0xFFFF or directory_size == 0xFFFFFFFF
        or directory_offset == 0xFFFFFFFF
        or len(tail) - marker != 22 + comment_size
    ):
        raise ValueError("XMLTV ZIP64, multi-disk, or malformed archives are unsupported")
    if entries_total > MAX_XMLTV_ZIP_MEMBERS:
        raise ValueError("XMLTV archive has too many members")
    if directory_size > MAX_XMLTV_ZIP_DIRECTORY_BYTES:
        raise ValueError("XMLTV ZIP directory exceeds size limit")
