# Approved-request companion

Standalone Python 3.12, standard library only, POSIX (`flock`). One Seerr
v3.5.2 instance, one normal Sonarr and Radarr instance each (v3 APIs), and
one Prowlarr (v1 API). No intake, request edits, direct grabs, client access,
or automatic changes to indexer settings. Separate 4K requests are skipped.

## Setup

From this directory, copy `config.example.json` to `config.json`. Replace
all example origins and numeric IDs; origins must be HTTP(S) scheme, host
and optional port only. Use trusted services, loopback or protected TLS.
Set each Arr `serviceId` to its numeric Seerr settings ID (zero is valid).
The worker needs Seerr settings read access. The configured Arr origin must
match Seerr's scheme, hostname and explicit port exactly; URL prefixes,
4K routes and services with `preventSearch` enabled are unsupported.
Set the environment variables named by `key_env` using a private service
environment. `COMPANION_KEY` is an independent, long random alphanumeric
key shared only with Arr. Do not put credentials in the config or logs.

```sh
python3.12 -m unittest discover -v
./companion -c config.json          # check: GET only against remote services
./companion -c config.json serve    # separate foreground loopback listener
./companion -c config.json apply    # one live reconciliation, explicitly enabled
./companion -c config.json restore  # recover pending profile change only
```

Use `python3.12 companion` instead of `./companion` on noexec mounts.
Run `apply` every five minutes via a supervisor after reviewing `check`.
Run only one schedule, using the same private local state directory and
service identity. `check` updates local caches, job observations and status
but does not submit commands or restore profiles. A nonblocking lock prevents
overlapping workers. `serve` is independent; it does not run the worker.

`state` is relative to the config. Protect `state.sqlite3` (titles, requests,
tickets and recovery state). `status.json` is replaced atomically after a
successful pass; a failed snapshot leaves the previous file, so check mtime.
Only TMDB keys and fixed human messages are published, for example:

```json
{"tv:123":"No missing monitored episodes in requested seasons","movie:123":"Movie already present"}
```

## Search policy

* Read `/api/v1/request?filter=approved` in pages of 50, also require numeric
  status 2. Incomplete or inconsistent pagination aborts the scan. Removed
  approvals retire the job; requests for one media ID share a retry clock.
  Re-read approvals before dispatch. Already submitted Arr work cannot be
  recalled by this companion.
* Validate Seerr detail IDs and cross-check Arr identity (TVDB for series,
  TMDB for movies), monitoring, runtime, files, queue and active searches.
  Every grouped request must match the saved media service and external Arr
  item ID. Explicit server/profile/root selections take precedence over the
  unique normal default server and its settings. Require the exact quality
  profile and direct child path of the resolved POSIX root. Distinct anime
  defaults without explicit matching overrides block ambiguous routes.
  Reinspect before live dispatch. Radarr must report `isAvailable: true`.
  TV uses only monitored missing episodes with a known elapsed UTC `airDateUtc`
  in explicitly approved monitored seasons, not specials. A queue entry for the series blocks the whole series.
  Unknown queue identity blocks searches. Only `EpisodeSearch` (up to 100
  episode IDs, rotating batches on successive attempts) or `MoviesSearch` (one ID) is submitted. Arr decides what to
  accept, including release matching and availability.
* First eligible search immediately; successive intervals 1, 3, 7 days,
  then weekly. Reserve in SQLite before dispatch: an ambiguous failure can
  skip an attempt rather than duplicate it. Recheck observations after 30 min,
  errors after 5 min doubling to a bounded delay. A pass handles up to 30 due
  media, 100 request pages and 50 queue pages per inspection. HTTP uses a
  6-second socket timeout, 8 MB response limit, no proxies or redirects.
* Seerr `/tv/{id}` or `/movie/{id}` supplies original and localized names
  and any returned alternative titles. English plus up to five configured
  locales are cached by media ID for one day. Missing or conflicting metadata
  and missing runtime prevent dispatch; correct upstream data rather than
  bypassing the checks.

## Torznab

For each explicitly approved filtered automatic torrent indexer, put its
Prowlarr ID under `adapter.feeds` and list accepted numeric categories.
In Arr add a Torznab indexer with URL `http://127.0.0.1:8787/17`, API path
`/api`, the independent key, and matching categories. Enable automatic
search only; disable RSS and interactive use. Disable duplicate unfiltered
automatic paths for this feed and prevent sync from overwriting these settings.
Do not configure manual-only feeds. The protocol does not authenticate the
caller's search mode. Keep the listener private; do not log query strings or
download paths. `adapter.url` must be `http://127.0.0.1:<port>` with the
configured port. Arr and the listener must share a loopback namespace.
The listener needs read access to Seerr to revalidate alias requests.

The listener accepts keyed caps, search, movie and tvsearch requests and
checks Prowlarr indexer and application profile flags live. Require a single
`freeleech` field with boolean value true in Prowlarr, including at retrieval;
other field names are unsupported. Queries go only to `/{id}/api`.
A first page with a verified unique active media ID (and exact missing
season/episode pair for TV) permits at most three textual aliases, even
when the English query returns hits. Stop at the requested limit. Generic and unrecognized searches never expand. The
adapter keeps release titles, size and categories, deduplicates results and
requires one explicit zero download volume factor. It issues 15-minute local
bearer tickets instead of forwarding external links. Retrieval repeats the
search and checks identity, promotion and flags before proxying only a
same-origin `/{id}/download` opaque link. Redirects, magnets and tracker
URLs are not supported. Alias expansion and its downloads require a fresh
approval read and unexpired worker evidence (up to one hour); monitoring,
queue and files can change between worker passes. Season-only and absolute
number searches without season/episode evidence do not expand. Repeated GUIDs
with conflicting promotion are suppressed. Torrent bencoding is checked and
a supplied v1 hex infohash must match; hashes are not exported as an alternate
grab path. Without a hash, identity depends on trusted Prowlarr data. Torrent
contents and embedded tracker endpoints are not independently vetted.
Promotion can still change between check and transfer;
the tracker is authoritative. Search errors cool down that feed for 30 seconds.

## Optional profile recovery

Disabled by default. Only for individually allowlisted movie **TMDB** IDs
after the initial normal attempt. Configure existing Radarr profile IDs:
`temporary` must match `original` except name/ID and allowing a single extra
ungrouped 2160p quality. No profile definitions are edited. Requires matching
automatic and interactive indexer sets (never enable manual feeds for this),
explicitly disabled RSS, and only configured, live filtered Torznab adapter
paths for active indexers. The usual automatic-only configuration above will
therefore **skip fallback**. A dedicated isolated setup must supply both sets
and Radarr release evidence for exactly one matching movie and quality with
only the recognized English quality-profile rejection. Missing IDs, extra
reasons or uncertain evidence mean no profile change. Normal searches can
still run. No series-wide fallback. Deploy only on a dedicated instance where
other schedulers, RSS and concurrent edits cannot race this operation.

The worker commits the original/temporary profile and identity before PUT,
checks scope again and polls the command for up to `timeout` seconds (1–120,
plus in-flight I/O). It restores in `finally`; after a crash run `restore`
immediately or restart `apply`, which recovers first even if fallback is now
disabled. Recovery verifies instance and movie, merges only the profile field
into fresh data and leaves a different user-selected profile alone. Failed
recovery retains the journal and blocks further live work. Do not delete the
database or repoint the instance while recovery is pending. No background
watchdog runs while the worker is down; a supervisor is essential. Radarr PUT
is not transactional with a search or concurrent user edit.
