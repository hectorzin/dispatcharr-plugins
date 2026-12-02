"""Shared, deterministic EPG identity resolution for planning and writes."""


def resolve_epg_evidence(*, assigned=None, tvg=(), name=(), streams=()):
    """Return (identity, state) from evidence ranked by authority.

    State is ``known``, ``unknown`` or ``conflict``. An assigned EPG remains
    the identity, while contradictory lower-ranked evidence is surfaced as a
    conflict so callers can protect an existing channel from destructive work.
    Without an assignment, TVG evidence outranks name evidence; channel stream
    evidence is combined with TVG evidence and is never resolved by voting.
    """
    tvg = {item for item in tvg if item is not None}
    name = {item for item in name if item is not None}
    streams = {item for item in streams if item is not None}
    if assigned is not None:
        # Assignment outranks textual and raw-ID hints. Linked stream evidence
        # remains a safety signal for protecting inconsistent existing channels.
        contradiction = any(item != assigned for item in streams)
        return assigned, "conflict" if contradiction else "known"
    if tvg:
        evidence = tvg | streams
    elif streams:
        evidence = streams
    else:
        evidence = name
    if len(evidence) > 1:
        return None, "conflict"
    if evidence:
        return next(iter(evidence)), "known"
    return None, "unknown"


def catalog_row_identities(catalog):
    """Build identities without silently merging casefold-colliding TVG IDs."""
    normalized_rows = {}
    for row in catalog:
        value = row.get("tvg_id")
        normalized = value.strip().casefold() if isinstance(value, str) else ""
        if normalized:
            normalized_rows.setdefault(normalized, []).append(row)
    output = {}
    for row in catalog:
        value = row.get("tvg_id")
        normalized = value.strip().casefold() if isinstance(value, str) else ""
        if not normalized:
            output[row["id"]] = ("id", row["id"])
        elif len(normalized_rows[normalized]) > 1:
            output[row["id"]] = ("id", row["id"])
        else:
            output[row["id"]] = ("tvg_id", normalized)
    return output


def catalog_name_identity_index(catalog, identities):
    """Index primary and alternate names without erasing identity collisions.

    ``identities`` must contain the already resolved AutoMap identity for each
    catalog row. Names with one resulting identity get a stable representative
    row; names that still point at multiple identities are explicitly marked
    ambiguous. Host name indexes are intentionally not used as identity proof.
    """
    candidates = {}
    for row in catalog:
        identity = identities.get(row.get("id"))
        if identity is None:
            continue
        names = (row.get("name"), *(row.get("alternative_names") or ()))
        rank = (
            -int(row.get("epg_source_priority") or 0),
            int(row.get("epg_source_id") or 0),
            int(row.get("id") or 0),
        )
        for value in names:
            if not isinstance(value, str) or not value.strip():
                continue
            key = value.strip().casefold()
            rows_by_identity = candidates.setdefault(key, {})
            current = rows_by_identity.get(identity)
            if current is None or rank < current[0]:
                rows_by_identity[identity] = (rank, row)

    name_ids = {}
    ambiguous_names = set()
    name_identities = {}
    for key, rows_by_identity in candidates.items():
        name_identities[key] = frozenset(rows_by_identity)
        if len(rows_by_identity) != 1:
            name_ids[key] = None
            ambiguous_names.add(key)
            continue
        representative = next(iter(rows_by_identity.values()))[1]
        name_ids[key] = representative["id"]
    return name_ids, frozenset(ambiguous_names), name_identities
