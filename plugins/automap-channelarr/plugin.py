"""
Automap Channelarr - Dispatcharr plugin

Deterministic, rule-based channel mapper: maps M3U groups to channel-number
blocks, replacing the built-in automapper (auto_channel_sync).

Streams from all M3U accounts in a configured group are pooled, grouped by a
normalized channel name (country prefix, quality markers, '(N)'/'(X)' tags,
punctuation and whitespace removed) or a shared tvg-id, and each group
becomes one channel numbered
from the group's configured start. Re-runs are stable: existing channels keep
their number and identity; new names get the lowest free number in the block.

Event rules map groups of one-off events ('00:55 NFL: Cowboys - Eagles 27/10'):
start time and date are parsed from the stream name, events are keyed by
title + date, laid out chronologically (re-packed once per day), and deleted
a configurable number of hours after they start.
"""

import fcntl
import logging
import os
from dataclasses import replace
from datetime import datetime, timezone as dt_timezone

from .config import DEFAULT_TEMPLATE, load_config
from .epg_equivalence import (
    compare_tvg_id_pairs,
    is_schedule_identity,
)
from .identity_resolution import (
    catalog_name_identity_index,
    catalog_row_identities,
    resolve_epg_evidence,
)
from .names import (
    StreamInfo, clean_display_name, normalize_name_only_key, valid_tvg_id,
)
from .planner import (
    ChannelInfo,
    CreateChannel,
    CreateGroup,
    DeleteChannel,
    MergeChannels,
    Snapshot,
    UpdateChannel,
    describe,
    headline,
    plan,
)
from .state import load_state, save_state

logger = logging.getLogger(__name__)

_STATE_FILENAME = "state.json"
_LOCK_FILENAME = "run.lock"
_RERUN_FILENAME = "run.rerun"

# ---------------------------------------------------------------------------
# State file (orphan grace tracking + channel identity fallback)
# ---------------------------------------------------------------------------

def _data_dir(context):
    """Durable plugin directory. Dispatcharr passes context['data_dir']
    (<plugins_dir>/_data/<plugin-id>) from the version that introduced it;
    older versions get the same path derived here, so the plugin code
    directory - wiped on every upgrade - never holds state."""
    data_dir = context.get("data_dir") if isinstance(context, dict) else None
    if not data_dir:
        code_dir = os.path.dirname(os.path.abspath(__file__))
        data_dir = os.path.join(
            os.path.dirname(code_dir), "_data", os.path.basename(code_dir)
        )
    os.makedirs(data_dir, exist_ok=True)
    return data_dir


def _state_path(context):
    path = os.path.join(_data_dir(context), _STATE_FILENAME)
    legacy = os.path.join(os.path.dirname(os.path.abspath(__file__)), _STATE_FILENAME)
    if not os.path.exists(path) and os.path.exists(legacy):
        try:
            os.replace(legacy, path)
        except OSError as e:
            logger.warning(f"automap-channelarr: could not move {legacy} to {path}: {e}")
            return legacy
    return path


# ---------------------------------------------------------------------------
# The run itself
# ---------------------------------------------------------------------------

def _execute(settings, log, context, dry_run, triggered_by):
    from django.db import transaction
    from apps.m3u.models import M3UAccount

    prefix = "automap-channelarr"
    account_names = set(M3UAccount.objects.values_list("name", flat=True))
    config, errors, config_warnings = load_config(settings, account_names)
    if errors:
        msg = "Config errors, nothing was changed: " + " | ".join(errors)
        log.error(f"{prefix}: {msg}")
        return {"status": "error", "message": msg}
    if not config.rules and not config.event_rules:
        return {"status": "success", "message": "No rules configured, nothing to do."}

    if dry_run:
        state_file = os.path.join(_data_dir(context), _STATE_FILENAME)
        legacy_state = os.path.join(os.path.dirname(os.path.abspath(__file__)), _STATE_FILENAME)
        if not os.path.exists(state_file) and os.path.exists(legacy_state):
            state_file = legacy_state
    else:
        state_file = _state_path(context)
    state = load_state(state_file)
    now_local = datetime.now(dt_timezone.utc).astimezone()

    run = plan(config, _read_snapshot(config), state, now_local)
    run = replace(run, warnings=tuple(config_warnings) + run.warnings)

    verb = "would " if dry_run else ""
    for action in run.actions:
        log.info(f"{prefix}: {verb}{describe(action)}")
    if not dry_run:
        fusions = [action for action in run.actions if isinstance(action, MergeChannels)]
        if fusions:
            old_state_bytes = _read_optional_bytes(state_file)
            try:
                with transaction.atomic():
                    final_state = _apply(run, ownership_state=state)
                    save_state(state_file, final_state, strict=True)
            except Exception:
                _restore_optional_bytes(state_file, old_state_bytes)
                raise
        else:
            with transaction.atomic():
                final_state = _apply(run, ownership_state=state)
            save_state(state_file, final_state)

    for warning in run.warnings:
        log.warning(f"{prefix}: {warning}")
    line = headline(run, dry_run)
    log.info(f"{prefix}: run complete ({triggered_by}): {line} | " + " | ".join(run.summary))

    if not dry_run:
        try:
            from core.utils import send_websocket_update
            send_websocket_update(
                "updates",
                "update",
                {"type": "plugin", "plugin": "automap_channelarr", "message": line},
            )
        except Exception as e:
            log.warning(f"{prefix}: could not send websocket update: {e}")

    return {"status": "success", "message": line}


def _read_snapshot(config):
    """Every database fact the planner needs, read once."""
    from apps.channels.models import (
        Channel,
        ChannelGroup,
        ChannelGroupM3UAccount,
        ChannelStream,
        Stream,
    )
    rules = config.rules + config.event_rules
    names = {group for rule in rules for _account, group in rule.groups}
    names |= {rule.target for rule in rules if rule.target}
    group_ids = dict(ChannelGroup.objects.filter(name__in=names).values_list("name", "id"))

    streams = {}
    from apps.channels import epg_matching
    catalog, epg_tvg_index = epg_matching.build_epg_matching_catalog()
    catalog_identities = catalog_row_identities(catalog)
    raw_identity_by_row = {id(row): catalog_identities[row["id"]] for row in catalog}
    clashes = set()
    for rule in rules:
        for account, group in rule.groups:
            group_id = group_ids.get(group)
            if group_id is None:
                continue
            clash = ChannelGroupM3UAccount.objects.filter(
                channel_group_id=group_id, enabled=True, auto_channel_sync=True
            )
            qs = Stream.objects.filter(channel_group_id=group_id, is_stale=False)
            if account:
                clash = clash.filter(m3u_account__name=account)
                qs = qs.filter(m3u_account__name=account)
            if clash.exists():
                clashes.add((account, group))
            stream_rows = list(qs.order_by("id").values(
                    "id", "name", "tvg_id", "m3u_account_id", "logo_url"
                ))
            streams[(account, group)] = stream_rows

    channel_rows = list(Channel.objects.values(
        "id", "uuid", "name", "channel_number", "channel_group_id", "tvg_id", "epg_data_id"
    ))

    schedule_equivalent_ids = {}
    raw_ids_by_normalized = {}
    for row in catalog:
        tvg_id = row.get("tvg_id")
        normalized = valid_tvg_id(tvg_id)
        if normalized:
            raw_ids_by_normalized.setdefault(normalized, set()).add(tvg_id.strip())
    ambiguous_normalized_ids = {
        normalized for normalized, raw_ids in raw_ids_by_normalized.items()
        if len(raw_ids) > 1
    }
    normalized_epg_catalog = {
        valid_tvg_id(tvg_id): row
        for tvg_id, row in epg_tvg_index.items()
        if valid_tvg_id(tvg_id) and valid_tvg_id(tvg_id) not in ambiguous_normalized_ids
    }
    if ambiguous_normalized_ids:
        raw_identity_by_row = {id(row): catalog_identities[row["id"]] for row in catalog}
    if config.grouping_mode == "epg_identity_name":
        candidate_groups = _schedule_identity_candidates(
            config, config.rules, group_ids, streams, channel_rows, catalog,
            normalized_epg_catalog,
        )
        schedule_equivalent_ids = compare_tvg_id_pairs(
            candidate_groups, normalized_epg_catalog,
            datetime.now(dt_timezone.utc), config.authorized_equivalence_sources,
        )

    def identity_for_row(epg_row):
        tvg_id = valid_tvg_id(epg_row.get("tvg_id"))
        return schedule_equivalent_ids.get(tvg_id, raw_identity_by_row[id(epg_row)])

    row_identity = {id(row): identity_for_row(row) for row in catalog}
    by_tvg_identity = {}
    name_candidates = {}
    for epg_row in catalog:
        tvg = (epg_row.get("tvg_id") or "").strip().casefold()
        identity = row_identity.get(id(epg_row), ("tvg_id", tvg))
        if tvg and valid_tvg_id(tvg):
            by_tvg_identity.setdefault(tvg, set()).add(identity)
        names = [epg_row.get("name"), *(epg_row.get("alternative_names") or [])]
        for epg_name in names:
            if isinstance(epg_name, str) and epg_name.strip():
                name_candidates.setdefault(epg_name.strip().casefold(), set()).add(identity)

    epg_identity_by_id = {row["id"]: row_identity.get(id(row)) for row in catalog}
    epg_identity_by_tvg = {}
    for row in catalog:
        tvg_id = valid_tvg_id(row.get("tvg_id"))
        if tvg_id and tvg_id not in ambiguous_normalized_ids:
            epg_identity_by_tvg.setdefault(tvg_id, set()).add(row_identity.get(id(row)))
        elif tvg_id:
            epg_identity_by_tvg.setdefault(tvg_id, set()).add(("id", row["id"]))

    channels = {}
    for row in channel_rows:
        tvg_id = valid_tvg_id(row.get("tvg_id"))
        identities = epg_identity_by_tvg.get(tvg_id, set())
        tvg_identity = next(iter(identities)) if len(identities) == 1 else None
        epg_identity = epg_identity_by_id.get(row["epg_data_id"])
        epg_conflict = bool(
            (row["epg_data_id"] is not None and epg_identity is None)
            or (
                row["epg_data_id"] is None
                and tvg_id and len(identities) > 1
            )
        )
        if epg_identity is None and tvg_identity is not None:
            epg_identity = tvg_identity
        channels[row["id"]] = ChannelInfo(
            id=row["id"],
            uuid=str(row["uuid"]),
            name=row["name"],
            number=row["channel_number"],
            group_id=row["channel_group_id"],
            tvg_id=row["tvg_id"],
            epg_data_id=row["epg_data_id"],
            epg_identity=epg_identity,
            epg_tvg_identity=tvg_identity,
            epg_conflict=epg_conflict,
        )
    links = {}
    linked_channels_by_stream = {}
    for channel_id, stream_id in (
        ChannelStream.objects.order_by("channel_id", "order", "id")
        .values_list("channel_id", "stream_id")
    ):
        links.setdefault(channel_id, []).append(stream_id)
        linked_channels_by_stream.setdefault(stream_id, []).append(channel_id)

    # Resolve stream identities from the host catalog. In epg_identity_name,
    # a consistent assigned EPG identity on every current owner is stronger
    # evidence than per-stream TVG/name inference. Otherwise the alias bridge
    # below requires a direct link and an exact meaningful TVG-ID match.
    for stream_rows in streams.values():
        for row in stream_rows:
            tvg_id = valid_tvg_id(row.get("tvg_id"))
            tvg_candidates = by_tvg_identity.get(tvg_id, set()) if tvg_id else set()
            name_candidates_for_stream = name_candidates.get(
                (row.get("name") or "").strip().casefold(), set()
            )
            resolved, resolution = resolve_epg_evidence(
                tvg=tvg_candidates, name=name_candidates_for_stream,
            )
            if config.grouping_mode == "epg_identity_name":
                linked_ids = linked_channels_by_stream.get(row["id"], ())
                linked = [channels.get(channel_id) for channel_id in linked_ids]
                # Assigned EPG is the highest-ranked evidence. When every
                # current channel owner has the same resolved, non-conflicting
                # assignment, it supersedes per-stream TVG/name inferences.
                assigned = {
                    channel.epg_identity
                    for channel in linked
                    if channel is not None
                    and channel.epg_data_id is not None
                    and not channel.epg_conflict
                    and not channel.epg_evidence_conflict
                    and channel.epg_identity is not None
                }
                if len(assigned) > 1:
                    row["epg_conflict"] = True
                    row["epg_identity"] = None
                    continue
                if assigned:
                    resolved, resolution = resolve_epg_evidence(
                        assigned=next(iter(assigned)), tvg=tvg_candidates,
                        name=name_candidates_for_stream,
                    )
                elif resolution == "unknown":
                    # Preserve the unassigned-channel alias fallback, which
                    # requires a direct stream link and exact meaningful ID.
                    stream_tvg_id = valid_tvg_id(row.get("tvg_id"))
                    if stream_tvg_id and linked and all(linked):
                        anchored_identities = set()
                        for channel in linked:
                            channel_tvg_id = valid_tvg_id(channel.tvg_id)
                            if (
                                channel_tvg_id != stream_tvg_id
                                or channel.epg_conflict
                                or channel.epg_evidence_conflict
                                or channel.epg_identity is None
                            ):
                                anchored_identities.clear()
                                break
                            anchored_identities.add(channel.epg_identity)
                        if len(anchored_identities) == 1:
                            resolved = next(iter(anchored_identities))
                            resolution = "known"
                if config.grouping_mode == "epg_identity_name" and resolution == "conflict":
                    row["epg_conflict"] = True
                    resolved = None
            row["epg_identity"] = resolved

    # Resolve unassigned existing channels from their complete set of linked
    # streams. A single agreed identity can anchor the channel, but distinct
    # known identities are a contradiction and are never outvoted.
    if config.grouping_mode == "epg_identity_name":
        stream_identity_by_id = {
            row["id"]: row.get("epg_identity")
            for rows in streams.values() for row in rows
        }
        raw_stream_tvg_by_id = {
            row["id"]: valid_tvg_id(row.get("tvg_id"))
            for rows in streams.values() for row in rows
        }
        for channel_id, channel in tuple(channels.items()):
            linked_stream_ids = links.get(channel_id, ())
            linked_identities = {
                stream_identity_by_id.get(stream_id)
                for stream_id in linked_stream_ids
                if stream_identity_by_id.get(stream_id) is not None
            }
            if channel.epg_data_id is not None:
                if channel.epg_identity is not None and any(
                    identity != channel.epg_identity for identity in linked_identities
                ):
                    channels[channel_id] = replace(channel, epg_evidence_conflict=True)
                continue
            resolved, resolution = resolve_epg_evidence(
                tvg=({channel.epg_tvg_identity} if channel.epg_tvg_identity else set()),
                name=name_candidates.get((channel.name or "").strip().casefold(), set()),
                streams=linked_identities,
            )
            unresolved_raw_stream = any(
                stream_identity_by_id.get(stream_id) is None
                and raw_stream_tvg_by_id.get(stream_id)
                for stream_id in linked_stream_ids
            )
            if (
                resolution == "known" and channel.epg_tvg_identity is None
                and unresolved_raw_stream
            ):
                # One EPG-resolved stream cannot anchor an unassigned channel
                # when other linked streams carry unresolved, meaningful IDs.
                resolution = "unknown"
                resolved = None
            if resolution == "conflict":
                channels[channel_id] = replace(channel, epg_evidence_conflict=True)
            elif resolution == "known":
                channels[channel_id] = replace(
                    channel, epg_identity=resolved, epg_conflict=False,
                )

    # Reuse Dispatcharr's native active EPG catalog and exact-name index.
    # Optional display-name aliases are read when supplied by the host.
    streams = {pool: tuple(StreamInfo(**row) for row in rows) for pool, rows in streams.items()}
    epg_ids = {
        valid_tvg_id(tvg_id): row["id"]
        for tvg_id, row in epg_tvg_index.items()
        if valid_tvg_id(tvg_id)
    }
    epg_name_ids = {}
    ambiguous_epg_names = set()
    if config.grouping_mode == "epg_identity_name":
        epg_name_ids, ambiguous_epg_names, _name_identities = (
            catalog_name_identity_index(
                catalog,
                {row["id"]: row_identity.get(id(row)) for row in catalog},
            )
        )
    else:
        native_name_index = getattr(epg_matching, "build_epg_name_matching_indexes", None)
        if native_name_index:
            exact_names, _ambiguous_normalized = native_name_index(catalog)
            # Keep Dispatcharr's native name-based assignment behavior intact
            # outside the opt-in EPG identity grouping mode.
            for name, row in exact_names.items():
                epg_name_ids[name] = row["id"] if row else None
            ambiguous_epg_names.update(
                name for name, row in exact_names.items() if row is None
            )
        else:
            candidates = {}
            for row in catalog:
                name = row.get("name")
                if not isinstance(name, str) or not name.strip():
                    continue
                key = name.strip().casefold()
                identity = ("tvg_id", row["tvg_id"]) if row.get("tvg_id") else ("id", row["id"])
                candidates.setdefault(key, {}).setdefault(identity, row)
            for key, identities in candidates.items():
                if len(identities) == 1:
                    epg_name_ids[key] = next(iter(identities.values()))["id"]
                else:
                    epg_name_ids[key] = None
                    ambiguous_epg_names.add(key)

    return Snapshot(
        streams=streams,
        group_ids=group_ids,
        auto_sync_clashes=frozenset(clashes),
        channels=channels,
        links={channel_id: tuple(ids) for channel_id, ids in links.items()},
        epg_ids=epg_ids,
        epg_identity_by_id=(
            {row["id"]: row_identity.get(id(row)) for row in catalog}
            if config.grouping_mode == "epg_identity_name" else {}
        ),
        epg_name_ids=epg_name_ids,
        ambiguous_epg_names=frozenset(ambiguous_epg_names),
        fusion_blockers=_fusion_blockers(Channel, tuple(channels)),
        profile_memberships=_profile_memberships(tuple(channels)),
    )


def _schedule_identity_candidates(
    config, rules, group_ids, streams, channel_rows, catalog, epg_by_tvg_id,
):
    """Collect assigned EPG IDs within configured source and target groups."""

    epg_tvg_by_id = {
        row["id"]: (row.get("tvg_id") or "").strip().casefold()
        for row in catalog
    }
    channel_group_ids = {
        group_ids.get(group_name)
        for rule in rules
        for group_name in (
            ([rule.target] if rule.target else [])
            + [group_name for _account, group_name in rule.groups]
        )
    }
    candidates = set()

    def add_candidate(tvg_id):
        tvg_id = valid_tvg_id(tvg_id)
        if not tvg_id or tvg_id not in epg_by_tvg_id:
            return
        candidates.add(tvg_id)

    for rule in rules:
        for account, group_name in rule.groups:
            for row in streams.get((account, group_name), ()):
                add_candidate(row.get("tvg_id"))

    for row in channel_rows:
        if row.get("channel_group_id") not in channel_group_ids:
            continue
        add_candidate(row.get("tvg_id"))
        add_candidate(epg_tvg_by_id.get(row.get("epg_data_id")))
    # All configured mapping targets share one EPG identity scope. The
    # comparator's sparse fingerprint index keeps this global candidate set
    # efficient without using a destination group as an identity boundary.
    return (tuple(sorted(candidates)),) if len(candidates) > 1 else ()


def _profile_memberships(channel_ids):
    from apps.channels.models import ChannelProfileMembership

    if not channel_ids:
        return {}
    memberships = {}
    for channel_id, profile_id, enabled in ChannelProfileMembership.objects.filter(
        channel_id__in=channel_ids
    ).values_list("channel_id", "channel_profile_id", "enabled"):
        memberships.setdefault(channel_id, {})[profile_id] = enabled
    return memberships


def _fusion_blockers(Channel, channel_ids):
    """Fail closed for reverse dependencies whose loss isn't explicitly handled."""
    if not channel_ids:
        return {}
    known_blocking = {"Recording", "RecurringRecordingRule", "ChannelOverride"}
    handled = {"ChannelStream", "ChannelProfileMembership"}
    blocked = {}
    for relation in Channel._meta.related_objects:
        model = relation.related_model
        if relation.many_to_many or model.__name__ in handled:
            continue
        field = relation.field
        rows = model.objects.filter(**{f"{field.attname}__in": channel_ids})
        for channel_id in rows.values_list(field.attname, flat=True).distinct():
            detail = (
                f"has {model.__name__} dependency"
                if model.__name__ in known_blocking
                else f"has unhandled dependent rows in {model.__name__}"
            )
            blocked.setdefault(channel_id, []).append(detail)
    return {channel_id: tuple(reasons) for channel_id, reasons in blocked.items()}


def _apply(run, ownership_state=None):
    """Execute a Plan's actions. Returns the final Mapping state, with the
    uuids of channels created here added."""
    from apps.channels.models import (
        Channel,
        ChannelGroup,
        ChannelProfile,
        ChannelProfileMembership,
        ChannelStream,
        Logo,
    )

    state = run.state
    for action in run.actions:
        if isinstance(action, MergeChannels):
            _validate_merge(action, ownership_state or state)
        elif (
            isinstance(action, UpdateChannel)
            and action.group_id is not None
            and action.group_id != action.expected_group_id
        ):
            _validate_rehome(action, ownership_state or state)
    profiles = list(ChannelProfile.objects.all())
    groups = {}

    def _group(name):
        if name not in groups:
            groups[name], _created = ChannelGroup.objects.get_or_create(name=name)
        return groups[name]

    for action in run.actions:
        if isinstance(action, CreateGroup):
            _group(action.name)
        elif isinstance(action, UpdateChannel):
            channel = Channel.objects.get(id=action.channel_id)
            for field, value in action.fields.items():
                if field == "epg_data":
                    channel.epg_data_id = value
                elif field == "channel_group":
                    channel.channel_group_id = value
                else:
                    setattr(channel, field, value)
            if action.group_id is not None:
                channel.channel_group_id = action.group_id
            if action.fields:
                channel.save(update_fields=list(action.fields))
            _sync_streams(channel, action.stream_ids)
        elif isinstance(action, CreateChannel):
            logo = None
            if action.logo_url:
                logo, _created = Logo.objects.get_or_create(
                    url=action.logo_url,
                    defaults={"name": action.name or action.tvg_id or "Unknown"},
                )
            channel = Channel.objects.create(
                channel_number=action.number,
                name=action.name,
                tvg_id=action.tvg_id,
                epg_data_id=action.epg_id,
                logo=logo,
                channel_group=_group(action.group_name),
                user_level=0,
            )
            ChannelStream.objects.bulk_create([
                ChannelStream(channel=channel, stream_id=stream_id, order=order)
                for order, stream_id in enumerate(action.stream_ids)
            ])
            if profiles:
                ChannelProfileMembership.objects.bulk_create([
                    ChannelProfileMembership(
                        channel_profile=profile, channel=channel, enabled=True
                    )
                    for profile in profiles
                ])
            # Persist ownership through MappingState UUIDs; no Dispatcharr field is changed.
            state = state.remember(action.pool_id, action.key, str(channel.uuid))
        elif isinstance(action, DeleteChannel):
            Channel.objects.filter(id=action.channel_id).delete()
        elif isinstance(action, MergeChannels):
            _merge_channel(action, ownership_state or state)
    return state


def _validate_merge(action, ownership_state):
    """Recheck ownership, identity, links and dependencies under the write lock."""
    from apps.channels.models import Channel, ChannelStream

    channels = {
        channel.pk: channel
        for channel in Channel.objects.select_for_update().filter(
            pk__in=(action.survivor_id, action.redundant_id)
        )
    }
    survivor = channels.get(action.survivor_id)
    redundant = channels.get(action.redundant_id)
    if survivor is None or redundant is None:
        raise RuntimeError("fusion aborted: one of the channels no longer exists")
    if str(survivor.uuid) != action.survivor_uuid or str(redundant.uuid) != action.redundant_uuid:
        raise RuntimeError("fusion aborted: channel identity changed after planning")
    owner_pool_ids = action.owner_pool_ids or (action.pool_id,)
    owned = {
        uuid
        for pool_id in owner_pool_ids
        for uuid, _missing in (
            ownership_state.pools.get(pool_id, {}).values()
            if ownership_state else ()
        )
        if uuid
    }
    if action.survivor_uuid not in owned or action.redundant_uuid not in owned:
        raise RuntimeError("fusion aborted: both channels are not tracked as AutoMap-owned")
    allowed_groups = set(action.allowed_group_ids) | {action.group_id}
    if (
        survivor.channel_group_id not in {
            action.survivor_expected_group_id, action.group_id,
        }
        or redundant.channel_group_id != action.redundant_expected_group_id
        or action.survivor_expected_group_id not in allowed_groups
        or action.redundant_expected_group_id not in allowed_groups
    ):
        raise RuntimeError("fusion aborted: channel group changed outside the planned mapping scope")

    from apps.channels import epg_matching
    catalog, _tvg_index = epg_matching.build_epg_matching_catalog()
    identities = _epg_catalog_row_identities(catalog)
    epg_rows_by_id = {row["id"]: row for row in catalog}
    identity_tvg_ids = (
        set(action.epg_identity[1])
        if is_schedule_identity(action.epg_identity)
        else set()
    )
    if identity_tvg_ids and not _revalidate_schedule_identity(action, catalog):
        raise RuntimeError("fusion aborted: schedule equivalence evidence changed or expired")
    if identity_tvg_ids:
        identities = dict(identities)
        for row in catalog:
            if valid_tvg_id(row.get("tvg_id")) in identity_tvg_ids:
                identities[row["id"]] = action.epg_identity
    _name_ids, _ambiguous_names, name_identity_index = catalog_name_identity_index(
        catalog, identities,
    )

    def channel_identity(channel):
        assigned = identities.get(channel.epg_data_id)
        assigned_row = epg_rows_by_id.get(channel.epg_data_id)
        tvg_id = (channel.tvg_id or "").strip().casefold()
        candidates = {
            identities.get(row["id"])
            for row in catalog
            if (row.get("tvg_id") or "").strip().casefold() == tvg_id and tvg_id
        }
        if channel.epg_data_id is not None and assigned is None:
            return None, True, None, None
        name_key = (channel.name or "").strip().casefold()
        name_candidates = name_identity_index.get(name_key, frozenset())
        by_tvg, status = resolve_epg_evidence(
            assigned=assigned,
            tvg=candidates,
            name=name_candidates,
        )
        return by_tvg, status == "conflict", by_tvg, assigned

    links_by_channel = {}
    for channel_id, stream_id in ChannelStream.objects.select_for_update().filter(
        channel_id__in=(survivor.pk, redundant.pk)
    ).values_list("channel_id", "stream_id"):
        links_by_channel.setdefault(channel_id, set()).add(stream_id)
    linked_streams = _live_stream_identities(
        {stream_id for values in links_by_channel.values() for stream_id in values},
        catalog, action.epg_identity,
    )
    for channel in (survivor, redundant):
        identity, conflict, tvg_identity, assigned_identity = channel_identity(channel)
        linked = {
            linked_streams.get(stream_id)
            for stream_id in links_by_channel.get(channel.pk, set())
            if linked_streams.get(stream_id) is not None
        }
        if identity is None and not conflict:
            if len(linked) == 1:
                identity = next(iter(linked))
            elif len(linked) > 1:
                conflict = True
        linked_known = {
            linked_streams.get(stream_id)
            for stream_id in links_by_channel.get(channel.pk, set())
            if linked_streams.get(stream_id) is not None
        }
        if (
            conflict or identity != action.epg_identity
            or (
                channel.epg_data_id is None
                and any(value != action.epg_identity for value in linked_known)
            )
        ):
            raise RuntimeError(
                "fusion aborted: EPG identity is missing, ambiguous, inconsistent or not proven equivalent"
            )
        if (
            assigned_identity != action.epg_identity
            and tvg_identity != action.epg_identity
            and not (links_by_channel.get(channel.pk, set()) & set(action.stream_ids))
        ):
            raise RuntimeError(
                "fusion aborted: EPG association alone does not prove stream identity equivalence"
            )

    blocked = _fusion_blockers(Channel, (redundant.pk,)).get(redundant.pk, ())
    if blocked:
        raise RuntimeError("fusion aborted: " + "; ".join(blocked))
    links = links_by_channel.get(redundant.pk, set())
    if not links.issubset(action.stream_ids):
        raise RuntimeError("fusion aborted: redundant channel has unplanned stream associations")

    from apps.channels.models import ChannelProfileMembership
    survivor_profiles = dict(ChannelProfileMembership.objects.filter(
        channel=survivor
    ).values_list("channel_profile_id", "enabled"))
    redundant_profiles = dict(ChannelProfileMembership.objects.filter(
        channel=redundant
    ).values_list("channel_profile_id", "enabled"))
    if any(
        survivor_profiles[profile] != enabled
        for profile, enabled in redundant_profiles.items()
        if profile in survivor_profiles
    ):
        raise RuntimeError("fusion aborted: profile membership states conflict")


def _validate_rehome(action, ownership_state):
    """Revalidate ownership, EPG identity, scope and links before moving a channel."""
    from apps.channels.models import Channel, ChannelStream

    channel = Channel.objects.select_for_update().filter(pk=action.channel_id).first()
    if channel is None:
        raise RuntimeError("channel move aborted: channel no longer exists")
    if channel.channel_group_id != action.expected_group_id:
        raise RuntimeError("channel move aborted: source group changed after planning")
    allowed_groups = set(action.allowed_group_ids) | {action.group_id}
    if action.expected_group_id not in allowed_groups:
        raise RuntimeError("channel move aborted: source group is outside the configured mapping scope")
    owner_pool_ids = action.owner_pool_ids
    owned = {
        uuid
        for pool_id in owner_pool_ids
        for uuid, _missing in (
            ownership_state.pools.get(pool_id, {}).values()
            if ownership_state else ()
        )
        if uuid
    }
    if str(channel.uuid) not in owned:
        raise RuntimeError("channel move aborted: channel is not tracked as AutoMap-owned")

    from apps.channels import epg_matching
    catalog, _index = epg_matching.build_epg_matching_catalog()
    rows_by_id = {row["id"]: row for row in catalog}
    identities = _epg_catalog_row_identities(catalog)
    if is_schedule_identity(action.epg_identity):
        members = set(action.epg_identity[1])
        identities = dict(identities)
        for row in catalog:
            if valid_tvg_id(row.get("tvg_id")) in members:
                identities[row["id"]] = action.epg_identity
    _name_ids, _ambiguous_names, name_identity_index = catalog_name_identity_index(
        catalog, identities,
    )
    assigned = identities.get(channel.epg_data_id)
    assigned_row = rows_by_id.get(channel.epg_data_id)
    assigned_tvg = valid_tvg_id(assigned_row.get("tvg_id")) if assigned_row else None
    channel_tvg = valid_tvg_id(channel.tvg_id)
    if is_schedule_identity(action.epg_identity):
        if not _revalidate_schedule_identity(action, catalog):
            raise RuntimeError("channel move aborted: schedule equivalence changed or expired")
        members = set(action.epg_identity[1])
        if assigned is not None:
            resolved = action.epg_identity if assigned_tvg in members else assigned
        elif channel_tvg in members:
            resolved = action.epg_identity
        else:
            resolved = assigned
    else:
        candidates = {
            identities.get(row["id"])
            for row in catalog
            if channel_tvg and valid_tvg_id(row.get("tvg_id")) == channel_tvg
        }
        resolved, status = resolve_epg_evidence(
            assigned=assigned,
            tvg=candidates,
            name=name_identity_index.get(
                (channel.name or "").strip().casefold(), frozenset(),
            ),
        )
        if status == "conflict":
            raise RuntimeError("channel move aborted: EPG identity is ambiguous or contradictory")
    stream_ids = set(ChannelStream.objects.select_for_update().filter(
        channel=channel,
    ).values_list("stream_id", flat=True))
    linked_streams = _live_stream_identities(stream_ids, catalog, action.epg_identity)
    if not stream_ids or not stream_ids.issubset(action.stream_ids):
        raise RuntimeError("channel move aborted: stream associations changed after planning")
    if resolved is None:
        linked = {
            linked_streams.get(stream_id) for stream_id in stream_ids
            if linked_streams.get(stream_id) is not None
        }
        if len(linked) == 1:
            resolved = next(iter(linked))
    if resolved != action.epg_identity:
        raise RuntimeError("channel move aborted: EPG identity changed or is no longer proven")
    if channel.epg_data_id is None and any(
        linked_streams.get(stream_id) not in (None, action.epg_identity)
        for stream_id in stream_ids
    ):
        raise RuntimeError("channel move aborted: linked stream EPG identity is contradictory")
    if "channel_number" in action.fields and Channel.objects.select_for_update().filter(
        channel_number=action.fields["channel_number"],
    ).exclude(pk=channel.pk).exists():
        raise RuntimeError("channel move aborted: destination number became occupied")


def _epg_catalog_row_identities(catalog):
    return catalog_row_identities(catalog)


def _live_stream_identities(stream_ids, catalog, identity):
    """Resolve live stream TVG IDs with the same proven class used by planning."""
    from apps.channels.models import Channel, ChannelStream, Stream

    members = set(identity[1]) if is_schedule_identity(identity) else set()
    rows_by_tvg = {}
    catalog_identities = catalog_row_identities(catalog)
    if members:
        catalog_identities = dict(catalog_identities)
        for row in catalog:
            if valid_tvg_id(row.get("tvg_id")) in members:
                catalog_identities[row["id"]] = identity
    _name_ids, _ambiguous_names, rows_by_name = catalog_name_identity_index(
        catalog, catalog_identities,
    )
    assigned_by_stream = {}
    associations = list(ChannelStream.objects.select_for_update().filter(
        stream_id__in=stream_ids,
    ).values_list("stream_id", "channel_id")) if identity is not None else []
    owners = {
        channel_id: epg_data_id
        for channel_id, epg_data_id in Channel.objects.select_for_update().filter(
            pk__in={channel_id for _stream_id, channel_id in associations},
        ).values_list("pk", "epg_data_id")
    }
    for stream_id, channel_id in associations:
        epg_data_id = owners.get(channel_id)
        assigned = catalog_identities.get(epg_data_id)
        if assigned is not None and is_schedule_identity(identity):
            assigned_row = next((row for row in catalog if row["id"] == epg_data_id), None)
            assigned_tvg = valid_tvg_id(assigned_row.get("tvg_id")) if assigned_row else None
            if assigned_tvg in members:
                assigned = identity
        if assigned is not None:
            assigned_by_stream.setdefault(stream_id, set()).add(assigned)
    for row in catalog:
        tvg_id = valid_tvg_id(row.get("tvg_id"))
        if tvg_id:
            rows_by_tvg.setdefault(tvg_id, set()).add(catalog_identities[row["id"]])
    output = {}
    for stream_id, raw_tvg_id, stream_name in Stream.objects.select_for_update().filter(
        pk__in=stream_ids,
    ).values_list(
        "pk", "tvg_id", "name",
    ):
        tvg_id = valid_tvg_id(raw_tvg_id)
        owner_assignments = assigned_by_stream.get(stream_id, set())
        if len(owner_assignments) > 1:
            output[stream_id] = ("epg_conflict",)
            continue
        resolved, state = resolve_epg_evidence(
            assigned=next(iter(owner_assignments)) if owner_assignments else None,
            tvg=rows_by_tvg.get(tvg_id, set()) if tvg_id else (),
            name=(
                rows_by_name.get((stream_name or "").strip().casefold(), frozenset())
                if identity is not None and not tvg_id else ()
            ),
        )
        output[stream_id] = (
            resolved if state == "known"
            else ("epg_conflict",) if state == "conflict"
            else None
        )
    return output


def _revalidate_schedule_identity(action, catalog):
    identity = action.epg_identity
    if not is_schedule_identity(identity):
        return False
    from .epg_equivalence import compare_tvg_id_pairs

    catalog_by_tvg = {
        (row.get("tvg_id") or "").strip().casefold(): row
        for row in catalog
        if isinstance(row.get("tvg_id"), str) and row["tvg_id"].strip()
    }
    tvg_ids = identity[1]
    if any(tvg_id not in catalog_by_tvg for tvg_id in tvg_ids):
        return False
    resolved = compare_tvg_id_pairs(
        (tvg_ids,), catalog_by_tvg, datetime.now(dt_timezone.utc),
        getattr(action, "authorized_equivalence_sources", ()),
    )
    return bool(tvg_ids) and all(resolved.get(tvg_id) == identity for tvg_id in tvg_ids)


def _merge_channel(action, ownership_state):
    from apps.channels.models import Channel, ChannelProfileMembership, ChannelStream

    # Repeat immediately before each delete so a later action cannot make a
    # previously checked candidate unsafe within the same run.
    _validate_merge(action, ownership_state)
    survivor = Channel.objects.get(pk=action.survivor_id)
    redundant = Channel.objects.get(pk=action.redundant_id)
    survivor.channel_group_id = action.group_id
    if action.survivor_number_after is not None:
        survivor.channel_number = action.survivor_number_after
    survivor.save(update_fields=("channel_group", "channel_number"))
    existing_streams = set(ChannelStream.objects.filter(
        channel=survivor
    ).values_list("stream_id", flat=True))
    for stream_id in ChannelStream.objects.filter(channel=redundant).values_list(
        "stream_id", flat=True
    ):
        if stream_id not in existing_streams:
            ChannelStream.objects.create(
                channel=survivor, stream_id=stream_id,
                order=action.stream_ids.index(stream_id),
            )
    for membership in ChannelProfileMembership.objects.filter(channel=redundant):
        current = ChannelProfileMembership.objects.filter(
            channel=survivor, channel_profile_id=membership.channel_profile_id
        ).first()
        if current:
            if current.enabled != membership.enabled:
                raise RuntimeError("fusion aborted: profile membership changed after planning")
            membership.delete()
        else:
            # QuerySet.update avoids post_save receivers that auto-provision
            # profile memberships for a channel and could race this transfer.
            ChannelProfileMembership.objects.filter(pk=membership.pk).update(
                channel_id=survivor.pk
            )
    redundant.delete()


def _read_optional_bytes(path):
    try:
        with open(path, "rb") as handle:
            return handle.read()
    except FileNotFoundError:
        return None


def _restore_optional_bytes(path, contents):
    try:
        if contents is None:
            if os.path.exists(path):
                os.remove(path)
            return
        temporary = path + ".restore"
        with open(temporary, "wb") as handle:
            handle.write(contents)
        os.replace(temporary, path)
    except Exception:
        logger.exception("automap-channelarr: failed to restore mapping state after a rolled-back fusion")


def _sync_streams(channel, stream_ids):
    from apps.channels.models import ChannelStream

    existing = {cs.stream_id: cs for cs in ChannelStream.objects.filter(channel=channel)}
    for stream_id, cs in existing.items():
        if stream_id not in stream_ids:
            cs.delete()
    for order, stream_id in enumerate(stream_ids):
        cs = existing.get(stream_id)
        if cs is None:
            ChannelStream.objects.create(channel=channel, stream_id=stream_id, order=order)
        elif cs.order != order:
            cs.order = order
            cs.save(update_fields=["order"])


def _clear_rerun_request(rerun_path):
    """Remove the rerun marker; True when one was present."""
    try:
        os.remove(rerun_path)
        return True
    except OSError:
        return False


def _locked_execute(settings, log, context, dry_run, triggered_by):
    try:
        data_dir = _data_dir(context)
        rerun_path = os.path.join(data_dir, _RERUN_FILENAME)
        fh = open(os.path.join(data_dir, _LOCK_FILENAME), "w")
    except OSError as e:
        return {"status": "error", "message": f"Could not open lock file: {e}"}
    try:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            if dry_run:
                return {
                    "status": "success",
                    "message": "Another Automap Channelarr run is already in progress, skipping.",
                }
            # Ask the running instance to go again once it finishes, so streams
            # from a later M3U refresh are not left unmapped until the next one.
            try:
                open(rerun_path, "w").close()
            except OSError:
                pass
            return {
                "status": "success",
                "message": "Another Automap Channelarr run is in progress, "
                           "it will run again when done.",
            }
        _clear_rerun_request(rerun_path)
        result = _execute(settings, log, context, dry_run, triggered_by)
        while not dry_run and _clear_rerun_request(rerun_path):
            log.info("automap-channelarr: rerun requested by an overlapping trigger")
            result = _execute(settings, log, context, dry_run, "rerun")
        return result
    finally:
        try:
            fcntl.flock(fh, fcntl.LOCK_UN)
        except Exception:
            pass
        fh.close()


# ---------------------------------------------------------------------------
# Plugin class
# ---------------------------------------------------------------------------

class Plugin:
    name = "Automap Channelarr"
    version = "0.4.2"
    description = (
        "Deterministic rule-based channel mapper: pools each M3U group's streams "
        "by normalized name and lays them out as channels from a configured "
        "start number. Event groups become schedule-ordered, self-cleaning "
        "channel blocks. Replaces the built-in automapper."
    )
    author = "Megamannen"

    fields = [
        {
            "id": "auto_run",
            "label": "Run automatically after each M3U refresh",
            "type": "boolean",
            "default": False,
        },
        {
            "id": "rules_info",
            "label": "Rules",
            "type": "info",
            "description": (
                "One rule per line: 'Group = start'. Pool several groups into one "
                "block with ';' ('Sports; Sport HD = 100'). Restrict a group to one "
                "M3U account with 'Account/Group = 100'. Append '-> Name' to place "
                "the channels in that channel group ('Sports = 100 -> My Sports'), "
                "created if missing. Lines starting with # are comments. Disable "
                "the built-in auto channel sync on these groups."
            ),
        },
        {
            "id": "rules",
            "label": "Rules",
            "type": "text",
            "default": "",
            "placeholder": "# Sports; Sport HD = 100\n# News = 200\n# ProviderX/Kids = 300",
        },
        {
            "id": "group_by_normalized_name",
            "label": "Group streams exclusively by normalized name",
            "type": "boolean",
            "default": False,
            "help_text": (
                "Enable this option if your IPTV providers use shared, generic or "
                "inconsistent TVG-IDs. Streams will be grouped exclusively by "
                "normalized name, avoiding accidental channel merges caused by "
                "incorrect TVG-IDs."
            ),
        },
        {
            "id": "grouping_mode",
            "label": "Channel grouping mode",
            "type": "select",
            "default": "original",
            "options": [
                {"value": "original", "label": "Original"},
                {"value": "name", "label": "Normalized name"},
                {"value": "epg_identity_name", "label": "EPG identity + name"},
            ],
        },
        {
            "id": "authorized_equivalence_sources",
            "label": "Authorized XMLTV equivalence sources",
            "type": "text",
            "default": "",
            "placeholder": "# source-id:origin-sha256",
            "help_text": (
                "Optional grants for dispatcharr-equivalent-ids-v1 declarations. "
                "One source-id:origin-sha256 per line; empty by default. "
                "The origin digest is SHA-256 of source_type, NUL, and the trimmed "
                "EPG source URL. The numeric EPG source ID prevents a replacement "
                "source from inheriting the grant."
            ),
        },
        {
            "id": "extra_tokens",
            "label": "Strip tokens",
            "type": "string",
            "default": "",
            "placeholder": "RAW; VIP; Multi",
            "help_text": (
                "Extra tokens removed from names before grouping, separated by ';'. "
                "Also used for event titles when Event strip tokens is empty. "
                "4K, UHD, FHD, HD, SD, 2160p, 1080p/i, 720p, 576p/i, 480p/i, "
                "HEVC, H265 and 50FPS are always removed, and so are '(N)' / "
                "'(X)' tags on regular channels."
            ),
        },
        {
            "id": "max_quality",
            "label": "Preferred max quality",
            "type": "select",
            "default": "unlimited",
            "options": [
                {"value": "unlimited", "label": "Unlimited"},
                {"value": "fhd", "label": "FHD"},
                {"value": "hd", "label": "HD"},
                {"value": "sd", "label": "SD"},
            ],
            "help_text": (
                "Streams marked above this quality are left out of channels - "
                "unless they are all a channel has. Saves bandwidth by skipping "
                "e.g. 4K when an FHD stream exists. Applies to event channels too."
            ),
        },
        {
            "id": "orphan_grace_days",
            "label": "Orphan grace period (days)",
            "type": "number",
            "default": 7,
            "help_text": (
                "A mapped channel whose streams disappear from the provider is "
                "deleted only after being gone this many days in a row. "
                "0 deletes immediately. Event channels are deleted at once."
            ),
        },
        {
            "id": "event_rules_info",
            "label": "Event rules",
            "type": "info",
            "description": (
                "Same syntax as Rules, for groups of one-off events ('00:55 NFL: "
                "Cowboys - Eagles 27/10'). Start time and date are parsed from each "
                "stream name; events become channels sorted by start time and are "
                "removed after they have started. A group may appear in Rules or "
                "Event rules, not both."
            ),
        },
        {
            "id": "event_rules",
            "label": "Event rules",
            "type": "text",
            "default": "",
            "placeholder": "# PPV Events = 5000\n# NXT IPTV/Live Sports = 6000 -> Events",
        },
        {
            "id": "event_strip_tokens",
            "label": "Event strip tokens",
            "type": "string",
            "default": "",
            "placeholder": "NXTSE; Viaplay SE; Disney SE",
            "help_text": (
                "Tokens removed from event titles, separated by ';'. Empty uses "
                "Strip tokens. 4K, UHD, FHD, HD, SD, 2160p, 1080p/i, 720p, "
                "576p/i, 480p/i, HEVC, H265 and 50FPS are always removed."
            ),
        },
        {
            "id": "event_as_is",
            "label": "Event as is",
            "type": "string",
            "default": "",
            "placeholder": "RedZone; Big Fight Night",
            "help_text": (
                "Event streams whose name contains any of these ';'-separated "
                "texts (case-insensitive) keep their stream name as channel name: "
                "no stripping, no name template. The start time is still read "
                "for ordering and removal."
            ),
        },
        {
            "id": "event_not",
            "label": "Event not",
            "type": "string",
            "default": "",
            "placeholder": "Replay; Highlights",
            "help_text": (
                "Event streams whose name contains any of these ';'-separated "
                "texts (case-insensitive) are skipped. Wins over Event as is."
            ),
        },
        {
            "id": "event_regex",
            "label": "Event regex",
            "type": "string",
            "default": "",
            "placeholder": r"^(?P<time>\d{1,2}:\d{2}).*?(?P<date>\d{1,2}/\d{1,2})",
            "help_text": (
                "Optional. Overrides the built-in time/date detection for event "
                "streams. Must contain a named group (?P<time>...); (?P<date>...) "
                "is optional (no date = today). Streams it does not match fall "
                "back to the built-in parser."
            ),
        },
        {
            "id": "event_name_template",
            "label": "Event name template",
            "type": "string",
            "default": DEFAULT_TEMPLATE,
            "placeholder": DEFAULT_TEMPLATE,
            "help_text": (
                "Tokens: {title}, {time} 22:00, {time12} 10:00 PM, {date} 27/10, "
                "{usdate} 10/27, {isodate} 2026-10-27, {weekday} Mon. Custom "
                "weekday names: {weekday:Man,Tis,Ons,Tor,Fre,Lor,Son} (7 names, "
                "Monday first). Times are server-local."
            ),
        },
        {
            "id": "event_lead_hours",
            "label": "Event lead time (hours before start)",
            "type": "number",
            "default": 36,
            "help_text": (
                "Events starting further ahead than this are not created yet. "
                "0 creates everything the provider publishes."
            ),
        },
        {
            "id": "event_stale_hours",
            "label": "Event removal (hours after start)",
            "type": "number",
            "default": 6,
            "help_text": (
                "An event channel is deleted this many hours after its start "
                "time, even if the provider still lists it. Checked on every run."
            ),
        },
    ]

    actions = [
        {
            "id": "run_now",
            "label": "Run Now",
            "description": "Apply the mapping rules immediately.",
            "button_label": "Run Now",
            "button_variant": "filled",
            "button_color": "blue",
            "confirm": {
                "required": True,
                "title": "Run Automap Channelarr?",
                "message": (
                    "This will create, renumber and delete channels according to "
                    "the configured rules. Run a Dry Run first if unsure."
                ),
            },
        },
        {
            "id": "dry_run",
            "label": "Dry Run",
            "description": "Compute and log every planned change without touching anything.",
            "button_label": "Dry Run",
            "button_variant": "outline",
            "button_color": "gray",
        },
        {
            "id": "m3u_refresh_hook",
            "label": "Auto Run Hook",
            "description": (
                "Fires automatically after each M3U refresh when 'Run automatically' "
                "is enabled. Clicking it manually behaves like Run Now."
            ),
            "button_label": "Trigger Hook",
            "button_variant": "subtle",
            "button_color": "gray",
            "events": ["m3u_refresh"],
        },
    ]

    def run(self, action: str, params: dict, context: dict):
        log = context.get("logger", logger)
        settings = context.get("settings", {}) or {}

        try:
            if action == "run_now":
                return _locked_execute(settings, log, context, dry_run=False, triggered_by="manual")

            if action == "dry_run":
                return _locked_execute(settings, log, context, dry_run=True, triggered_by="dry-run")

            if action == "m3u_refresh_hook":
                is_event = bool((params or {}).get("event"))
                if is_event and not settings.get("auto_run", False):
                    log.debug("automap-channelarr: m3u_refresh received but auto run is disabled")
                    return {"status": "success", "message": "Auto run disabled, skipped."}
                triggered_by = "m3u_refresh" if is_event else "manual hook"
                return _locked_execute(settings, log, context, dry_run=False, triggered_by=triggered_by)
        except Exception as e:
            log.exception(f"automap-channelarr: action '{action}' failed")
            return {"status": "error", "message": f"Run failed: {e}"}

        return {"status": "error", "message": f"Unknown action: {action}"}
