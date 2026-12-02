# Automap Channelarr

A Dispatcharr plugin that maps M3U groups to channel-number blocks with
deterministic, rule-based logic. It replaces the built-in automapper
(auto channel sync) for the groups you configure.

No curated channel databases, no fuzzy matching, no network access: streams are
pooled by a normalized name or a shared `tvg-id`, and each pool becomes exactly
one channel at a predictable number.

By default, streams with different normalized names but the same valid
`tvg-id` are also merged. Enable **Group streams exclusively by normalized
name** to ignore TVG-IDs for grouping; this is useful when providers reuse
generic, shared or incorrect IDs. Streams from different providers and quality
levels still group when their normalized names match. Empty IDs and the
`null`/`undefined` placeholders are already ignored by the default algorithm.

Groups of one-off events (`20:30 Bundesliga: Bayern - Dortmund 27/10`) get their own
rules: each event becomes a channel ordered by start time and is removed once
it is over. See [Event rules](#event-rules).

## What it does

For each configured group, on every run:

1. **Pools** all non-stale streams in the group - from every M3U account,
   unless the rule is account-qualified. Two providers' `ZDF` streams become
   one channel with both streams attached, ordered for failover.
2. **Normalizes** each stream name into a grouping key: country prefix removed
   (`DE:`, `DEU |`), trailing uppercase country code removed (`RTL DE`,
   `Sat.1 | DEU`), quality and codec markers removed (4K, UHD, FHD, HD, SD,
   2160p, 1080p/i, 720p, 576p/i, 480p/i, HEVC, H265, 50FPS, plus your own
   tokens), numbered or lettered tags removed (`(1)`, `(B)`), empty brackets
   removed, lower-cased, punctuation and whitespace stripped.
   `DE: Pro 7 FHD`, `Pro7 DE (2)` and `pro7 hd` all become `pro7`. See
   [Country codes](#country-codes) for what counts as a code.
   By default, names whose streams share a valid `tvg-id` are merged into one
   key, so `ZDF DE` and `ZDF Deutschland` with the same `tvg-id` become one
   channel. A blank `tvg-id`, `null` or `undefined` is already ignored. Enable
   **Group streams exclusively by normalized name** to disable ID-based merging;
   equal normalized names still group across providers and qualities.
3. **Creates one channel per key**, numbered upward from the rule's start
   number in provider playlist order. The display name is the cleaned original
   (`Pro 7`), picked as the most frequent variant among the pooled streams.
4. **Keeps runs stable**: existing channels keep their number and identity
   forever. New names get the lowest free number in the block. Numbers held by
   channels the plugin does not own are skipped and reported, never stolen.
5. **Syncs streams and EPG** on every run: the channel's stream list is made to
   exactly match the pool, ordered 4K/UHD/2160p > FHD/1080p > HD/720p >
   unmarked > SD/576p/480p; `tvg-id` and EPG linkage follow the best stream.
   The display name, logo, and group are set at creation and never
   overwritten, so manual edits stick.
6. **Deletes orphans carefully**: a channel whose streams disappear from the
   provider is deleted only after staying gone for the configured grace period
   (default 7 days). If the key reappears first, the timer resets.

## Rules

One rule per line in the **Rules** setting:

```
# comments and blank lines are ignored
Sport; Sport HD = 100
Nachrichten = 200
ProviderX/Kinder = 300
Filme = 400 -> Meine Filme
```

- `Group = start` - map one M3U group to a block starting at that number.
- `Group A; Group B = start` - pool several groups into one block.
- `Account/Group = start` - only streams from that M3U account. A leading
  `Something/` is treated as an account name only when an account with that
  exact name exists, so group names like `24/7 Movies` work unqualified.
- `... = start -> Name` - put the channels in the channel group `Name`,
  created if it does not exist. Without it, channels go in the rule's first
  source group. The group is set when a channel is created, so changing the
  target later does not move existing channels.

A target may be the rule's own source group, and several rules may share a
target. A target that is a source group of another rule is an error.

## Event rules

The **Event rules** setting uses the same syntax as Rules, including `;`
pooling, `Account/Group` and `-> Name`. A group or start number may be used in
Rules or Event rules, not both.

```
PPV Events DE = 5000
NXT IPTV/Live Sport DE = 6000 -> Events
```

### Start time and date

The start time and date are read from each stream name:

- **Time**: `HH:MM` in 24h (`20:00`) or 12h with AM/PM (`10:00 PM`,
  `10:00 p.m.`). A timezone abbreviation right after the time is converted to
  server time: UTC, GMT, EST, EDT, CST, CDT, MST, MDT, PST, PDT, WET, WEST,
  BST, CET, CEST, EET, EEST, AEST, AEDT. Abbreviations are taken literally
  (`EST` is always UTC-5). Times without one are server-local.
- **Date**: `2026-10-27`, or `27/10` / `10/27` / `27.10`, optionally with a
  2- or 4-digit year (`27/10/26`). Whether `D/M` or `M/D` is meant is decided
  once for all event streams in a run: a value over 12 settles it; otherwise
  the position that matches the current month is the month; failing that,
  day first.
- **No year**: the year that puts the date closest to today, so `31/12` read
  on January 2nd is four days ago, not next December.
- **No date**: today.
- **No time**: the event has no start time. Its channel is named after the
  title alone, sorts after timed events, and is removed when the provider
  drops it.

**Event regex** overrides the built-in detection. It must contain a
named group `(?P<time>...)`; `(?P<date>...)` is optional (no date = today).
Streams it does not match fall back to the built-in parser.

```
^(?P<time>\d{1,2}:\d{2}).*?(?P<date>\d{1,2}/\d{1,2})
```

### Titles and names

The title is the stream name with the matched time and date removed, then
cleaned:

- **Event strip tokens** are removed (`;`-separated, like Strip tokens).
  When the setting is empty, Strip tokens are used instead. Quality and
  codec markers (4K, UHD, FHD, HD, SD, 2160p, 1080p/i, 720p, 576p/i,
  480p/i, HEVC, H265, 50FPS) are always removed. `(1)` / `(B)` tags are kept:
  in event groups they usually tell separate feeds apart.
- A trailing uppercase country code is removed (`... Bayern - Dortmund DEU`).
- A leading prefix is **kept**: a league tag like `Bundesliga:` looks the same as a
  country prefix, so `Bundesliga: Bayern - Dortmund` stays intact.

Two `;`-separated lists override this per stream. Each entry matches when the
stream name contains it, ignoring case:

- **Event as is**: the stream name becomes the channel name unchanged - no
  stripping, no name template. The start time is still read, so the channel
  is ordered and removed like any other event.
- **Event not**: the stream is skipped. This wins over Event as is.

```
Event as is:  Konferenz; Sportschau
Event not:    Wiederholung; Highlights
```

Streams with the same normalized title and the same date are pooled into one
event channel, the same way regular channels pool by name. The same title on
another date is a separate event.

The channel name comes from **Event name template** (default
`{date} {time} {title}`, giving `27/10 20:30 Bundesliga: Bayern - Dortmund`):

| Token | Example |
|---|---|
| `{title}` | `Bundesliga: Bayern - Dortmund` |
| `{time}` | `20:30` |
| `{time12}` | `8:30 PM` |
| `{date}` | `27/10` |
| `{usdate}` | `10/27` |
| `{isodate}` | `2026-10-27` |
| `{weekday}` | `Tue` |
| `{weekday:Mo,Di,Mi,Do,Fr,Sa,So}` | `Di` - your own 7 names, Monday first |

Times are shown in server time. Unknown tokens are left as written and
reported as a warning. Unlike regular channels, event channel names are
updated on every run to match the template.

### Lifecycle

- **Created** at most **Event lead time** hours before the start time
  (default 36). `0` creates everything the provider lists.
- **Removed** **Event removal** hours after the start time (default 6), even
  if the provider still lists the event. If the event disappears from the
  provider first, it is removed on the next run - no grace period, since
  event streams never come back. Whichever comes first wins. An event group
  with no streams at all (a failed refresh, every stream flagged stale) is
  skipped with a warning and nothing in its block is deleted that run.
- **Renumbered** once a day: on the first run of each server-local day, every
  event block is renumbered from its start number in start-time order. Events
  added later that day take the lowest free number in the block until the
  next day's renumbering. Numbers held by channels the plugin does not own are
  skipped and reported.

## Sample configuration

A working setup: one country block, one neighbouring-country block, and one event
block pooling four provider groups. Auto-run is on; everything not listed keeps
its default.

**Rules**

```
Germany = 1 -> Deutschland
Austria = 400 -> Österreich
```

**Strip tokens** - provider tags that would otherwise split one channel into
several:

```
(B);(Multi);(Game Time Only);NXTDE
```

**Preferred max quality**: `FHD` - 4K/UHD streams are left out whenever a
channel has anything else.

**Event rules** - four event groups pooled into one block from 1000, placed in
a channel group named `Event`. The first group's name contains `|`, which is
fine; `;` is the separator:

```
Sky Sport | Bundesliga | DAZN;MagentaSport NXT DE;Joyn NXT DE;Disney+ Deutschland NXT DE = 1000 -> Event
```

**Event strip tokens** - the Strip tokens plus the provider names, so
`DAZN: Bundesliga: Bayern - Dortmund` and `Sky Bundesliga: Bayern - Dortmund`
pool into one event:

```
(B);(Multi);(Game Time Only);NXTDE;Disney;DAZN;Sky
```

**Event as is** - streams that are containers rather than single events keep
their raw name:

```
(Live Events Only)
```

**Event not** - provider junk lines that are not events:

```
↓;Update your playlist;Welcome to NXT
```

**Event name template** - local weekday names:

```
{weekday:Mo,Di,Mi,Do,Fr,Sa,So} {time} {title}
```

giving event channels like `Di 20:30 Bundesliga: Bayern - Dortmund`.

## Country codes

Only ISO 3166-1 codes count as country codes: the 2- and 3-letter codes
(`DE`, `DEU`, `AT`, `AUT`), plus `UK`, which is not ISO but common in
playlists. `TV` (Tuvalu) is left out, because it is a common real suffix.

- **Prefix**: a code followed by `:` or `|`, in any case (`DE:`, `deu |`).
  Anything else stays part of the name (`DFB: Pokal`).
- **Suffix**: an uppercase code at the end of the name (`RTL DE`,
  `ProSieben DEU`). `Nick JR`, `Disney XD` and `Bibel TV` keep their endings.
  Some real codes double as abbreviations: `ID` (Indonesia) and `IT` (Italy)
  are stripped, so `Investigation Discovery ID` becomes
  `Investigation Discovery`. The grouping is unaffected, only the display
  name.

## Config errors

Any of these aborts the whole run with an error, so nothing is half-applied:

- bad syntax or a start number that is not a whole number >= 1
- a group or start number used twice, within or across Rules and Event rules
- an empty `->` target, or a target that is another rule's source group
- a custom event regex that does not compile or lacks `(?P<time>...)`

A group that exists but currently matches no streams is skipped with a warning.

## Settings

| Setting | Default | Meaning |
|---|---|---|
| Run automatically after each M3U refresh | off | Runs the mapper after every successful M3U refresh |
| Rules | empty | The mapping rules described above |
| Strip tokens | empty | Additional `;`-separated tokens removed before grouping |
| Group streams exclusively by normalized name | false | Ignore TVG-IDs when grouping. The default mode also merges different names that share a valid ID; blank/null IDs are ignored in both modes |
| Preferred max quality | Unlimited | Streams marked above this are left out of channels, unless they are all a channel has. Unmarked streams are never dropped. Applies to events too |
| Orphan grace period (days) | 7 | Days a mapped channel must stay gone from the provider before deletion; 0 deletes immediately. Events are deleted at once, regardless |
| Event rules | empty | Rules for event groups, same syntax |
| Event strip tokens | empty | `;`-separated tokens removed from event titles; empty uses Strip tokens |
| Event as is | empty | `;`-separated texts; matching event streams keep their stream name as channel name |
| Event not | empty | `;`-separated texts; matching event streams are skipped |
| Event regex | empty | Overrides the built-in time/date detection for event streams |
| Event name template | `{date} {time} {title}` | Name of each event channel |
| Event lead time (hours before start) | 36 | Events further ahead are not created yet; 0 creates all |
| Event removal (hours after start) | 6 | Event channels are deleted this long after their start time |

## `epg_identity_name` identity contract

The **EPG identity + name** grouping mode follows this evidence hierarchy. It
is an architectural invariant for future changes to the plugin:

1. Channels assigned the same EPG entry have the same channel identity.
2. Channels assigned different EPG entries have the same channel identity only
   when their schedules are demonstrably equivalent.
3. EPG assignments are compared across the complete mapping target, regardless
   of channel name. Once a shared assignment or equivalent schedule establishes
   identity, names, original TVG-IDs, stream names or TVG-IDs, numeric suffixes,
   resolutions, and IPTV providers can never invalidate it. The name is only a
   secondary identity mechanism when assigned-EPG evidence is insufficient.
4. A missing programme or different schedule coverage is not a contradiction.
   Contradiction requires incompatible programmes scheduled over shared time.
   Different assigned EPG entries without proven schedule equivalence do not
   authorize a fusion. Similar names alone are insufficient.
5. If no EPG entry is assigned, the mode falls back to its secondary identity
   resolution mechanisms, retaining their ambiguity and conflict protections.

Current XMLTV sources may declare intentional clone IDs with
`dispatcharr-equivalent-ids-v1` comments. AutoMap accepts a declaration only
when every listed EPG ID belongs to that same current successful source, every
listed channel repeats the same complete declaration, and available schedules
contain no material conflict. Sparse clone schedules can therefore use the
generator's explicit identity evidence without lowering schedule thresholds
for ordinary ID pairs.

Schedule-candidate indexing is only a performance optimization. It uses
normalized programme occurrences as a safe superset filter and collapses
exactly identical bounded schedules into one representative. It never uses
channel names, TVG-IDs, providers, resolutions, or unique-title thresholds to
reject a pair that the schedule comparator could prove equivalent. Distinct
schedule representatives are evaluated pairwise; approximate equivalence is
never inferred transitively.

Identity evidence and permission to change data are separate decisions. A
candidate fusion must still pass channel ownership and mapping-scope checks,
dependency and profile checks, stream-preservation checks, and transactional
revalidation. Establishing that two channels represent the same service does
not bypass those operational safeguards.

In `epg_identity_name`, proven EPG identities are compared across all source
groups included in the channel Rules. When one identity appears in multiple
rules, the first rule in textual configuration order owns the resulting
channel; its configured destination and number block win regardless of the
rules' start numbers or group names. All streams for that identity are
attached to that channel. An existing channel number is kept when compatible
with the winning block; otherwise the channel is moved to a free number in the
block. Identities found only in later rules remain in those rules' destinations.
Groups outside the configured Rules are outside this cross-group scope.
This behavior applies only to `epg_identity_name`; other grouping modes retain
their existing per-rule behavior. Rule priority selects the channel's
destination and does not change stream failover order.

### Authorized XMLTV clone declarations

`epg_identity_name` can use complete `dispatcharr-equivalent-ids-v1` comments
from an XMLTV source as evidence for intentional clones, even when the feed has
too few programmes for the statistical comparator. This is disabled by
default. To enable it, add one `source-id:origin-sha256` grant per line to
**Authorized XMLTV equivalence sources**. The digest is SHA-256 over the UTF-8
bytes of `source_type`, a NUL byte, and the trimmed source URL. The source ID
and digest together bind the grant to the current source record and origin; a
replacement record or changed URL needs a new grant. Only active, recent,
successful XMLTV sources are considered. Complete declarations are still
checked against the current catalog and schedule evidence; a programme
contradiction vetoes them. Without a grant, declarations are ignored and the
normal schedule comparator and its existing thresholds remain in force.
To calculate a grant without printing the source URL, run this in the
Dispatcharr Django shell, replacing `SOURCE_ID`:

```python
import hashlib
from apps.epg.models import EPGSource
source = EPGSource.objects.get(pk=SOURCE_ID)
digest = hashlib.sha256(
    (source.source_type + "\0" + source.url.strip()).encode("utf-8")
).hexdigest()
print(f"{source.pk}:{digest}")
```

## Actions

- **Run Now** - apply the rules immediately (asks for confirmation).
- **Dry Run** - log every planned create, update, and delete without changing
  anything. Check the Dispatcharr log for the line-by-line detail.
- **Auto Run Hook** - fires by itself after each M3U refresh when the auto-run
  setting is on; clicking it manually behaves like Run Now.

Only one run executes at a time. A run triggered while another is in progress
(several M3U accounts refreshing back to back) is queued: the running instance
goes again as soon as it finishes, so no refresh is left unmapped.

Each real run posts a one-line summary notification in the UI; details go to
the Dispatcharr log.

## Replacing the built-in automapper

Disable **auto channel sync** on every group you configure here (M3U account
group settings). The plugin still runs if you forget, but warns on every run:
the built-in sync rebuilds its own one-channel-per-stream layout before each
refresh completes, and the two will fight indefinitely.

## Requirements

- Dispatcharr v0.20.0+ (the auto-run hook needs the plugin event support added
  in v0.20.0; everything else works from v0.19.0)

## Installation

1. Download the plugin zip.
2. In Dispatcharr, go to **Plugins -> Import Plugin** and upload it.
3. Enable the plugin, add rules, and start with a **Dry Run**.

## State

The plugin keeps a small `state.json` to track channel identity, orphan grace
timers and the date of the last event renumbering. It lives in the plugin's
durable data directory (`/data/plugins/_data/automap-channelarr/`), which
survives plugin upgrades; a `state.json` left in the plugin code directory by
older versions is moved there on the first run. Removing a rule from the
config stops the plugin managing those channels but never deletes them.

## License

Artistic-2.0
