"""The planner: a pure function from Config, Snapshot, MappingState and the
current time to a Plan of channel actions. No Django imports.

The Snapshot is everything the run reads from Dispatcharr, taken once. The
Plan is everything the run would change, plus the Mapping state after the run
(new channels' uuids are added by apply, since the database assigns them).
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import timezone as dt_timezone

from .events import build_event_entries
from .epg_equivalence import is_schedule_identity
from .names import (
    Entry, build_channel_entries, clean_display_name, normalize_key,
    normalize_name_only_key,
    order_streams,
)


@dataclass(frozen=True)
class ChannelInfo:
    id: int
    uuid: str
    name: str
    number: float
    group_id: int | None = None
    tvg_id: str | None = None
    epg_data_id: int | None = None
    epg_identity: object | None = None
    epg_tvg_identity: object | None = None
    epg_conflict: bool = False


@dataclass(frozen=True)
class Snapshot:
    streams: dict = field(default_factory=dict)  # (account|None, group) -> (StreamInfo, ...)
    group_ids: dict = field(default_factory=dict)  # channel group name -> id
    auto_sync_clashes: frozenset = frozenset()  # (account|None, group) with built-in automapper on
    channels: dict = field(default_factory=dict)  # channel id -> ChannelInfo, every channel
    links: dict = field(default_factory=dict)  # channel id -> (stream id, ...) in order
    epg_ids: dict = field(default_factory=dict)  # tvg_id -> EPGData id
    epg_name_ids: dict = field(default_factory=dict)  # exact display name -> EPGData id or None if ambiguous
    ambiguous_epg_names: frozenset = frozenset()
    fusion_blockers: dict = field(default_factory=dict)  # channel id -> safety reason(s)
    profile_memberships: dict = field(default_factory=dict)  # channel id -> {profile id: enabled}
    stale_stream_ids: frozenset = frozenset()  # confirmed stale stream rows


@dataclass(frozen=True)
class CreateGroup:
    name: str


@dataclass(frozen=True)
class CreateChannel:
    pool_id: str
    key: str
    number: float
    name: str
    group_name: str
    tvg_id: str | None
    epg_id: int | None
    logo_url: str | None
    stream_ids: tuple


@dataclass(frozen=True)
class UpdateChannel:
    channel_id: int
    name: str  # after the update
    number: float  # after the update
    fields: dict  # changed model fields: name, channel_number, tvg_id, epg_data (id)
    stream_ids: tuple  # wanted links, in order
    stream_changes: int  # link ops apply will make
    group_id: int | None = None
    expected_group_id: int | None = None
    epg_identity: object | None = None
    owner_pool_ids: tuple = ()
    allowed_group_ids: tuple = ()
    normalized_name_key: str | None = None


@dataclass(frozen=True)
class DeleteChannel:
    channel_id: int
    name: str
    number: float
    reason: str


@dataclass(frozen=True)
class MergeChannels:
    pool_id: str
    entry_key: str
    epg_identity: object
    survivor_id: int
    survivor_uuid: str
    survivor_number: float
    redundant_id: int
    redundant_uuid: str
    redundant_number: float
    group_id: int
    stream_ids: tuple
    owner_pool_ids: tuple = ()
    survivor_number_after: float | None = None
    allowed_group_ids: tuple = ()
    survivor_expected_group_id: int | None = None
    redundant_expected_group_id: int | None = None


@dataclass(frozen=True)
class Plan:
    actions: tuple
    state: object  # MappingState after the run, minus created channels' uuids
    warnings: tuple
    summary: tuple  # one line per pool

    @property
    def created(self):
        return sum(1 for a in self.actions if isinstance(a, CreateChannel))

    @property
    def updated(self):
        return sum(1 for a in self.actions if isinstance(a, UpdateChannel))

    @property
    def renumbered(self):
        return sum(
            1 for a in self.actions
            if isinstance(a, UpdateChannel) and "channel_number" in a.fields
        )

    @property
    def deleted(self):
        return sum(1 for a in self.actions if isinstance(a, (DeleteChannel, MergeChannels)))


def describe(action):
    """One log line per action, without the 'would ' prefix."""
    if isinstance(action, CreateGroup):
        return f"create channel group '{action.name}'"
    if isinstance(action, UpdateChannel):
        return (
            f"update '{action.name}' (#{action.number:g}): "
            f"{'+'.join(action.fields) or 'streams'} "
            f"({len(action.stream_ids)} stream(s))"
        )
    if isinstance(action, CreateChannel):
        return (
            f"create '{action.name}' at #{action.number:g} "
            f"with {len(action.stream_ids)} stream(s) in group '{action.group_name}'"
        )
    if isinstance(action, MergeChannels):
        return (
            f"merge channel #{_format_number(action.redundant_number)} (id {action.redundant_id}) "
            f"into #{_format_number(action.survivor_number)} (id {action.survivor_id}); "
            f"EPG identity {action.epg_identity!r}; streams {action.stream_ids}"
        )
    return f"delete '{action.name}' (#{action.number:g}), {action.reason}"


def headline(plan, dry_run):
    return (
        f"{'DRY RUN - ' if dry_run else ''}{plan.created} created, "
        f"{plan.updated} updated, {plan.renumbered} renumbered, {plan.deleted} deleted"
        + (f", {len(plan.warnings)} warning(s) (see logs)" if plan.warnings else "")
    )


class _Pool:
    def __init__(self, rule, target_name):
        self.rule = rule
        self.target_name = target_name
        self.entries = {}  # key -> Entry: active, stale and deferred
        self.active = []  # keys in numbering order
        self.stale = []
        self.deferred = []
        self.channels = {}  # key -> claimed ChannelInfo or None
        self.blocked_keys = set()  # entries that must not create around a protected channel
        self.numbers = {}  # key -> number assigned by a repack
        self.claimed_channel_ids = set()

    @property
    def pool_id(self):
        return self.rule.pool_id

    @property
    def is_event(self):
        return self.rule.kind == "event"


def plan(config, snapshot, state, now_local):
    """Decide every change one run would make. `now_local` is an aware
    datetime in server-local time."""
    ownership_state = state
    now = now_local.astimezone(dt_timezone.utc)
    today = now_local.date()
    warnings = []
    pools = _pool_streams(config, snapshot, warnings)
    _build_entries(pools, config, now_local, warnings)
    if config.grouping_mode == "epg_identity_name" and config.allow_cross_group_merging:
        _consolidate_epg_entries_across_rules(pools, config)
    _claim_channels(pools, config, snapshot, state, warnings)
    fusions, protected_ids, write_blocked_ids = _plan_fusions(
        pools, config, snapshot, state, warnings
    )
    state = _reassign_fusion_state(state, fusions)
    state, deletions = _plan_deletions(
        pools, config, snapshot, state, now, warnings, protected_ids
    )
    repack = bool(config.event_rules) and state.repack_due(today)
    creates = _assign_numbers(pools, snapshot, deletions, repack, warnings)
    pool_by_id = {pool.pool_id: pool for pool in pools}
    fusions = [
        replace(
            fusion,
            survivor_number_after=pool_by_id[fusion.pool_id].numbers.get(
                fusion.entry_key, fusion.survivor_number_after,
            ),
        )
        for fusion in fusions
    ]
    fusion_survivor_ids = {action.survivor_id for action in fusions}
    write_blocked_ids = write_blocked_ids | {action.redundant_id for action in fusions}
    actions, state, summary = _plan_actions(
        pools, snapshot, state, creates, deletions, fusion_survivor_ids,
        write_blocked_ids, ownership_state,
        allow_name_rehome=(config.grouping_mode == "epg_identity_name"
                           and config.allow_cross_group_merging),
    )
    actions.extend(fusions)
    if repack:
        state = state.mark_repacked(today)
    return Plan(
        actions=tuple(actions), state=state, warnings=tuple(warnings), summary=tuple(summary)
    )


def _pool_streams(config, snapshot, warnings):
    pools = []
    for rule in config.rules + config.event_rules:
        streams = []
        target_name = rule.target
        for account, group_name in rule.groups:
            if group_name not in snapshot.group_ids:
                warnings.append(f"group '{group_name}' not found, skipped")
                continue
            if target_name is None:
                target_name = group_name
            if (account, group_name) in snapshot.auto_sync_clashes:
                warnings.append(
                    f"group '{group_name}' still has the built-in automapper "
                    f"(auto channel sync) enabled - disable it to stop the two fighting"
                )
            streams.extend(snapshot.streams.get((account, group_name), ()))
        if target_name is None:  # no source group found
            continue
        pool = _Pool(rule, target_name)
        pool.streams = streams
        pools.append(pool)
    return pools


def _build_entries(pools, config, now_local, warnings):
    for pool in pools:
        if pool.is_event:
            continue
        entries = build_channel_entries(pool.streams, config)
        pool.entries = {e.key: e for e in entries}
        pool.active = [e.key for e in entries]
        for entry in entries:
            if entry.epg_conflict:
                identities = sorted(
                    {repr(stream.epg_identity) for stream in entry.streams if stream.epg_identity}
                )
                warnings.append(
                    f"'{entry.name}': multiple stream EPG identities are not proven equivalent {identities}; "
                    "keeping the normalized-name group intact and preserving its existing EPG settings"
                )
        if not entries:
            warnings.append(
                f"{pool.rule.where}: no current streams, "
                f"skipping (orphan grace timers still advance)"
            )
    event_pools = [p for p in pools if p.is_event]
    results = build_event_entries([p.streams for p in event_pools], config, now_local)
    for pool, result in zip(event_pools, results):
        pool.entries = {e.key: e for e in result.active + result.stale + result.deferred}
        pool.active = [e.key for e in result.active]
        pool.stale = [e.key for e in result.stale]
        pool.deferred = [e.key for e in result.deferred]
        if not pool.entries:
            warnings.append(
                f"{pool.rule.where}: no current streams, "
                f"skipping (nothing deleted this run)"
            )
    for pool in pools:
        del pool.streams


def _consolidate_epg_entries_across_rules(pools, config):
    """Route proven identities and safe normalized names to their first rule.

    Conflicting or ambiguous entries remain local to their original pool.
    Rule list order is retained by _pool_streams and is the sole priority
    signal used here. Stream failover ordering continues to use order_streams.
    """
    identity_groups = defaultdict(list)
    name_groups = defaultdict(list)
    identity_by_entry = {}
    identities_by_name = defaultdict(set)
    pool_order = {pool.pool_id: index for index, pool in enumerate(pools)}
    for pool in pools:
        if pool.is_event:
            continue
        for key in tuple(pool.active):
            entry = pool.entries[key]
            if entry.epg_conflict:
                continue
            entry_ref = (pool, key, entry)
            identity_by_entry[(pool.pool_id, key)] = entry.epg_identity
            if entry.epg_identity:
                identity_groups[entry.epg_identity].append(entry_ref)
            for name in entry.name_keys:
                name_groups[name].append(entry_ref)
                if entry.epg_identity:
                    identities_by_name[name].add(entry.epg_identity)

    # First collapse equal proven identities. Name merging is then limited to
    # entries whose identities are either absent or this one identity.
    candidates = []
    for identity, contributors in identity_groups.items():
        unique = list(dict.fromkeys((pool.pool_id, key) for pool, key, _ in contributors))
        if len(unique) > 1:
            candidates.append((contributors, identity))
    epg_candidates = list(candidates)
    # Collapse identity-equal entries first, then make the resulting entry
    # available to a safe name group. This lets a name-only stream join an
    # already equivalent EPG pair without creating an identity bridge.
    consumed = set()
    for contributors, identity in epg_candidates:
        refs = list(dict.fromkeys((pool.pool_id, key) for pool, key, _ in contributors))
        if len(refs) < 2:
            continue
        identities = {identity_by_entry[ref] for ref in refs if identity_by_entry[ref]}
        if len(identities) > 1:
            continue
        if any(ref in consumed for ref in refs):
            continue
        identity = next(iter(identities), identity)
        winner, winner_key, _entry = contributors[0]
        entries = [entry for _pool, _key, entry in contributors]
        streams = order_streams(
            tuple(stream for entry in entries for stream in entry.streams),
            config.cap_rank,
            config.diversify_failover_sources,
        )
        names = tuple(dict.fromkeys(
            name for entry in entries for name in entry.name_keys
        ))
        merged = Entry(
            key=winner_key,
            name=entries[0].name,
            name_keys=names,
            streams=streams,
            epg_identity=identity,
        )
        winner.entries[winner_key] = merged
        for pool, key, _entry in contributors:
            consumed.add((pool.pool_id, key))
            if pool is not winner or key != winner_key:
                pool.active.remove(key)
                pool.entries.pop(key, None)
        if identity:
            for name in merged.name_keys:
                name_groups[name] = [item for item in name_groups[name]
                                     if (item[0].pool_id, item[1]) not in refs]
                name_groups[name].append((winner, winner_key, merged))
            identity_by_entry[(winner.pool_id, winner_key)] = identity

    if config.allow_cross_group_merging:
        for contributors in name_groups.values():
            contributors = [
                item for item in contributors
                if (item[0].pool_id, item[1]) not in consumed or item[2].epg_identity
            ]
            refs = list(dict.fromkeys((pool.pool_id, key) for pool, key, _ in contributors))
            if len(refs) < 2:
                continue
            identities = {
                identity_by_entry.get(ref)
                for ref in refs if identity_by_entry.get(ref)
            }
            global_identities = set().union(*(
                identities_by_name[name]
                for _pool, _key, entry in contributors
                for name in entry.name_keys
            ))
            if len(identities) > 1 or len(global_identities) > 1:
                continue
            contributors.sort(key=lambda item: (pool_order[item[0].pool_id], item[1]))
            winner, winner_key, _entry = contributors[0]
            entries = [entry for _pool, _key, entry in contributors]
            identity = next(iter(identities), None)
            merged = Entry(
                key=winner_key,
                name=entries[0].name,
                name_keys=tuple(dict.fromkeys(name for entry in entries for name in entry.name_keys)),
                streams=order_streams(
                    tuple(stream for entry in entries for stream in entry.streams),
                    config.cap_rank,
                    config.diversify_failover_sources,
                ),
                epg_identity=identity,
            )
            winner.entries[winner_key] = merged
            for pool, key, _entry in contributors:
                consumed.add((pool.pool_id, key))
                if pool is not winner or key != winner_key:
                    pool.active.remove(key)
                    pool.entries.pop(key, None)
            # The same EPG survivor can occur under several distinct names.
            # Refresh all aliases now so a later name pass sees the accumulated
            # streams and does not overwrite this merge with a stale Entry.
            merged_ref = (winner, winner_key, merged)
            for name, aliases in name_groups.items():
                refreshed = []
                seen = set()
                for alias_pool, alias_key, alias_entry in aliases:
                    ref = (alias_pool.pool_id, alias_key)
                    if ref == (winner.pool_id, winner_key):
                        alias_pool, alias_key, alias_entry = merged_ref
                    marker = (alias_pool.pool_id, alias_key)
                    if marker in seen:
                        continue
                    seen.add(marker)
                    refreshed.append((alias_pool, alias_key, alias_entry))
                name_groups[name] = refreshed

def _claim_channels(pools, config, snapshot, state, warnings):
    """Match entries to existing channels so each channel is claimed once:
    by a shared stream link, then by remembered uuid, then by name within
    the target group."""
    channels_by_stream = {}
    for channel_id, stream_ids in snapshot.links.items():
        for stream_id in stream_ids:
            channels_by_stream.setdefault(stream_id, []).append(channel_id)
    channel_by_uuid = {c.uuid: c for c in snapshot.channels.values()}
    claimed = set()
    principal_stream_sets = []
    reused_owned_channels = {}
    pools_by_owned_uuid = defaultdict(set)
    for pool_id, owned in state.pools.items():
        for uuid, _missing in owned.values():
            if uuid:
                pools_by_owned_uuid[uuid].add(pool_id)
    all_owned_uuids = {
        uuid for pool in state.pools.values()
        for uuid, _missing in pool.values() if uuid
    }
    for pool in pools:
        target_id = snapshot.group_ids.get(pool.target_name)
        pool_owned_uuids = {
            uuid for uuid, _missing in state.pools.get(pool.pool_id, {}).values()
            if uuid
        }
        by_name = None  # lazy: target group channels by (normalized) name
        for key in pool.active + pool.stale:
            entry = pool.entries[key]
            channel = None
            linked = []
            for stream in entry.streams:
                for channel_id in channels_by_stream.get(stream.id, ()):
                    linked_channel = snapshot.channels[channel_id]
                    if (
                        channel_id not in claimed
                        or (
                            config.grouping_mode == "epg_identity_name"
                            and linked_channel.uuid in all_owned_uuids
                        )
                    ):
                        linked.append(linked_channel)
            if linked and config.grouping_mode == "epg_identity_name" and not config.allow_cross_group_merging:
                cross_group_survivors = [
                    c for c in linked
                    if len(pools_by_owned_uuid.get(c.uuid, ())) > 1
                ]
                if cross_group_survivors:
                    # A survivor already owned by multiple mapping rules
                    # represents a prior cross-group merge. Leave its links,
                    # group and number untouched while cross-group merging is
                    # disabled; otherwise each rule would rewrite its streams.
                    pool.active.remove(key)
                    pool.claimed_channel_ids.update(c.id for c in cross_group_survivors)
                    continue
                # A previous cross-group fusion may leave links from this
                # rule on a survivor in another target group. Claim that same
                # channel as an existing mapping so disabling the option does
                # not recreate a duplicate or detach its streams.
                pool.claimed_channel_ids.update(
                    c.id for c in linked if c.uuid in all_owned_uuids
                )
            elif linked and config.grouping_mode == "epg_identity_name" and config.allow_cross_group_merging:
                # The consolidated entry owns each linked source channel for
                # this run; preserve its ownership until fusion is planned.
                pool.claimed_channel_ids.update(c.id for c in linked)
            if linked and config.grouping_mode == "epg_identity_name" and not config.allow_cross_group_merging:
                # If this rule already owns the linked survivor, it represents
                # a prior cross-group consolidation. Preserve the alias below
                # without planning a second update for the same channel.
                owned_linked = [c for c in linked if c.uuid in all_owned_uuids]
                if owned_linked and any(
                    c.id in reused_owned_channels
                    and reused_owned_channels[c.id] != pool.pool_id
                    for c in owned_linked
                ):
                    pool.active.remove(key)
                    pool.claimed_channel_ids.update(c.id for c in owned_linked)
                    continue
            if linked:
                reusable = [
                    c for c in linked
                    if c.id in reused_owned_channels
                    and reused_owned_channels[c.id] != pool.pool_id
                    and c.uuid in all_owned_uuids
                    and not config.allow_cross_group_merging
                ]
                target_matches = [c for c in linked if c.group_id == target_id]
                if reusable:
                    channel = min(reusable, key=lambda c: (c.number is None, c.number or 0, c.id))
                else:
                    channel = min(
                        target_matches or linked,
                        key=lambda c: (c.number is None, c.number or 0, c.id),
                    )
            if channel is None:
                channel = channel_by_uuid.get(state.uuid_for(pool.pool_id, key))
                if channel is not None and channel.id in claimed:
                    channel = None
            if channel is None and target_id is not None:
                if by_name is None:
                    by_name = {}
                    for c in sorted(snapshot.channels.values(), key=lambda c: c.id):
                        if c.group_id != target_id:
                            continue
                        name = (
                            c.name if pool.is_event
                            else normalize_name_only_key(clean_display_name(c.name, config.token_re))
                            if config.grouping_mode == "epg_identity_name"
                            else normalize_key(clean_display_name(c.name, config.token_re))
                        )
                        by_name.setdefault(name, []).append(c)
                        if not pool.is_event and config.grouping_mode == "epg_identity_name":
                            legacy_key = _legacy_epg_full_name_key(c.name, config)
                            if legacy_key and legacy_key != name:
                                by_name.setdefault(legacy_key, []).append(c)
                channel = next(
                    (
                        c
                        for name in entry.name_keys
                        for c in by_name.get(name, [])
                        if c.id not in claimed
                    ),
                    None,
                )
            if (
                channel is not None
                and config.grouping_mode == "epg_identity_name"
                and config.allow_cross_group_merging
            ):
                redundant_ids = _redundant_subset_channels(
                    channel, entry, pools, snapshot, channels_by_stream,
                )
                linked = [c for c in linked if c.id not in redundant_ids]
            if (
                channel is None
                and config.grouping_mode == "epg_identity_name"
                and config.allow_cross_group_merging
            ):
                entry_stream_ids = {stream.id for stream in entry.streams}
                entry_identity = _entry_epg_identity(entry)
                redundant_of = any(
                    entry_identity == identity
                    and entry_stream_ids
                    and entry_stream_ids.issubset(primary_stream_ids)
                    for identity, primary_stream_ids in principal_stream_sets
                )
                if redundant_of:
                    pool.blocked_keys.add(key)
                    continue
            linked_count = len({c.id for c in linked})
            if linked_count > 1:
                warnings.append(
                    f"'{entry.name}': streams spread over {linked_count} channels, "
                    f"using #{channel.number:g}"
                )
            pool.channels[key] = channel
            if channel is not None:
                claimed.add(channel.id)
                if channel.uuid in pool_owned_uuids:
                    reused_owned_channels.setdefault(channel.id, pool.pool_id)
                if (
                    config.grouping_mode == "epg_identity_name"
                    and config.allow_cross_group_merging
                ):
                    identity = _channel_identity_for_entry(channel, entry, snapshot)
                    if identity is not None:
                        principal_stream_sets.append((
                            identity, {stream.id for stream in entry.streams},
                        ))
    return claimed


def _channel_identity_for_entry(channel, entry, snapshot):
    """Return this entry's proven identity for a channel, or None."""
    if channel.epg_conflict:
        return None
    identity = entry.epg_identity or channel.epg_identity or channel.epg_tvg_identity
    if identity is None:
        return None
    stream_ids = {stream.id for stream in entry.streams}
    stream_identity_by_id = {stream.id: stream.epg_identity for stream in entry.streams}
    links = set(snapshot.links.get(channel.id, ()))
    association_proven = bool(links) and links.issubset(stream_ids) and all(
        stream_identity_by_id.get(stream_id) == identity for stream_id in links
    )
    if _channel_identity_relation(
        channel, identity, stream_association_proven=association_proven,
    ) == "equivalent":
        return identity
    return None


def _entry_epg_identity(entry):
    if entry.epg_identity is not None:
        return entry.epg_identity
    identities = {stream.epg_identity for stream in entry.streams if stream.epg_identity}
    return next(iter(identities)) if len(identities) == 1 else None


def _redundant_subset_channels(principal, entry, pools, snapshot, channels_by_stream):
    """Find identity-compatible channels wholly represented by this entry."""
    identity = _channel_identity_for_entry(principal, entry, snapshot)
    if identity is None:
        return set()

    stream_ids = {stream.id for stream in entry.streams}

    eligible_group_ids = {
        snapshot.group_ids.get(pool.target_name)
        for pool in pools if not pool.is_event
        and snapshot.group_ids.get(pool.target_name) is not None
    }
    candidate_ids = {
        channel_id
        for stream_id in stream_ids
        for channel_id in channels_by_stream.get(stream_id, ())
    }
    redundant = set()
    for candidate_id in candidate_ids:
        candidate = snapshot.channels[candidate_id]
        if (
            candidate.id == principal.id
            or candidate.group_id not in eligible_group_ids
            or candidate.epg_conflict
        ):
            continue
        candidate_links = set(snapshot.links.get(candidate.id, ()))
        if not candidate_links or not candidate_links.issubset(stream_ids):
            continue
        if _channel_identity_for_entry(candidate, entry, snapshot) == identity:
            redundant.add(candidate.id)
    return redundant


def _legacy_epg_full_name_key(name, config):
    """Lookup alias for channels whose old display name retained FULL from FULL HD."""
    if not name or not name.casefold().endswith(" full"):
        return None
    base = name[:-5].rstrip()
    return normalize_name_only_key(clean_display_name(base, config.token_re))


def _plan_deletions(pools, config, snapshot, state, now, warnings, protected_ids=frozenset()):
    """Orphans (remembered keys gone from the provider) and stale events.
    Returns (state, [(pool_id, key, ChannelInfo, reason)])."""
    channel_by_uuid = {c.uuid: c for c in snapshot.channels.values()}
    claimed = {
        c.id for p in pools for c in p.channels.values() if c is not None
    } | {channel_id for p in pools for channel_id in p.claimed_channel_ids}
    deletions = []
    configured = {r.pool_id for r in config.rules + config.event_rules}
    state = state.prune_to(configured)  # rule removed: keep its channels
    for pool in pools:
        pool_id = pool.pool_id
        if pool.is_event and not pool.entries:
            # Events have no grace period: an empty group (failed refresh,
            # streams flagged stale) must not wipe the whole block.
            continue
        current = set(pool.entries)
        for key in state.remembered_keys(pool_id):
            if key in current:
                state = state.mark_present(pool_id, key)
                continue
            channel = channel_by_uuid.get(state.uuid_for(pool_id, key))
            if channel is not None and channel.id in protected_ids:
                # Keep the old ownership key while a blocked identity is
                # still present; it may be retried after the blocker clears.
                continue
            if channel is None:
                # The remembered channel no longer exists.
                state = state.forget(pool_id, key)
                continue
            if channel.id in claimed:
                if config.grouping_mode == "epg_identity_name":
                    # Preserve previous ownership keys as aliases while the
                    # managed channel remains linked to a current entry.
                    continue
                # Other grouping modes retain their existing key cleanup.
                state = state.forget(pool_id, key)
                continue
            if pool.is_event:
                # Event streams never come back; no grace period.
                deletions.append((pool_id, key, channel, "event gone from provider"))
                continue
            days = state.days_missing(pool_id, key, now)
            if days is None:
                state = state.mark_missing(pool_id, key, now)
                warnings.append(
                    f"'{channel.name}' (#{channel.number:g}) gone from provider, "
                    f"deleting after {config.grace_days} day(s) if it stays gone"
                )
                continue
            if days >= config.grace_days:
                deletions.append((
                    pool_id, key, channel,
                    f"gone from provider for >= {config.grace_days} day(s)",
                ))
    # Stale events: started more than stale_hours ago, delete regardless of
    # whether the provider still lists them.
    for pool in pools:
        if not pool.is_event:
            continue
        for key in pool.stale:
            channel = pool.channels.get(key)
            if channel is not None:
                deletions.append((
                    pool.pool_id, key, channel,
                    f"event started more than {config.stale_hours:g} hour(s) ago",
                ))
            else:
                state = state.forget(pool.pool_id, key)
    return state, deletions


def _plan_fusions(pools, config, snapshot, state, warnings):
    """Consolidate proven identity duplicates within the configured scope."""
    fusions = []
    protected = set()
    write_blocked = set()

    channels_by_id = snapshot.channels
    channels_by_tvg_identity = defaultdict(set)
    channels_by_stream = defaultdict(set)
    channels_by_group_name = defaultdict(set)
    links_by_channel = {
        channel_id: set(stream_ids)
        for channel_id, stream_ids in snapshot.links.items()
    }

    def effective_links(channel_id):
        """Current associations excluding only database-confirmed stale rows."""
        return links_by_channel.get(channel_id, set()) - snapshot.stale_stream_ids
    for channel in snapshot.channels.values():
        candidate_identity = (
            channel.epg_identity
            if channel.epg_data_id is not None and not channel.epg_conflict
            else channel.epg_tvg_identity
        )
        if candidate_identity:
            channels_by_tvg_identity[candidate_identity].add(channel.id)
        name_key = normalize_name_only_key(
            clean_display_name(channel.name, config.token_re)
        )
        channels_by_group_name[(channel.group_id, name_key)].add(channel.id)
        for stream_id in links_by_channel.get(channel.id, ()):
            channels_by_stream[stream_id].add(channel.id)

    def channels_linking(stream_ids):
        channel_ids = set()
        for stream_id in stream_ids:
            channel_ids.update(channels_by_stream.get(stream_id, ()))
        return channel_ids

    def channel_matches_identity(channel, identity, stream_ids, stream_identities):
        channel_stream_ids = effective_links(channel.id)
        linked = (
            bool(channel_stream_ids & set(stream_ids))
            and channel_stream_ids.issubset(stream_ids)
            and all(stream_identities.get(stream_id) == identity for stream_id in channel_stream_ids)
        )
        return _channel_identity_relation(
            channel, identity, stream_association_proven=linked,
        ) == "equivalent"

    def unowned_redundant_subset_ids(principal, entry, stream_ids, stream_identities):
        """Return compatible, non-owned channels fully covered by the principal plan."""
        if not config.allow_cross_group_merging or principal is None:
            return set()
        identity = entry.epg_identity or principal.epg_identity or principal.epg_tvg_identity
        if (
            identity is None
            or principal.epg_conflict
            or not channel_matches_identity(principal, identity, stream_ids, stream_identities)
        ):
            return set()
        redundant = set()
        for channel_id in channels_linking(stream_ids):
            candidate = channels_by_id[channel_id]
            links = effective_links(candidate.id)
            if (
                candidate.id != principal.id
                and candidate.group_id in eligible_group_ids
                and candidate.uuid not in all_owned_uuids
                and not candidate.epg_conflict
                and links
                and links.issubset(stream_ids)
                and channel_matches_identity(candidate, identity, stream_ids, stream_identities)
            ):
                redundant.add(candidate.id)
        return redundant

    conflict_reports = {}

    def report_conflict(channel, group_name, identities, reason):
        report = conflict_reports.setdefault(channel.id, {
            "channel": channel,
            "groups": set(),
            "identities": set(),
            "reasons": set(),
        })
        report["groups"].add(group_name)
        report["identities"].update(repr(identity) for identity in identities if identity)
        report["reasons"].add(reason)

    all_owned_uuids = {
        uuid
        for pool in pools
        for _key, (uuid, _missing) in state.pools.get(pool.pool_id, {}).items()
        if uuid
    }
    eligible_group_ids = {
        group_id
        for pool in pools if not pool.is_event
        for group_id in (snapshot.group_ids.get(pool.target_name),)
        if group_id is not None
    }
    cross_group_epg_enabled = (
        config.grouping_mode == "epg_identity_name"
        and config.allow_cross_group_merging
    )
    owners_by_pool = {}
    for pool in pools:
        target_id = snapshot.group_ids.get(pool.target_name)
        if target_id is None or pool.is_event:
            continue
        prior = state.pools.get(pool.pool_id, {})
        owner_by_uuid = {uuid: key for key, (uuid, _missing) in prior.items() if uuid}
        owners_by_pool[pool.pool_id] = owner_by_uuid
        # Gather all barriers before planning any fusion, across every pool.
        # A channel linked to a contradictory name group must not be used as a
        # survivor by an identity entry in an earlier or later pool.
        for key in pool.active:
            entry = pool.entries[key]
            expected = {stream.id for stream in entry.streams}
            stream_identities = {
                stream.id: stream.epg_identity or entry.epg_identity
                for stream in entry.streams
            }
            mismatches = []
            for stream in entry.streams:
                if not stream.epg_identity:
                    continue
                for channel_id in channels_by_stream.get(stream.id, ()):
                    channel = channels_by_id[channel_id]
                    if channel.group_id not in eligible_group_ids:
                        continue
                    relation = _channel_identity_relation(
                        channel,
                        stream.epg_identity,
                        stream_association_proven=(
                            config.grouping_mode == "epg_identity_name"
                            and entry.epg_identity == stream.epg_identity
                            and not entry.epg_conflict
                            and channel_matches_identity(
                                channel, entry.epg_identity, expected, stream_identities,
                            )
                        ),
                    )
                    if relation != "equivalent":
                        mismatches.append((channel_id, stream.epg_identity))
            if entry.epg_conflict or mismatches:
                related = channels_linking(expected)
                assigned = pool.channels.get(key)
                if assigned is not None:
                    related.add(assigned.id)
                for name_key in entry.name_keys:
                    if entry.epg_conflict:
                        related.update(channels_by_group_name.get((target_id, name_key), ()))
                related = {
                    channel_id for channel_id in related
                    if channels_by_id[channel_id].group_id in eligible_group_ids
                }
                identities = {
                    identity for _channel_id, identity in mismatches
                } | {stream.epg_identity for stream in entry.streams if stream.epg_identity}
                for channel_id in related:
                    channel = channels_by_id[channel_id]
                    write_blocked.add(channel.id)
                    if channel.uuid in all_owned_uuids:
                        protected.add(channel.id)
                    report_conflict(
                        channel, entry.name, identities,
                        (
                            "multiple stream identities are not proven equivalent"
                            if entry.epg_conflict
                            else "existing channel identity is unknown or not proven equivalent"
                        ),
                    )
                if related:
                    pool.blocked_keys.add(key)
                continue
            if not entry.epg_identity:
                continue
            for channel_id in channels_linking(stream.id for stream in entry.streams):
                channel = channels_by_id[channel_id]
                if channel.group_id in eligible_group_ids and channel.epg_conflict:
                    write_blocked.add(channel.id)
                    if channel.uuid in all_owned_uuids:
                        protected.add(channel.id)
                    report_conflict(
                        channel, entry.name, {entry.epg_identity},
                        "channel EPG identity is not resolved as equivalent to this stream",
                    )

    for report in conflict_reports.values():
        channel = report["channel"]
        warnings.append(
            f"fusion BLOCKED: protected channel #{_format_number(channel.number)} id {channel.id}; "
            f"group(s) {sorted(report['groups'])}; stream EPG identities requiring protection "
            f"{sorted(report['identities'])}; reason(s) {sorted(report['reasons'])}; "
            f"streams {tuple(sorted(links_by_channel.get(channel.id, ())))}"
        )

    if config.grouping_mode != "epg_identity_name":
        return fusions, protected, write_blocked

    # If a protected channel would otherwise be the only identity match for an
    # unclaimed entry, suppress its indirect CreateChannel as well.
    for pool in pools:
        target_id = snapshot.group_ids.get(pool.target_name)
        if target_id is None or pool.is_event:
            continue
        for key in pool.active:
            entry = pool.entries[key]
            if not entry.epg_identity or pool.channels.get(key) is not None:
                continue
            evidence = set(channels_by_tvg_identity.get(entry.epg_identity, ()))
            evidence.update(channels_linking(stream.id for stream in entry.streams))
            if any(
                channel_id in write_blocked
                and channels_by_id[channel_id].group_id in eligible_group_ids
                for channel_id in evidence
            ):
                pool.blocked_keys.add(key)

    for pool in pools:
        target_id = snapshot.group_ids.get(pool.target_name)
        if target_id is None or pool.is_event:
            continue
        owner_by_uuid = owners_by_pool.get(pool.pool_id, {})
        for key in pool.active:
            entry = pool.entries[key]
            expected_stream_ids = tuple(stream.id for stream in entry.streams)
            stream_identities = {
                stream.id: stream.epg_identity or entry.epg_identity
                for stream in entry.streams
            }
            if key in pool.blocked_keys:
                continue
            assigned_channel = pool.channels.get(key)
            if assigned_channel is not None and assigned_channel.id in write_blocked:
                continue
            if not entry.epg_identity:
                if config.allow_cross_group_merging and not entry.epg_conflict:
                    linked_ids = channels_linking(expected_stream_ids)
                    ignored_redundant = unowned_redundant_subset_ids(
                        pool.channels.get(key), entry, expected_stream_ids,
                        stream_identities,
                    )
                    candidates = [
                        channels_by_id[channel_id]
                        for channel_id in linked_ids
                        if channels_by_id[channel_id].group_id in eligible_group_ids
                        and channel_id not in ignored_redundant
                    ]
                    if len(candidates) < 2:
                        continue
                    identities = {
                        channel.epg_identity or channel.epg_tvg_identity
                        for channel in candidates
                        if channel.epg_identity or channel.epg_tvg_identity
                    }
                    reason = None
                    if any(channel.epg_conflict for channel in candidates) or len(identities) > 1:
                        reason = "channel EPG identities are contradictory or ambiguous"
                    elif any(channel.uuid not in all_owned_uuids for channel in candidates):
                        reason = "channel is not tracked as AutoMap-owned in this mapping plan"
                    elif any(
                        not effective_links(channel.id).issubset(expected_stream_ids)
                        for channel in candidates
                    ):
                        reason = "channel has streams outside this cross-group name plan"
                    if reason:
                        pool.blocked_keys.add(key)
                        for channel in candidates:
                            pool.claimed_channel_ids.add(channel.id)
                            if channel.uuid in all_owned_uuids:
                                protected.add(channel.id)
                            write_blocked.add(channel.id)
                            warnings.append(_fusion_message(
                                "BLOCKED", entry, channel, None, snapshot, reason,
                            ))
                        continue

                    candidates.sort(key=lambda channel: (
                        channel.group_id != target_id,
                        channel.number is None,
                        channel.number or 0,
                        channel.id,
                    ))
                    survivor = candidates[0]
                    blockers_by_id = snapshot.fusion_blockers
                    survivor_profiles = snapshot.profile_memberships.get(survivor.id, {})
                    blocked_candidates = []
                    for redundant in candidates[1:]:
                        reasons = list(blockers_by_id.get(redundant.id, ()))
                        redundant_links = effective_links(redundant.id)
                        if not redundant_links.issubset(expected_stream_ids):
                            reasons.append("has stream associations outside this name plan")
                        redundant_profiles = snapshot.profile_memberships.get(redundant.id, {})
                        if any(
                            survivor_profiles[profile_id] != enabled
                            for profile_id, enabled in redundant_profiles.items()
                            if profile_id in survivor_profiles
                        ):
                            reasons.append("profile membership states conflict")
                        if reasons:
                            blocked_candidates.append((redundant, "; ".join(reasons)))

                    if blocked_candidates:
                        pool.blocked_keys.add(key)
                        for channel in candidates:
                            pool.claimed_channel_ids.add(channel.id)
                            if channel.uuid in all_owned_uuids:
                                protected.add(channel.id)
                            write_blocked.add(channel.id)
                        for redundant, blocker in blocked_candidates:
                            warnings.append(_fusion_message(
                                "BLOCKED", entry, redundant, survivor, snapshot, blocker,
                            ))
                        continue

                    pool.channels[key] = survivor
                    merge_identity = next(iter(identities), None)
                    pending = [MergeChannels(
                        pool_id=pool.pool_id,
                        entry_key=key,
                        epg_identity=merge_identity,
                        survivor_id=survivor.id,
                        survivor_uuid=survivor.uuid,
                        survivor_number=survivor.number,
                        redundant_id=redundant.id,
                        redundant_uuid=redundant.uuid,
                        redundant_number=redundant.number,
                        group_id=target_id,
                        stream_ids=expected_stream_ids,
                        owner_pool_ids=tuple(
                            owner_pool_id
                            for owner_pool_id, owned in owners_by_pool.items()
                            if survivor.uuid in owned or redundant.uuid in owned
                        ),
                        survivor_number_after=pool.numbers.get(key, survivor.number),
                        allowed_group_ids=tuple(sorted(eligible_group_ids)),
                        survivor_expected_group_id=survivor.group_id,
                        redundant_expected_group_id=redundant.group_id,
                    ) for redundant in candidates[1:]]
                    fusions.extend(pending)
                    protected.update(action.redundant_id for action in pending)
                    if pending:
                        protected.add(survivor.id)
                    continue
                if not entry.epg_conflict:
                    # Without a unique EPG identity, old tracked groups can no
                    # longer be safely consolidated. Keep same-name mappings
                    # while the name group is active; ordinary grace cleanup
                    # can resume after it disappears from the provider.
                    entry_name_keys = set(entry.name_keys)
                    for channel in snapshot.channels.values():
                        channel_name_key = normalize_name_only_key(
                            clean_display_name(channel.name, config.token_re)
                        )
                        if (
                            channel.group_id == target_id
                            and channel.uuid in owner_by_uuid
                            and channel_name_key in entry_name_keys
                        ):
                            protected.add(channel.id)
                continue
            candidate_ids = set(channels_by_tvg_identity.get(entry.epg_identity, ()))
            candidate_ids.update(channels_linking(expected_stream_ids))
            ignored_redundant = unowned_redundant_subset_ids(
                pool.channels.get(key), entry, expected_stream_ids,
                stream_identities,
            )
            candidates = [
                channels_by_id[channel_id]
                for channel_id in candidate_ids
                if channel_id not in ignored_redundant
                if channels_by_id[channel_id].group_id in eligible_group_ids
                and (
                    cross_group_epg_enabled
                    or channels_by_id[channel_id].group_id == target_id
                )
                and channel_id not in write_blocked
            ]
            compatible = [
                channel for channel in candidates
                if channel.uuid in all_owned_uuids
                and channel.id not in write_blocked
                and channel_matches_identity(
                    channel, entry.epg_identity, expected_stream_ids, stream_identities,
                )
                and not channel.epg_conflict
                and (
                    (
                        channel.epg_data_id is not None
                        and channel.epg_identity == entry.epg_identity
                    )
                    or channel.epg_tvg_identity == entry.epg_identity
                    or bool(effective_links(channel.id) & set(expected_stream_ids))
                )
            ]
            if len(compatible) < 2:
                for channel in candidates:
                    if channel.uuid not in all_owned_uuids:
                        reason = "channel is not tracked as AutoMap-owned in this mapping pool"
                        if channel.group_id != target_id:
                            pool.blocked_keys.add(key)
                            write_blocked.add(channel.id)
                    elif (
                        channel.group_id != target_id
                        and effective_links(channel.id) - set(expected_stream_ids)
                    ):
                        reason = "channel has streams outside this cross-group identity plan"
                        pool.blocked_keys.add(key)
                        write_blocked.add(channel.id)
                    elif not channel_matches_identity(
                        channel, entry.epg_identity, expected_stream_ids, stream_identities,
                    ):
                        reason = "channel identity is not resolved as equivalent to this identity"
                    else:
                        continue
                    survivor = compatible[0] if compatible else None
                    warnings.append(_fusion_message(
                        "BLOCKED", entry, channel, survivor, snapshot, reason
                    ))
                    if channel.uuid in all_owned_uuids:
                        protected.add(channel.id)
                continue

            compatible.sort(key=lambda channel: (
                channel.group_id != target_id,
                channel.number is None,
                channel.number or 0,
                channel.id,
            ))
            survivor = compatible[0]
            survivor_extra_links = (
                effective_links(survivor.id) - set(expected_stream_ids)
            )
            if survivor_extra_links:
                warnings.append(_fusion_message(
                    "BLOCKED", entry, survivor, None, snapshot,
                    f"survivor has stream associations outside this mapping plan: "
                    f"{sorted(survivor_extra_links)}",
                ))
                pool.blocked_keys.add(key)
                write_blocked.add(survivor.id)
                if survivor.uuid in all_owned_uuids:
                    protected.add(survivor.id)
                continue
            # Apply the normal channel update to the deterministic survivor.
            pool.channels[key] = survivor
            for channel in candidates:
                if channel.uuid not in all_owned_uuids:
                    warnings.append(_fusion_message(
                        "BLOCKED", entry, channel, survivor, snapshot,
                        "channel is not tracked as AutoMap-owned in this mapping pool",
                    ))
                elif not channel_matches_identity(
                    channel, entry.epg_identity, expected_stream_ids, stream_identities,
                ):
                    warnings.append(_fusion_message(
                        "BLOCKED", entry, channel, survivor, snapshot,
                        "channel identity is not resolved as equivalent to this identity",
                    ))
                    protected.add(channel.id)
            pending_fusions = []
            blocked_redundant_ids = set()
            for redundant in compatible[1:]:
                reasons = list(snapshot.fusion_blockers.get(redundant.id, ()))
                if redundant.id == survivor.id:
                    reasons.append("same channel")
                redundant_links = effective_links(redundant.id)
                if not redundant_links.issubset(expected_stream_ids):
                    extra = sorted(redundant_links - set(expected_stream_ids))
                    reasons.append(f"has stream associations outside this identity/quality plan: {extra}")
                survivor_profiles = snapshot.profile_memberships.get(survivor.id, {})
                redundant_profiles = snapshot.profile_memberships.get(redundant.id, {})
                for profile_id in survivor_profiles.keys() & redundant_profiles.keys():
                    if survivor_profiles[profile_id] != redundant_profiles[profile_id]:
                        reasons.append(f"profile {profile_id} has conflicting enabled states")
                if reasons:
                    warnings.append(_fusion_message(
                        "BLOCKED", entry, redundant, survivor, snapshot, "; ".join(reasons)
                    ))
                    protected.add(redundant.id)
                    blocked_redundant_ids.add(redundant.id)
                    continue
                pending_fusions.append(MergeChannels(
                    pool_id=pool.pool_id,
                    entry_key=key,
                    epg_identity=entry.epg_identity,
                    survivor_id=survivor.id,
                    survivor_uuid=survivor.uuid,
                    survivor_number=survivor.number,
                    redundant_id=redundant.id,
                    redundant_uuid=redundant.uuid,
                    redundant_number=redundant.number,
                    group_id=target_id,
                    stream_ids=expected_stream_ids,
                    owner_pool_ids=tuple(
                        owner_pool_id
                        for owner_pool_id, owned in owners_by_pool.items()
                        if survivor.uuid in owned or redundant.uuid in owned
                    ),
                    survivor_number_after=pool.numbers.get(key, survivor.number),
                    allowed_group_ids=tuple(sorted(eligible_group_ids)),
                    survivor_expected_group_id=survivor.group_id,
                    redundant_expected_group_id=redundant.group_id,
                ))
            if blocked_redundant_ids:
                # A blocked member prevents changing links on any channel in
                # this identity group; keep all old ownership records intact.
                pool.blocked_keys.add(key)
                for channel in compatible:
                    write_blocked.add(channel.id)
                    if channel.uuid in all_owned_uuids:
                        protected.add(channel.id)
            else:
                fusions.extend(pending_fusions)
                protected.update(action.redundant_id for action in pending_fusions)
                if pending_fusions:
                    protected.add(survivor.id)
    return fusions, protected, write_blocked


def _fusion_message(status, entry, channel, survivor, snapshot, reason):
    links = snapshot.links.get(channel.id, ())
    target = (
        f"survivor #{_format_number(survivor.number)} id {survivor.id}"
        if survivor else "no compatible survivor"
    )
    return (
        f"fusion {status}: channel #{_format_number(channel.number)} id {channel.id} -> {target}; "
        f"EPG identity {entry.epg_identity!r}; streams {tuple(links)}; "
        f"reason: {reason}"
    )


def _channel_identity_relation(channel, identity, stream_association_proven=False):
    """Relate a channel to proven EPG identity, using assigned EPG first.

    An assigned EPG that conflicts with the identity remains a hard barrier.
    Without an assigned EPG, a direct link to streams already resolved as
    this identity is sufficient; a missing or provider-specific channel
    TVG-ID does not undo that stream evidence.
    """
    if channel.epg_conflict:
        return "unknown"
    if channel.epg_data_id is not None:
        return "equivalent" if channel.epg_identity == identity else "unknown"
    resolved = tuple(
        value for value in (channel.epg_identity, channel.epg_tvg_identity)
        if value is not None
    )
    if resolved:
        return "equivalent" if all(value == identity for value in resolved) else "unknown"
    if stream_association_proven:
        return "equivalent"
    return "unknown"


def _format_number(number):
    return f"{number:g}" if number is not None else "unassigned"


def _reassign_fusion_state(state, fusions):
    for fusion in fusions:
        state = state.mark_consolidated(fusion.survivor_uuid)
        for pool_id, pool in tuple(state.pools.items()):
            for key, (uuid, _missing) in tuple(pool.items()):
                if uuid == fusion.redundant_uuid:
                    state = state.remember(pool_id, key, fusion.survivor_uuid)
    return state


def _assign_numbers(pools, snapshot, deletions, repack, warnings):
    """Numbers for new channels (and, on a repack, for existing event
    channels). Every existing number is occupied; deletions free theirs.
    Returns [(pool, key, number, foreign_skips)]."""
    used = {c.number for c in snapshot.channels.values()}
    deleted_ids = set()
    for _pid, _key, channel, _reason in deletions:
        used.discard(channel.number)
        deleted_ids.add(channel.id)
    ours = {c.number for p in pools for c in p.channels.values() if c is not None}
    creates = []
    # Existing channels routed to an earlier rule's destination may need a
    # new number there. Keep a compatible number; otherwise reserve the first
    # free number from that rule's configured block start.
    for pool in pools:
        target_id = snapshot.group_ids.get(pool.target_name)
        if target_id is None or pool.is_event:
            continue
        number = float(pool.rule.start)
        for key in pool.active:
            channel = pool.channels.get(key)
            if channel is None or channel.group_id == target_id:
                continue
            if channel.number is not None and channel.number >= pool.rule.start:
                pool.numbers[key] = channel.number
                continue
            while number in used:
                number += 1
            pool.numbers[key] = number
            used.add(number)
            ours.add(number)
            number += 1
    if repack:
        # Event blocks are re-packed in chronological order on the first run
        # of each server-local day; later runs only fill free slots.
        for pool in pools:
            if not pool.is_event:
                continue
            for key in pool.active:
                channel = pool.channels.get(key)
                if channel is not None and channel.id not in deleted_ids:
                    used.discard(channel.number)
            number = float(pool.rule.start)
            for key in pool.active:
                skipped = 0
                while number in used:
                    skipped += 1
                    number += 1
                if skipped:
                    warnings.append(
                        f"'{pool.entries[key].name}': skipped {skipped} foreign-occupied "
                        f"number(s), landed on {number:g}"
                    )
                used.add(number)
                ours.add(number)
                if pool.channels.get(key) is None:
                    creates.append((pool, key, number, skipped))
                else:
                    pool.numbers[key] = number
                number += 1
    for pool in pools:
        if repack and pool.is_event:
            continue
        number = float(pool.rule.start)
        for key in pool.active:
            if pool.channels.get(key) is not None:
                continue
            skipped = 0
            while number in used:
                if number not in ours:
                    skipped += 1
                number += 1
            used.add(number)
            creates.append((pool, key, number, skipped))
            if skipped:
                warnings.append(
                    f"'{pool.entries[key].name}': skipped {skipped} foreign-occupied "
                    f"number(s), landed on {number:g}"
                )
            number += 1
    return creates


def _link_changes(existing_ids, wanted_ids):
    """Link ops needed to turn the existing ordered links into the wanted ones."""
    changes = sum(1 for sid in existing_ids if sid not in wanted_ids)
    existing_order = {sid: order for order, sid in enumerate(existing_ids)}
    for order, sid in enumerate(wanted_ids):
        if existing_order.get(sid) != order:
            changes += 1
    return changes


def _plan_actions(
    pools, snapshot, state, creates, deletions,
    fusion_survivor_ids=frozenset(), write_blocked_ids=frozenset(),
    ownership_state=None, allow_name_rehome=False,
):
    actions = []
    summary = []
    created_groups = set()
    for pool in pools:
        pool_id = pool.pool_id
        pool_created = pool_updated = 0
        if pool.target_name not in snapshot.group_ids and pool.target_name not in created_groups:
            actions.append(CreateGroup(pool.target_name))
            created_groups.add(pool.target_name)

        for key in pool.active:
            entry = pool.entries[key]
            if key in pool.blocked_keys:
                continue
            channel = pool.channels.get(key)
            if channel is None:
                continue
            if channel.id in write_blocked_ids:
                continue
            state = state.remember(pool_id, key, channel.uuid)
            fields = {}
            target_id = snapshot.group_ids.get(pool.target_name)
            if target_id is not None and channel.group_id != target_id:
                fields["channel_group"] = target_id
            number = pool.numbers.get(key)
            if number is not None and channel.number != number:
                fields["channel_number"] = number
            tvg_id = entry.streams[0].tvg_id
            if (
                not entry.epg_conflict
                and channel.id not in fusion_survivor_ids
                and not state.preserves_channel_config(channel.uuid)
                and not is_schedule_identity(entry.epg_identity)
                and tvg_id
                and channel.tvg_id != tvg_id
            ):
                fields["tvg_id"] = tvg_id
            epg_id = None if entry.epg_conflict else _suggest_epg_id(
                entry.name, tvg_id or channel.tvg_id, snapshot
            )
            if not entry.epg_conflict and channel.epg_data_id is None and epg_id is not None:
                fields["epg_data"] = epg_id
            if pool.is_event:
                if channel.name != entry.name:
                    fields["name"] = entry.name
                number = pool.numbers.get(key)
                if number is not None and channel.number != number:
                    fields["channel_number"] = number
            stream_ids = tuple(s.id for s in entry.streams)
            stream_changes = _link_changes(snapshot.links.get(channel.id, ()), stream_ids)
            if fields or stream_changes:
                pool_updated += 1
                actions.append(UpdateChannel(
                    channel_id=channel.id,
                    name=fields.get("name", channel.name),
                    number=fields.get("channel_number", channel.number),
                    fields=fields,
                    stream_ids=stream_ids,
                    stream_changes=stream_changes,
                    group_id=target_id,
                    expected_group_id=channel.group_id,
                    epg_identity=entry.epg_identity,
                    owner_pool_ids=tuple(
                        pool_id for pool_id, owned in (
                            ownership_state.pools.items()
                            if ownership_state else state.pools.items()
                        )
                        if any(uuid == channel.uuid for uuid, _missing in owned.values())
                    ) if target_id is not None and channel.group_id != target_id else (),
                    allowed_group_ids=tuple(sorted({
                        snapshot.group_ids.get(candidate.target_name)
                        for candidate in pools
                        if not candidate.is_event
                        and snapshot.group_ids.get(candidate.target_name) is not None
                    })) if target_id is not None and channel.group_id != target_id else (),
                    normalized_name_key=(entry.name_keys[0]
                                         if target_id is not None
                                         and channel.group_id != target_id
                                         and allow_name_rehome
                                         and entry.name_keys else None),
                ))

        for cpool, key, number, _skipped in creates:
            if cpool is not pool:
                continue
            if key in pool.blocked_keys:
                continue
            entry = pool.entries[key]
            primary = entry.streams[0]
            pool_created += 1
            actions.append(CreateChannel(
                pool_id=pool_id,
                key=key,
                number=number,
                name=entry.name,
                group_name=pool.target_name,
                tvg_id=None if entry.epg_conflict else primary.tvg_id,
                epg_id=None if entry.epg_conflict else _suggest_epg_id(
                    entry.name, primary.tvg_id, snapshot
                ),
                logo_url=primary.logo_url,
                stream_ids=tuple(s.id for s in entry.streams),
            ))

        group_names = ", ".join(g for _a, g in pool.rule.groups)
        summary.append(f"{group_names}: {pool_created} created, {pool_updated} updated")

    for pool_id, key, channel, reason in deletions:
        actions.append(DeleteChannel(channel.id, channel.name, channel.number, reason))
        state = state.forget(pool_id, key)
    return actions, state, summary


def _suggest_epg_id(name, tvg_id, snapshot):
    """Resolve only exact, unambiguous suggestions; never fuzzy-match."""
    by_id = snapshot.epg_ids.get(tvg_id.strip().lower()) if tvg_id else None
    key = name.strip().casefold() if isinstance(name, str) else ""
    by_name = None
    if key and key not in snapshot.ambiguous_epg_names:
        by_name = snapshot.epg_name_ids.get(key)
    # A valid ID and exact display name that disagree are a conflict. Do not
    # choose one implicitly: doing so could silently attach the wrong guide.
    if by_id is not None and by_name is not None and by_id != by_name:
        return None
    return by_id if by_id is not None else by_name
