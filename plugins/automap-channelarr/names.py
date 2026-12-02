"""Channel names: normalization, grouping into Entries, and the StreamInfo
and Entry types shared with events.py. No Django imports."""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime

from .config import EXTRA_STRIP, QUALITY_RANKS, UNMARKED_RANK


@dataclass(frozen=True)
class StreamInfo:
    """The five facts about a stream the mapping logic depends on."""
    id: int
    name: str
    tvg_id: str | None = None
    m3u_account_id: int | None = None
    logo_url: str | None = None
    epg_identity: object | None = None
    epg_conflict: bool = False


@dataclass(frozen=True)
class Entry:
    """One would-be channel. Channel and event pools produce the same shape."""
    key: str  # grouping key, unique within its pool
    name: str  # channel name to apply
    name_keys: tuple  # names an existing channel may be claimed by
    streams: tuple  # StreamInfo in failover order, after the quality cap
    start_dt: datetime | None = None  # events only
    epg_identity: object | None = None
    epg_conflict: bool = False


# ISO 3166-1 alpha-2 and alpha-3 codes. Only these count as country prefixes
# and suffixes, so 'Nick JR' and 'Disney XD' keep their endings. 'TV' (Tuvalu)
# is left out - it is a common real suffix. 'UK' is not ISO (the UK is 'GB')
# but is far more common in playlists.
_COUNTRY_CODES = frozenset((
    "AD AE AF AG AI AL AM AO AQ AR AS AT AU AW AX AZ BA BB BD BE BF BG BH "
    "BI BJ BL BM BN BO BQ BR BS BT BV BW BY BZ CA CC CD CF CG CH CI CK CL "
    "CM CN CO CR CU CV CW CX CY CZ DE DJ DK DM DO DZ EC EE EG EH ER ES ET "
    "FI FJ FK FM FO FR GA GB GD GE GF GG GH GI GL GM GN GP GQ GR GS GT GU "
    "GW GY HK HM HN HR HT HU ID IE IL IM IN IO IQ IR IS IT JE JM JO JP KE "
    "KG KH KI KM KN KP KR KW KY KZ LA LB LC LI LK LR LS LT LU LV LY MA MC "
    "MD ME MF MG MH MK ML MM MN MO MP MQ MR MS MT MU MV MW MX MY MZ NA NC "
    "NE NF NG NI NL NO NP NR NU NZ OM PA PE PF PG PH PK PL PM PN PR PS PT "
    "PW PY QA RE RO RS RU RW SA SB SC SD SE SG SH SI SJ SK SL SM SN SO SR "
    "SS ST SV SX SY SZ TC TD TF TG TH TJ TK TL TM TN TO TR TT TW TZ UA "
    "UG UK UM US UY UZ VA VC VE VG VI VN VU WF WS YE YT ZA ZM ZW "
    "ABW AFG AGO AIA ALA ALB AND ARE ARG ARM ASM ATA ATF ATG AUS AUT AZE "
    "BDI BEL BEN BES BFA BGD BGR BHR BHS BIH BLM BLR BLZ BMU BOL BRA BRB "
    "BRN BTN BVT BWA CAF CAN CCK CHE CHL CHN CIV CMR COD COG COK COL COM "
    "CPV CRI CUB CUW CXR CYM CYP CZE DEU DJI DMA DNK DOM DZA ECU EGY ERI "
    "ESH ESP EST ETH FIN FJI FLK FRA FRO FSM GAB GBR GEO GGY GHA GIB GIN "
    "GLP GMB GNB GNQ GRC GRD GRL GTM GUF GUM GUY HKG HMD HND HRV HTI HUN "
    "IDN IMN IND IOT IRL IRN IRQ ISL ISR ITA JAM JEY JOR JPN KAZ KEN KGZ "
    "KHM KIR KNA KOR KWT LAO LBN LBR LBY LCA LIE LKA LSO LTU LUX LVA MAC "
    "MAF MAR MCO MDA MDG MDV MEX MHL MKD MLI MLT MMR MNE MNG MNP MOZ MRT "
    "MSR MTQ MUS MWI MYS MYT NAM NCL NER NFK NGA NIC NIU NLD NOR NPL NRU "
    "NZL OMN PAK PAN PCN PER PHL PLW PNG POL PRI PRK PRT PRY PSE PYF QAT "
    "REU ROU RUS RWA SAU SDN SEN SGP SGS SHN SJM SLB SLE SLV SMR SOM SPM "
    "SRB SSD STP SUR SVK SVN SWE SWZ SXM SYC SYR TCA TCD TGO THA TJK TKL "
    "TKM TLS TON TTO TUN TUR TUV TWN TZA UGA UKR UMI URY USA UZB VAT VCT "
    "VEN VGB VIR VNM VUT WLF WSM YEM ZAF ZMB ZWE"
).split())

_COUNTRY_PREFIX_RE = re.compile(r"^\s*([A-Za-z]{2,3})\s*[:|]\s*")
# Trailing country code: uppercase only ('TV4 SE', 'Kanal 5 | SWE'), to avoid
# eating ordinary short words.
_COUNTRY_SUFFIX_RE = re.compile(r"[\s:|\-–—.,]+([A-Z]{2,3})\s*$")
_EDGE_TRIM = " \t-–—:|.,/"
# Bracket pairs left empty, or holding only separators, after token removal,
# e.g. 'TNT 1 ( )', 'TNT 1 ( / )'.
_EMPTY_BRACKETS_RE = re.compile(r"\([^\w()]*\)|\[[^\w\[\]]*\]")
# Numbered or lettered provider tags on regular channels: 'TV4 (1)', 'TV4 (B)'.
_PAREN_TAG_RE = re.compile(r"\(\s*(?:\d+|[A-Za-z])\s*\)")
# tvg-id placeholders that mean "no tvg-id".
_TVG_ID_PLACEHOLDERS = frozenset((
    "0", "default", "ext", "generic", "n/a", "na", "none", "null",
    "undefined", "unknown",
))
_QUALITY_RES = [
    (re.compile(rf"(?<![A-Za-z0-9]){re.escape(token)}(?![A-Za-z0-9])", re.IGNORECASE), rank)
    for token, rank in QUALITY_RANKS.items()
]
_NAME_ONLY_MARKERS = (*QUALITY_RANKS, *EXTRA_STRIP, "fullhd", "hd+")
_NAME_ONLY_TRAILING_MARKER_RE = re.compile(
    r"(?:[\s._:/-]*)(?:"
    + "|".join(
        re.escape(token)
        for token in sorted(_NAME_ONLY_MARKERS, key=len, reverse=True)
    )
    + r")\s*$",
    re.IGNORECASE,
)
_NAME_ONLY_TRAILING_FULL_RE = re.compile(r"[\s._:/-]+FULL\s*$", re.IGNORECASE)
_NAME_ONLY_TRAILING_NUMBER_RE = re.compile(
    r"^(?P<base>.*?)(?P<separator>[\s._:/-]+)(?P<number>\d+)$"
)
_NAME_ONLY_HD_PLUS_RE = re.compile(
    r"HD\+(?=(?:[\s._:/-]+\d+)?\s*$)", re.IGNORECASE
)


def build_channel_entries(streams, config):
    """Group a pool's streams into Entries by normalized name, merging names
    that share a tvg-id unless name-only grouping is enabled, in provider
    order of first appearance."""
    named = [(stream, clean_display_name(stream.name, config.token_re)) for stream in streams]
    if config.grouping_mode == "epg_identity_name":
        return _build_epg_identity_entries(named, config)
    if config.group_by_normalized_name or config.grouping_mode == "name":
        grouping_keys = [
            _normalize_name_only_stream_key(stream, cleaned, config.token_re)
            for stream, cleaned in named
        ]
        group_of = {key: key for key in grouping_keys}
    else:
        group_of = merge_keys_by_tvg_id(
            (normalize_key(cleaned), stream.tvg_id) for stream, cleaned in named
        )
    order = []
    members = {}
    variants = {}
    name_keys = {}
    for index, (stream, cleaned) in enumerate(named):
        name_key = (
            grouping_keys[index]
            if config.group_by_normalized_name
            else normalize_key(cleaned)
        )
        key = group_of[name_key]
        if key not in members:
            order.append(key)
            members[key], variants[key], name_keys[key] = [], [], []
        members[key].append(stream)
        variants[key].append(cleaned)
        if name_key not in name_keys[key]:
            name_keys[key].append(name_key)
    return tuple(
        Entry(
            key=key,
            name=pick_display_name(variants[key]),
            name_keys=tuple(name_keys[key]),
            streams=order_streams(members[key], config.cap_rank),
        )
        for key in order
    )


def _build_epg_identity_entries(named, config):
    """Group by proven identity first; use names only among unresolved streams.

    An unresolved stream may join an identity group by name only when that
    name points to exactly one proven identity. Ambiguous names remain in an
    unresolved name group and cannot bridge identities.
    """
    identities_by_name = {}
    ambiguous_names = set()
    for stream, cleaned in named:
        identity = getattr(stream, "epg_identity", None)
        if identity is not None and not getattr(stream, "epg_conflict", False):
            identities_by_name.setdefault(normalize_name_only_key(cleaned), set()).add(identity)
    ambiguous_names = {
        name for name, identities in identities_by_name.items() if len(identities) > 1
    }

    # Keep the existing secondary behavior among unresolved streams: exact
    # normalized names may group streams with different or missing raw IDs,
    # and identical unresolved raw IDs may group across provider labels. Do not
    # connect a raw ID through a name already known to represent several EPG
    # identities; ambiguous-name groups stay isolated from both identities.
    unknown_parent = {}

    def find_unknown(index):
        parent = unknown_parent[index]
        while parent != index:
            unknown_parent[index] = unknown_parent[parent]
            index = unknown_parent[index]
            parent = unknown_parent[index]
        return index

    def union_unknown(left, right):
        left_root, right_root = find_unknown(left), find_unknown(right)
        if left_root != right_root:
            unknown_parent[max(left_root, right_root)] = min(left_root, right_root)

    unknown_by_name = {}
    unknown_by_tvg = {}
    for index, (stream, cleaned) in enumerate(named):
        if (
            getattr(stream, "epg_conflict", False)
            or getattr(stream, "epg_identity", None) is not None
        ):
            continue
        name_key = normalize_name_only_key(cleaned)
        compatible = identities_by_name.get(name_key, set())
        if len(compatible) == 1:
            continue
        unknown_parent[index] = index
        previous = unknown_by_name.setdefault(name_key, index)
        union_unknown(index, previous)
        if not compatible:
            raw_tvg_id = valid_tvg_id(getattr(stream, "tvg_id", None))
            if raw_tvg_id:
                previous = unknown_by_tvg.setdefault(raw_tvg_id, index)
                union_unknown(index, previous)

    buckets = {}
    order = []
    for index, (stream, cleaned) in enumerate(named):
        name_key = normalize_name_only_key(cleaned)
        identity = getattr(stream, "epg_identity", None)
        if getattr(stream, "epg_conflict", False):
            key = ("conflict", index)
        elif identity is not None:
            key = ("epg", identity)
        else:
            compatible = identities_by_name.get(name_key, set())
            if len(compatible) == 1:
                key = ("epg", next(iter(compatible)))
            else:
                key = ("unknown", find_unknown(index))
        if key not in buckets:
            order.append(key)
            buckets[key] = ([], [], [])
        streams, variants, name_keys = buckets[key]
        streams.append(stream)
        variants.append(cleaned)
        if name_key not in name_keys:
            name_keys.append(name_key)

    return tuple(
        Entry(
            key=repr(key), name=pick_display_name(buckets[key][1]),
            name_keys=tuple(buckets[key][2]),
            streams=order_streams(buckets[key][0], config.cap_rank),
            epg_identity=key[1] if key[0] == "epg" else None,
            epg_conflict=(key[0] == "conflict" or (
                key[0] == "unknown"
                and any(name in ambiguous_names for name in buckets[key][2])
            )),
        )
        for key in order
    )


def order_streams(streams, cap_rank):
    """Failover order: quality rank, then account, then stream id; then the
    quality cap."""
    ranked = sorted(
        ((stream, detect_quality(stream.name)) for stream in streams),
        key=lambda sr: (-sr[1], sr[0].m3u_account_id or 0, sr[0].id),
    )
    return tuple(stream for stream, _rank in apply_quality_cap(ranked, cap_rank))


def name_matches(name, fragments):
    """True when the name contains any of the fragments (case-insensitive)."""
    lowered = name.lower()
    return any(fragment in lowered for fragment in fragments)


def detect_quality(name):
    """Highest quality rank found in the raw name, or the unmarked rank."""
    best = None
    for pattern, rank in _QUALITY_RES:
        if pattern.search(name):
            if best is None or rank > best:
                best = rank
    return best if best is not None else UNMARKED_RANK


def clean_display_name(name, token_re):
    """Strip country prefix/suffix, quality tokens and '(N)'/'(X)' tags, keep
    original casing/spacing."""
    cleaned = name
    prefix = _COUNTRY_PREFIX_RE.match(name)
    if prefix and prefix.group(1).upper() in _COUNTRY_CODES:
        cleaned = name[prefix.end():]
    cleaned = token_re.sub(" ", cleaned)
    cleaned = _PAREN_TAG_RE.sub(" ", cleaned)
    return _finish_cleaning(name, cleaned)


def clean_event_title(name, token_re):
    """clean_display_name minus the country-prefix strip: a league tag like
    'NFL:' is indistinguishable from a country prefix and must survive."""
    return _finish_cleaning(name, token_re.sub(" ", name))


def _finish_cleaning(name, cleaned):
    cleaned = _EMPTY_BRACKETS_RE.sub(" ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(_EDGE_TRIM)
    match = _COUNTRY_SUFFIX_RE.search(cleaned)
    if match and match.group(1) in _COUNTRY_CODES:
        without_suffix = cleaned[: match.start()].strip(_EDGE_TRIM)
        if without_suffix:
            cleaned = without_suffix
    return cleaned if cleaned else name.strip()


def normalize_key(cleaned_name):
    """Grouping key: lower-cased, all non-alphanumerics removed (unicode-aware)."""
    key = "".join(ch for ch in cleaned_name.lower() if ch.isalnum())
    return key if key else cleaned_name.lower().strip()


def normalize_name_only_key(cleaned_name):
    """Normalize a grouping name and strip attached technical suffixes.

    This deliberately applies only to the opt-in name-only grouping path.
    Markers are removed only from terminal suffixes, including before a
    separated numeric channel label, which is retained. Marker-like text inside
    a name remains part of the key. The display name is never changed here.
    """
    candidate = _strip_name_only_trailing_markers(cleaned_name)

    # A resolution marker can precede a separated numeric channel label.
    # Strip markers from the prefix while retaining the complete number.
    number = _NAME_ONLY_TRAILING_NUMBER_RE.match(candidate)
    if number:
        prefix = number.group("base")
        normalized_prefix = _strip_name_only_trailing_markers(prefix)
        if normalized_prefix != prefix:
            candidate = normalized_prefix + number.group("number")

    return normalize_key(candidate or cleaned_name)


def _strip_name_only_trailing_markers(value):
    candidate = value
    while True:
        match = _NAME_ONLY_TRAILING_MARKER_RE.search(candidate)
        if match is None:
            match = _NAME_ONLY_TRAILING_FULL_RE.search(candidate)
        if match is None:
            break
        base = candidate[:match.start()].rstrip(_EDGE_TRIM)
        if base == candidate or not base:
            break
        candidate = base
    return candidate


def _normalize_name_only_stream_key(stream, cleaned_name, token_re):
    """Handle HD+ before the legacy cleaner can consume only its HD part."""
    raw_without_hd_plus = _NAME_ONLY_HD_PLUS_RE.sub("", stream.name)
    if raw_without_hd_plus != stream.name:
        cleaned_without_marker = clean_display_name(raw_without_hd_plus, token_re)
        if cleaned_without_marker:
            cleaned_name = cleaned_without_marker
    return normalize_name_only_key(cleaned_name)


def valid_tvg_id(tvg_id):
    """Lower-cased, meaningful TVG-ID; generic placeholders are not evidence."""
    value = (tvg_id or "").strip().lower()
    return value if value and value not in _TVG_ID_PLACEHOLDERS else None


def merge_keys_by_tvg_id(pairs):
    """Map each name key to its group key. Name keys sharing a valid tvg-id are
    merged, transitively. `pairs` is (name_key, tvg_id) in provider order; a
    group is keyed by its first-appearing name key, so unmerged names keep
    their own key."""
    position = {}
    group_of = {}
    group_by_tvg = {}
    for name_key, tvg_id in pairs:
        position.setdefault(name_key, len(position))
        group = group_of.setdefault(name_key, name_key)
        tvg = valid_tvg_id(tvg_id)
        if tvg is None:
            continue
        other = group_by_tvg.setdefault(tvg, group)
        if other == group:
            continue
        keep, drop = sorted((group, other), key=position.get)
        group_of = {k: keep if g == drop else g for k, g in group_of.items()}
        group_by_tvg = {t: keep if g == drop else g for t, g in group_by_tvg.items()}
    return group_of


def pick_display_name(variants):
    """Most frequent cleaned variant; ties broken by shortest, then lexicographic."""
    counts = Counter(variants)
    return min(counts.items(), key=lambda kv: (-kv[1], len(kv[0]), kv[0]))[0]


def apply_quality_cap(streams_with_rank, cap_rank):
    """Drop streams marked above the cap unless nothing else would remain.
    Unmarked streams are never dropped."""
    if cap_rank is None:
        return streams_with_rank
    kept = [sr for sr in streams_with_rank if sr[1] <= max(cap_rank, UNMARKED_RANK)]
    return kept if kept else streams_with_rank
