"""Channel names: normalization, grouping into Entries, and the StreamInfo
and Entry types shared with events.py. No Django imports."""

from __future__ import annotations

import re
from collections import defaultdict
import unicodedata
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlsplit

from .config import EXTRA_STRIP, NAME_QUALITY_TOKENS, QUALITY_RANKS, UNMARKED_RANK


@dataclass(frozen=True)
class StreamInfo:
    """The five facts about a stream the mapping logic depends on."""
    id: int
    name: str
    tvg_id: str | None = None
    m3u_account_id: int | None = None
    logo_url: str | None = None
    epg_identity: object | None = None
    source_identity: object | None = None
    account_enabled: bool = True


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
# Original official 0.4.2 quality markers and expression are retained for the
# default, non-diversified ordering path.
_OFFICIAL_QUALITY_RANKS = {
    "4k": 50,
    "uhd": 50,
    "2160p": 50,
    "fhd": 40,
    "1080p": 40,
    "1080i": 40,
    "hd": 30,
    "720p": 30,
    "sd": 10,
    "576p": 10,
    "576i": 10,
    "480p": 10,
    "480i": 10,
}
_OFFICIAL_QUALITY_RES = [
    (re.compile(rf"(?<![A-Za-z0-9]){re.escape(token)}(?![A-Za-z0-9])", re.IGNORECASE), rank)
    for token, rank in _OFFICIAL_QUALITY_RANKS.items()
]

# Extended quality matching is separate from name-cleaning tokens so these
# labels do not change normalization, EPG identity, or grouping.
_QUALITY_ALTERNATIVES = "|".join(
    r"[\s._:/-]+".join(re.escape(part) for part in token.split())
    for token in sorted(QUALITY_RANKS, key=len, reverse=True)
)
_QUALITY_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:"
    + _QUALITY_ALTERNATIVES
    + r")(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_TECHNICAL_SUFFIX = (
    r"(?:HEVC|H\.?265|H\.?264|HDR10?|DOLBY[._ -]?VISION|"
    r"\d{2,3}FPS|FPS\d{0,3})"
)
_QUALITY_ATTACHED_RE = re.compile(
    r"(?i)(?P<marker>(?:" + _QUALITY_ALTERNATIVES + r"))"
    r"(?:(?:[._:/-]?)" + _TECHNICAL_SUFFIX + r")*"
    r"(?:\s+\d+)?$"
)
_QUALITY_TOKEN_RANK = {
    normalized: max(
        rank for token, rank in QUALITY_RANKS.items()
        if re.sub(r"[^a-z0-9+]", "", token.casefold()) == normalized
    )
    for normalized in {
        re.sub(r"[^a-z0-9+]", "", token.casefold())
        for token in QUALITY_RANKS
    }
}
_QUALITY_SUFFIX_RE = re.compile(
    r"(?i)(HD\s*PLUS|HDPLUS|HD\+?|SD)(?:\s+\d+)?$"
)
_NAME_ONLY_MARKERS = (*NAME_QUALITY_TOKENS, *EXTRA_STRIP, "fullhd", "hd+")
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
    named = [
        (stream, _clean_epg_identity_display_name(stream.name, config.token_re)
         if config.grouping_mode == "epg_identity_name"
         else clean_display_name(stream.name, config.token_re))
        for stream in streams
    ]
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
            streams=order_streams(
                members[key], config.cap_rank, config.diversify_failover_sources,
            ),
        )
        for key in order
    )


_FULL_HD_SUFFIX_RE = re.compile(r"[\s._:/-]+FULL\s+HD\s*$", re.IGNORECASE)


def _clean_epg_identity_display_name(name, token_re):
    """Remove FULL HD as one terminal resolution marker before HD is stripped."""
    without_full_hd = _FULL_HD_SUFFIX_RE.sub("", name)
    return clean_display_name(without_full_hd, token_re)


def _build_epg_identity_entries(named, config):
    """Group identified streams by proven EPG identity, independent of name.

    Unidentified streams retain normalized-name grouping. Names therefore
    cannot block equivalent EPGs or bridge distinct identities.
    """
    identities_by_name = {}
    for stream, cleaned in named:
        identity = getattr(stream, "epg_identity", None)
        if identity:
            identities_by_name.setdefault(_epg_identity_name_key(stream, cleaned, config), set()).add(identity)

    order, members, variants, name_keys, identities, conflicts = [], {}, {}, {}, {}, {}
    for stream, cleaned in named:
        name_key = _epg_identity_name_key(stream, cleaned, config)
        identity = getattr(stream, "epg_identity", None)
        if not identity and len(identities_by_name.get(name_key, ())) == 1:
            identity = next(iter(identities_by_name[name_key]))
        key = ("epg", identity) if identity else ("name", name_key)
        if key not in members:
            order.append(key)
            members[key], variants[key], name_keys[key] = [], [], []
            identities[key] = identity
            conflicts[key] = (
                identity is None and len(identities_by_name.get(name_key, ())) > 1
            )
        members[key].append(stream)
        variants[key].append(cleaned)
        if name_key not in name_keys[key]:
            name_keys[key].append(name_key)
    return tuple(
        Entry(
            key=repr(key),
            name=pick_display_name(variants[key]),
            name_keys=tuple(name_keys[key]),
            streams=order_streams(
                members[key], config.cap_rank, config.diversify_failover_sources,
            ),
            epg_identity=identities[key],
            epg_conflict=conflicts[key],
        )
        for key in order
    )


def _epg_identity_name_key(stream, cleaned_name, config):
    """Normalize epg_identity_name labels consistently before identity checks."""
    raw_without_suffix = _FULL_HD_SUFFIX_RE.sub("", stream.name)
    raw_cleaned = _strip_country_markers(raw_without_suffix)
    raw_cleaned = config.token_re.sub(" ", raw_cleaned)
    # HD is consumed from FULL HD by the general token rule. Keep FULL as a
    # legitimate terminal word, while the paired FULL HD suffix was already
    # removed from raw_without_suffix above.
    if re.search(r"(?i)[\s._:/-]+FULL\s+HD\s*$", stream.name):
        raw_cleaned = re.sub(r"(?i)[\s._:/-]+FULL\s*$", "", raw_cleaned)
    raw_cleaned = _PAREN_TAG_RE.sub(" ", raw_cleaned)
    raw_cleaned = _finish_cleaning(raw_without_suffix, raw_cleaned)
    folded = "".join(
        character for character in unicodedata.normalize("NFKD", raw_cleaned)
        if not unicodedata.combining(character)
    )
    normalized = normalize_key(folded)
    if re.search(r"(?i)[\s._:/-]+FULL\s*$", raw_without_suffix):
        return normalized
    return normalize_name_only_key(folded)


def _strip_country_markers(name):
    prefix = _COUNTRY_PREFIX_RE.match(name)
    if prefix and prefix.group(1).upper() in _COUNTRY_CODES:
        return name[prefix.end():]
    return name


def order_streams(streams, cap_rank, diversify=False):
    """Order by quality and optionally round-robin distinct active sources."""
    by_quality = defaultdict(list)
    for stream in streams:
        by_quality[detect_quality(stream.name, extended=diversify)].append(stream)

    if not diversify:
        ranked = [
            (stream, quality)
            for quality in sorted(by_quality, reverse=True)
            for stream in sorted(
                by_quality[quality],
                key=lambda item: (item.m3u_account_id or 0, item.id),
            )
        ]
        return tuple(stream for stream, _rank in apply_quality_cap(ranked, cap_rank))

    ranked = []
    for enabled in (True, False):
        groups = defaultdict(list)
        for quality in sorted(by_quality, reverse=True):
            for stream in by_quality[quality]:
                if stream.account_enabled is not enabled:
                    continue
                identity = stream.source_identity
                # Missing/uncertain identity must never accidentally collapse
                # streams into one source bucket.
                key = identity if identity is not None else ("unknown", stream.id)
                groups[key].append((stream, quality))

        for source_streams in groups.values():
            source_streams.sort(key=lambda item: (
                -item[1], item[0].m3u_account_id or 0, item[0].id,
            ))

        round_index = 0
        while True:
            selected = [
                source_streams[round_index]
                for source_streams in groups.values()
                if round_index < len(source_streams)
            ]
            if not selected:
                break
            selected.sort(key=lambda item: (
                -item[1], item[0].m3u_account_id or 0, item[0].id,
            ))
            ranked.extend(selected)
            round_index += 1

    return tuple(stream for stream, _rank in apply_quality_cap(ranked, cap_rank))


def source_identity(url, original_stream_id, resolve_host):
    """Build a credential-independent source key. resolve_host is a per-run
    cached resolver supplied by the plugin snapshot reader."""
    try:
        parsed = urlsplit(url or "")
        original_stream_id = _original_stream_id(
            original_stream_id, parsed.path,
        )
        if original_stream_id is None:
            return None
        hostname = (parsed.hostname or "").rstrip(".").casefold()
        if not hostname:
            return None
        try:
            port = parsed.port
        except ValueError:
            return None
        if port is None:
            port = 443 if parsed.scheme.casefold() == "https" else 80
        ip = resolve_host(hostname)
        host_key = ("ip", ip) if ip else ("host", hostname)
        return host_key, port, original_stream_id
    except (TypeError, ValueError):
        return None


def _original_stream_id(value, path):
    """Prefer the provider ID; otherwise accept only a terminal media ID."""
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return str(value)
    if isinstance(value, str) and value.strip().isdigit() and int(value.strip()) > 0:
        return str(int(value.strip()))
    match = re.search(r"(?:^|/)([0-9]+)\.(?:ts|m3u8)$", path or "", re.IGNORECASE)
    if match and int(match.group(1)) > 0:
        return str(int(match.group(1)))
    # M3U credential paths observed in production end in /user/password/id.
    # Accept a bare numeric final segment only when two preceding segments
    # exist, so unrelated one-segment numeric URLs are left independent.
    match = re.fullmatch(r"/(?!live(?:/|$))[^/]+/[^/]+/([0-9]+)", path or "", re.IGNORECASE)
    if match and int(match.group(1)) > 0:
        return str(int(match.group(1)))
    return None


def name_matches(name, fragments):
    """True when the name contains any of the fragments (case-insensitive)."""
    lowered = name.lower()
    return any(fragment in lowered for fragment in fragments)


def detect_quality(name, extended=False):
    """Highest quality rank found in the raw name, or the unmarked rank."""
    if not extended:
        best = None
        for pattern, rank in _OFFICIAL_QUALITY_RES:
            if pattern.search(name):
                if best is None or rank > best:
                    best = rank
        return best if best is not None else UNMARKED_RANK

    best = None
    for match in _QUALITY_TOKEN_RE.finditer(name):
        rank = _quality_token_rank(match.group(0))
        if rank is not None and (best is None or rank > best):
            best = rank

    # Provider labels may append the full quality marker directly to the name,
    # followed by known technical tags and/or a separated channel number.
    attached = _QUALITY_ATTACHED_RE.search(name)
    if attached and attached.start("marker") > 0 and (
        name[attached.start("marker") - 1].isupper()
        or name[attached.start("marker") - 1].isdigit()
    ):
        rank = _quality_token_rank(attached.group("marker"))
        if rank is not None and (best is None or rank > best):
            best = rank

    # Also support simple attached HD/HD+/SD labels before a separated number.
    suffix = _QUALITY_SUFFIX_RE.search(name)
    if suffix and suffix.start() > 0 and (
        name[suffix.start() - 1].isupper() or name[suffix.start() - 1].isdigit()
    ):
        rank = _quality_token_rank(suffix.group(1))
        if best is None or rank > best:
            best = rank
    return best if best is not None else UNMARKED_RANK


def _quality_token_rank(token):
    normalized = re.sub(r"[^a-z0-9+]", "", token.casefold())
    return _QUALITY_TOKEN_RANK.get(normalized)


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
