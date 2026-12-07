# Integrations

Per-user OAuth destinations, quotas and the automation that drives them.

> Split out of `tenancy.md`'s security list on 2026-08-13 — these are
> integration concerns, not security posture.

> Plan.md's main.py/index.html breakup (2026-09-19/20, Step 1, Stages A-E) moved every
> integration route — OAuth connect/callback/disconnect, post-connection
> actions (playlists, boards/pin, submit, watchlist sync), and the
> Miniflux/FreshRSS/TT-RSS/Inoreader importers — out of main.py into
> `routes/integrations_<name>.py`, registered via `app.include_router` near
> the bottom of main.py. The shared migration-applier helpers live in
> `services/migration_common.py`; Inoreader's file-based import loop and
> API-driven drip step live in `services/inoreader_import.py`. Each of these
> modules reaches main.py-resident primitives (connection/setting helpers,
> `canonical_feed_url`, etc.) with `from main import ...`, which only
> resolves because the include happens after those names are defined; see
> the comment at the bottom of main.py and `routes/__init__.py`'s docstring
> for the import-order mechanics.

> The same breakup's Step 2 (2026-09-20, Stages A-E) moved the post-refresh
> automation pipeline this doc keeps referencing below —
> `_run_automation_after_refresh`, the six `_run_*_rules_after_refresh`
> dispatchers (`email`/`webhook`/`instapaper`/`save_article`/`quire`/
> `youtube_playlist`), and the three "run now" rule executors — out of
> main.py into `services/automation_rules.py`, reached the same
> `from main import ...` way as the Step 1 modules. Every function this doc
> names below by its old bare name (e.g. `_run_quire_rules_after_refresh`,
> `_run_automation_after_refresh`) now lives there; main.py still calls
> `_run_automation_after_refresh` (the scheduler tick, WebSub fan-out, the
> bg-refresh thread, and 3 refresh routes all still call it directly) via the
> same bottom-of-file import-back.

> The webhook, Quire and immediate-email dispatchers pick entries "added in the last 15 minutes", so each claims
> `automation_dispatched (rule_key, feed_url, entry_id)` with `INSERT OR IGNORE` just before sending (rowcount 0 means another pass
> already did) and releases the claim if the send fails or raises, so it retries. Batch-mode email claims too, on the same connection as the
queue insert and never released (the queue row is the durable record; a rollback undoes both). A process crash between claim and send loses that
> entry (at-most-once; the window is one HTTP call). Rows are pruned after 7 days. Instapaper dedupes by URL upstream, and save-article
> is idempotent.

## Per-user integrations

- **YouTube quota meter (per-user)** — the Data API exposes no remaining-quota read,
  so Lectio estimates spend itself: each billed call reports its documented unit cost
  through a sink (`playlists.list`/`videos.list`/sub-sync = 1, `playlistItems.insert`/
  `playlistItems.delete`/`playlists.insert` = 50). `services/youtube_oauth.py` and `services/youtube_sync.py`
  expose `set_quota_sink`; `YouTubeDurationService` takes a `quota_sink`; all three are
  wired to `record_yt_quota_spend`, which tallies units into the per-user `yt_quota_spend`
  table keyed by the **Pacific calendar date** (`_pacific_today()`, Google's reset). The
  Integrations panel shows spent/cap/remaining via `get_yt_quota_status()` (cap =
  `yt_quota_cap` setting, default 10k) with low (<500 left) and exhausted states; an
  actual `quotaExceeded` response snaps the tally to the cap (`mark_yt_quota_exhausted`).
  Tests null the sink (conftest autouse) so a billed call can't pollute another test.
- **Quire destination (per-user)** — another per-user OAuth outbound destination
  (`services/quire.py`, same shape as DeviantArt: `/quire/connect` → `/quire/callback`
  store tokens; `get_quire_user_token` refreshes on expiry). A user picks one default
  project (`quire_project_oid`); the `Add to Quire` entry button (`/entries/quire`),
  On-Star, and the `quire` automation rule (`_run_quire_rules_after_refresh`) all create
  a task in it. Unlike YouTube's **daily** quota, Quire rate-limits **per organization by
  minute and hour** with no remaining-quota read, so the meter is a **sliding window**:
  each billed call logs a row into `quire_call_log` (pruned to the last hour) via the
  `set_usage_sink` → `record_quire_call` sink; `get_quire_usage_status()` reports
  minute/hour usage vs the `quire_rate_cap_min`/`_hour` caps with low (≥80%) and blocked
  (≥cap) states. The caps are **auto-detected from the destination project's organization
  plan** (`detect_quire_plan_and_caps` → `GET /project/{oid}` returns `subscription.plan`;
  `PLAN_RATE_CAPS` maps Free 50/200, Professional 300/1250, Premium 1000/5000; Enterprise
  scales with members so it keeps the default), run on a background thread whenever the
  chosen project changes; the detected plan name is shown in the meter. Automation runs check the meter before each add,
  honor a per-run cap (`_QUIRE_AUTO_PER_RUN_CAP`), and back off on a 429 (`Retry-After`).
  The far-right entry-header **share-dropdown consolidation** of all destinations is a
  deferred follow-up (see Plan.md); for now Quire is a standalone glyph beside the others.
- **Hide Shorts (global, per-user)** — Shorts are auto-marked read at refresh by the
  hide-shorts pass in `_run_automation_after_refresh`. Per-feed it reads the
  `feed_display_prefs.hide_shorts` pref; the `yt_hide_shorts_global` setting
  (`youtube_hide_shorts_global()`, Integrations toggle, off by default) additionally
  targets **every** refreshed YouTube feed (URL contains `youtube.com/feeds/videos.xml`)
  regardless of the per-feed pref — one source of truth, no drift as feeds come/go via
  sync. A Short is detected by `/shorts/` in the entry link (`_is_youtube_short`).
- **Hide members-only videos (global, per-user)** — same shape as Hide Shorts
  (`feed_display_prefs.hide_members_only` per-feed, `yt_hide_members_only_global` /
  `youtube_hide_members_only_global()` targeting every refreshed YouTube feed), but a
  different cost class: membership status isn't in the `videos.list` response the
  duration/premiere checks already ride on for free — the Data API has no field for
  it, and the `members` endpoint only works for a channel you own (confirmed via
  YouTube's own docs before building this). Detection instead fetches the video's own
  watch page and checks for `BADGE_STYLE_TYPE_MEMBERS_ONLY`, the style constant its
  `ytInitialData` JSON uses for the "Members only" badge — confirmed live against a
  real members-only video reported by a user (a public "early access for members"
  video that appears in the RSS feed during its members-only window, unlike a video
  gated for good, which the feed excludes entirely — so there is a real, if narrower,
  case to hide). `YouTubeDurationService.get_cached_members_only`/
  `fetch_and_cache_members_only` cache the result in `youtube_video_duration
  .members_only` **permanently once checked** — no retry timer like the duration
  negative-cache, since a page fetch isn't free and each video is only ever checked
  once per the hide-members-only pass (an entry stays in the unread loop, and
  therefore gets re-offered a check, only until it's marked read or a check
  succeeds). A fetch failure caches nothing, leaving the row for the next refresh to
  retry rather than pinning a wrong answer. When the check creates the row (no duration
  fetched yet), it stamps `fetched_at` with the epoch so the duration fetch reads it as a
  stale negative; a current timestamp would block the duration for 30 minutes to 6 hours.
- **YouTube embed host (per-user)** — both `youtube.com` and `youtube-nocookie.com`
  are allowlisted; which one a YouTube *embed* uses is the viewer's choice, applied
  at **render** (not ingest, since sanitization bakes content into each user's
  reader DB). `youtube_embed_host()` reads the per-user `yt_embed_account_features`
  setting (default off → privacy-enhanced `youtube-nocookie.com`). The recovered/
  injected player (`_youtube_embed_html`) builds with that host directly;
  feed-native embeds are rewritten by `_apply_youtube_embed_host` in the entry-detail
  pipeline (iframe `/embed/` URLs only — plain watch links are untouched). Opting in
  (Integrations → YouTube) switches to the standard host so the player exposes Share /
  Watch Later, which need the viewer's signed-in YouTube cookies that `-nocookie`
  blocks. Render-time application makes the toggle instant and retroactive.
- **YouTube Add-to-Playlist (per-user OAuth)** — the embed player only exposes
  Watch Later, so a real playlist picker needs the **YouTube Data API v3** with a
  write scope (`auth/youtube`), separate from the read-only `YOUTUBE_API_KEY`
  (durations, sub-sync). `services/youtube_oauth.py` speaks HTTP to Google
  (authorize / token exchange / refresh, `playlists.list`, `playlistItems.insert`,
  `playlists.insert`); `routes/integrations_youtube.py` owns the OAuth flow
  (`/integrations/youtube/oauth/{connect,callback,disconnect}`) and stores the
  **refresh token per-user** in app-settings
  (`get_youtube_oauth_token()` refreshes on demand, returns "" → reconnect prompt on
  failure). The OAuth *client* creds are app-level (one registered Google app, read
  from env in both single and multi mode) — only the resulting tokens are per-user,
  so accounts are never shared. The redirect URI is fixed at
  `/integrations/youtube/oauth/callback` to match the Google client registration.
  Client-side, `enhanceYoutubeEmbeds()` injects an "Add to playlist" control beneath
  the post's own video iframe in a YouTube feed (the pane carries `data-own-video-id`; embeds of other videos get none).
  Every playlist path (auto-add rules, star-to-playlist, the backfill script) likewise takes only
  `youtube_embeds.own_video_id()`, never video links found in a description. Each add is logged (`[yt-playlist]`, plus `[yt-playlist-auto]` with the entry for rule adds). It lazily fetches
  `/api/youtube/playlists` (cached per page session). The playlist menu is positioned
  `fixed` at open so it escapes the article pane's `overflow:auto` clipping, flipping
  upward near the viewport bottom. `quotaExceeded` surfaces as a
  distinct 429 so the UI can tell the user to fall back to manual add on youtube.com
  (default 10k units/day ≈ 200 inserts; resets midnight Pacific). The OAuth app stays
  in **Testing** mode (refresh tokens expire ~7 days → occasional reconnect).
  **Duplicate check on every add path.** The API happily inserts the same video twice, and a copy costs 50 units to add and
  a manual cleanup to remove, so each path asks YouTube first: auto-add and star-to-playlist call `video_in_playlist` (one
  `playlistItems.list` with the `videoId` filter, 1 unit); the bulk add calls `existing_videos_for_batch`. That lists a playlist
  of 150 items or fewer in full (one to three pages) and otherwise runs the filtered lookup per video, 8 at a time. The lookups
  are read-only, so they overlap safely; the inserts stay sequential to keep playlist order. This scales with the batch, not
  the playlist (listing a 5,000-item queue took 30+ seconds). A 404 `videoNotFound` means a deleted or private video and counts
  as "not present", not a failure, since one dead video must not push the batch onto the slow path; any other lookup failure
  falls back to the full listing rather than guess. A short-window rate limit (`RateLimited`, a `QuotaExceeded` subclass) on the
  concurrent lookups falls back the same way instead of marking the day's quota exhausted, and a failed lookup cancels the queued ones. No cache of playlist contents: these playlists are queues cleaned on
  youtube.com, so a remembered copy would go stale, and a stale copy risks the duplicate we're avoiding. The worker threads
  don't inherit the tenancy context the quota meter needs, so lookups are billed once from the calling thread. Reusing one HTTP
  client across inserts was measured and declined: it saves ~30 ms of a ~500 ms insert.
- **Playlist clean-up utility** (Settings → Utilities → YouTube; `/api/youtube/playlists/dedupe`) — removes duplicate videos from the
  chosen playlists, and optionally deleted/private videos and videos blocked in a given country. It is a Utility, not a rule: nothing
  runs unattended, and every playlist is picked by hand. One background job per user, polled like the bulk add, and it refuses to start
  while a bulk add is running (and the reverse) so the two can't race on one playlist. Design points:
  - *Keep the first copy.* `duplicate_items` keeps the lowest-position copy of each video and deletes the rest by their own
    `playlistItem` id (a delete by video id isn't possible). Playlists with fewer than two videos are skipped when only duplicates are
    wanted, since listing one costs quota; with the other options on, only empty ones are skipped.
  - *One video at a time, restore immediately.* YouTube's own web UI removes every copy of a duplicated video when one is deleted, and
    the API has been seen to do the same. So after deleting a video's extras the job confirms it is still there (one filtered lookup,
    so listing lag can't create a new duplicate) and adds it back if not. A re-added video lands at the end of the playlist. Because
    this is per video, a quota stop loses at most the video in hand, which gets a last restore attempt; a video that could not be put
    back is logged and named in the summary, the one outcome of this utility that loses something.
  - *Quota and rate limits.* Each delete or insert costs 50 units. A daily-quota stop marks the day exhausted; a short-window rate limit
    (`RateLimited`) stops the job without doing so. The access token is fetched per call, since a long run outlives its cached life,
    and the worker always releases the job (`finally`), so a crash can't leave it answering every later start with "busy".
  - *Unavailable videos.* A deleted or private video stays in the playlist titled "Deleted video"/"Private video" (privacy `private`),
    but neither is proof: the owner's own private upload keeps its title and reads private. So such an entry is removed only if
    `videos.list` no longer returns its video. Members-only is invisible to the Data API, so only videos whose members-only verdict
    Lectio already cached (from the hide-members-only watch-page check) are removed; the clean-up never fetches watch pages itself
    (good web citizen). Country blocks come from `videos.list` `regionRestriction` (a `blocked` or `allowed` list, a property of the
    video and not of the caller's IP, so where the server runs doesn't matter), compared against a country code the user types. A
    takedown that removes a video everywhere shows up as deleted. Rights-holder blocks the API doesn't list are not caught.
  - *Gated on the integration.* Utilities that need an integration carry `data-requires="<name>"` and are disabled with a hint until it
    is connected; Clean up Shorts works on feeds, not the OAuth grant, so it stays enabled.
- **Auto add-to-playlist automation** (`youtube_playlist` rule type) — builds on the
  OAuth integration above to add new entries' videos to a playlist at refresh time.
### Rule keywords: one matcher, comma-separated OR terms

`build_keyword_matcher(keyword, is_regex)` is the single text→bool builder behind
the dry-run, Run Now and after-refresh paths, which each carried their own copy
and could drift. In regex mode the keyword compiles as written. In plain mode it
splits on commas into OR'd terms, each still a case-insensitive **substring**
test: multiple terms previously meant hand-writing a regex, which is where the
boundary traps live (`Apple|AirPods|iPhone|MacBook` matched *Grapplers* and *Dole
Pineapple Tidbits* in a deals folder — `\b(Apple|…)` with a **leading** boundary
only is the fix, since a trailing one also drops `iPhones` and `AppleTV`).

Plain terms also fold **curly punctuation** (`’ ‘ “ ” → ' "`, plus the
non-breaking spaces) and lowercase, on both sides of the compare: publishers
spell the same apostrophe two ways — 2,773 stored titles use the typographic one,
6,761 the ASCII one — and the reader cannot see which a given title used. Regex
mode is never folded; a pattern says what it says. The browser highlighter (`foldTermForRegex` in `app.js`) mirrors this set; keep the two in step.

The split deliberately does **not** imply a word boundary: measured across the
live library, 4 plain rules match only *inside* words and would stop matching
entirely. A term containing a literal comma needs a regex (`/a,b/`).

**Regex is written `/like this/`.** There is no regex toggle: a keyword wrapped in slashes is a regex (`build_keyword_matcher`, the
browser's `rulePatterns`), and `add_highlight_keyword` rewrites any incoming `is_regex` rule to that form
(`rule_duration.wrap_regex_keyword`; takeout import does the same). Startup migrated old rows once: `ensure_meta_schema` rewrites
`is_regex = 1` rows (not deduplicate/tag_filter/blank) and keeps each original in `highlight_keywords_pre_slash`; a row whose slash form
already exists is skipped. The `is_regex` column and the matcher's `is_regex` argument remain only for such leftovers and old API clients.
A plain keyword that is literally slash-wrapped (`/r/`) now reads as a regex; none existed when this shipped, and it is not migrated
because a later `/x/` is indistinguishable from a regex typed on purpose. A `/regex/` or duration item inside a comma list would be
matched as literal text, so the rule validator (`rule_duration.keyword_syntax_error`) refuses it.

**Duration terms** (`=2-10`, `<2:00`, `>=1h`; `services/rule_duration.py`) are Mark as Read only. They match the video a YouTube-feed
entry is (`youtube_embeds.own_video_id`) by its cached length; an unknown length or a non-video post never matches, and the Mark as Read
runners prefetch durations first because automation runs before the scheduler's duration pass. The other dispatchers only look at entries
from the last few minutes, so a not-yet-cached duration would be missed for good; the validator therefore rejects duration terms elsewhere
(a playlist rule has its own min/max minutes).


**Rules that could be one rule** (`find_mergeable_rule_groups`, `merge_highlight_rule_group`, `GET /highlights/suggestions`,
`POST /highlights/merge-group`). A keyword was one term until comma lists landed above, so multiple single-keyword rules sharing everything
else accumulated from before that existed. The identity that makes rules mergeable is `(type, scope, scope_id, search_in, name, is_regex)`
(`is_regex` read through the slash form): two rules differing only in `keyword` collapse into one, joined as a comma list (plain) or a bare
`a|b` alternation (regex; no wrapping groups, which would renumber backreferences).

The name is identity: a named rule is a deliberate topic, so differently named rules are never offered together and a merge keeps the
shared name. An unnamed rule joins the one named group it shares a term with (`_bucket_by_name`); with no or ambiguous overlap it stays
unnamed. Left out of suggestions: regexes with backreferences, named groups or inline flags (a leading `(?i)` is dropped; matching is
case-insensitive anyway), duration keywords, and disabled rules (drafts; merging would arm or disarm one). Every suggestion carries
`merged_keyword`, shown on the card, and the merge request echoes it back: if the group changed since the card was shown, the merge returns
409 instead of folding in something the card didn't show. A merge also refuses if its keyword already belongs to another rule in the same
scope (the table key has no type, and the insert is `INSERT OR REPLACE`). Scoped to `highlight`, `mark_as_read` and `tag_filter`
(`_MERGEABLE_RULE_TYPES`): `deduplicate`'s keyword is a match-method enum, and the optional-keyword action types (`youtube_playlist`,
`instapaper`, `quire`, `save_article`) aren't confirmed to share the same OR-of-terms semantics when non-blank.

`tag_filter` groups (enabled rules only — disabled ones are chip drafts) merge by spec union (`_union_tag_filter_specs`, deduped by
tag; on a sign conflict `-` beats `++` beats `+`). A `+`/`++` tag only acts on its own rule's `-` tags, so the union equals the
separate rules only when they share the same `+`/`++` sets; otherwise the group carries `behavior_change` and the card warns.

**A same-identity group is not automatically the same rule.** Two rules can
share type/scope/search_in/is_regex and still mean different things —
measured live 2026-08-19: a folder-9 `highlight` group mixed `blue` and
`green`, a global group mixed `blue` and `orange`. Merging would have to pick
a side silently. `_MERGE_IDENTITY_FIELDS` (`color`, `delivery`, `email_to`,
`batch_time`, `batch_count`, `cc_me`) extends the grouping key: within an
identity group, `find_mergeable_rule_groups` further splits rows by this
settings tuple and offers each settings-consistent subgroup of 2+ as its own
independent `mergeable` entry. Raised 2026-08-31 by Josh against a real
5-rule group (orange/blue/blue/green/orange) that used to come back as one
big `mismatched` blob: it now offers the orange pair and the blue pair as two
separate merges, leaving the true singleton (green, no partner) unreported —
same as a genuinely solo identity group always has been. `mismatched` now
means only the narrower thing left over: 2+ settings-distinct singletons
under one identity that still disagree once every already-agreeing pair has
been pulled out. Suggestion-with-preview, never automatic (decided
2026-08-24): nothing merges without a click, matching how the duplicate-feed
scans already behave.

`merge_highlight_rule_group` re-derives the current matching rows from the
identity tuple **and** the specific settings values passed in (not just
identity+is_regex) rather than trusting a client-supplied row list, so a
stale preview (a rule removed or edited since the page loaded) fails closed —
returns `None` (409 at the route) instead of merging the wrong things. The
settings values are part of the match now, not a same-group precondition
checked after the fact: an identity key can hold several settings-distinct
subgroups, so a merge request has to say which one it means (the client reads
it off the first rule in the subgroup card it's acting on) rather than
letting the query silently gather every row sharing identity regardless of
settings.

**The identity's `is_regex` term means a plain rule sitting next to a regex rule on
the same scope was invisible to all of the above (raised 2026-08-31).**
`find_regex_convertible_rule_groups` / `merge_regex_convertible_rule_group` /
`POST /highlights/merge-group-regex-convert` cover exactly that boundary: group by `(type, scope, scope_id, search_in, name)` **without**
`is_regex`, keep only groups that span both a regex and a plain rule (a same-kind group is the function above's job), apply the same
settings guard, and on merge build one regex: plain terms with ASCII word-character edges join the rules' `\b(?:a|b|c)\b` groups (an
existing group is unwrapped and combined), spaces become `\s+`, `'`/`"` match their curly pairs, and other terms and patterns follow as
standalone alternatives (so terms like `café` keep substring semantics). That makes plain terms whole-word matches; the card warns
(`adds_word_boundaries`). Raised 2026-08-31: `Lowe's` (plain) sat next to a regex rule with nothing offering to combine them.

**A feed rule already covered by a folder rule** (`find_redundant_feed_rules`)
is the secondary case: a feed-scoped rule whose keyword set is a full subset
of a same-type folder rule's on a folder the feed belongs to does nothing —
the folder rule already catches everything it would. Plain comma lists only (a
/regex/ or duration keyword is never flagged: a regex's language isn't decidable as a subset this way). Flagged for removal
via the existing `/highlights/remove`, not a new endpoint — removing one rule
was already a solved problem.

For `tag_filter` feed rules (`_find_redundant_tag_filter_feed_rules`): `covered` when every `-` tag is dropped by enabled folder
tag_filter rules that rescue no more than the feed rule does; `no_op` when the spec is `+` only, since a `+` never rescues from
another rule's drops. `++` feed rules are never flagged.

  It's an automation rule on the shared `highlight_keywords` table + after-refresh pass, scoped to any folder or feed, but it only ever
  acts on posts from YouTube feeds and only on the post's own video (see below).
  `_run_youtube_playlist_rules_after_refresh` runs last in `_run_automation_after_refresh`
  (after mark_as_read so its own "mark read after add" doesn't fight an earlier rule):
  for each new (since the persisted last-check watermark) matching entry it takes the post's
  own video id from the entry link (`youtube_embeds.own_video_id`, which also matches `/shorts/` and returns None for a
  non-YouTube feed), inserts it via `playlistItems.insert`, and optionally marks the post read. Video links in the description
  are ignored: channels credit other videos there, and each post that did so re-added the credited one. The rule's keyword is an **optional filter** — empty = every new video in
  scope. Per-rule columns on `highlight_keywords`: `yt_playlist_id`,
  `yt_playlist_title`, `yt_include_shorts` (default off — Shorts detected by the `/shorts/` link;
  **it overrides Hide Shorts**, the rule being a deliberate per-rule opt-in), `yt_mark_read` (default on), and
  `yt_min_minutes`/`yt_max_minutes`
  (0 = no limit). The **duration filter** reuses the cached video length (the same
  store behind the `[duration]` title prefix), so it needs the `YOUTUBE_API_KEY`; a
  video whose duration isn't cached yet is skipped that run and retried on a later pass (see the watermark note below).
  **Content settings:** a video the feed's (or the global) *hide unpremiered* / *hide members-only* setting hides is never added; the
  rule has no setting of its own for those, so the content setting wins. For a feed that hides unpremiered videos the rule first fetches
  live status for its videos (the scheduler runs automation before the duration/live-status pass, so a new premiere is otherwise unknown).
  Members-only uses the cached verdict only (the hide pass fetches it), never a fetch of its own. A hidden unpremiered video is
  retried on later passes, so it is added once it airs.
  **Held watermark:** a run that leaves work undone (the 25-per-run cap, quota spent, a rule error, an uncached duration, a hidden
  unpremiered video) does not advance the user-wide last-check watermark; it stays at the old cutoff but never older than 48 hours, so a
  video that never resolves (a premiere further out than that) is dropped rather than pinning the window. The feeds still owed work are
  stored (`yt_playlist_auto_owed_feeds`) and joined to the next pass's scan set, because a pass only scans the feeds it refreshed. A
  rescan is free of paid calls for what was already handled (the dedup claim comes before any API call). A failed add releases its claim
  but does not hold the watermark, so a permanent failure (deleted playlist or video) is not retried every pass. With the day's quota
  already spent a pass makes no calls and holds.
  Durations are fetched in **batches of 50 ids per `videos.list` call** — that endpoint
  bills **1 quota unit per call, not per video**, so a large subscription set (10k+
  videos) costs ~200 units instead of ~10k. (Per-video fetching previously blew the
  10k/day quota, leaving a rotating ~13% of videos perpetually duration-less; ids the
  API returns no item for stay NULL and are retried per the negative-retry window.)
  Because `playlistItems.insert` is
  **not idempotent**, a `youtube_playlist_added (scope, scope_id, keyword, entry_id,
  video_id)` table is the dedup guard: each (rule, entry, video) row is claimed with
  `INSERT OR IGNORE` *before* the API call (rowcount 0 → already added → skip), and
  released on failure/quota so it retries next run. A per-run cap
  (`_YT_PLAYLIST_AUTO_PER_RUN_CAP = 25`, ≈1250 units) keeps a burst of new uploads
  from exhausting the daily quota; `quotaExceeded` stops the run. The rule-type option
  is gated on `yt_oauth_connected` (server-side in `/highlights/add`; hidden in the
  rule-builder until connected) so it can't be created without a token. Runs in the
  per-user background context like the other after-refresh rules.

  **The editor defaults to the YouTube folder (2026-08-30).** The rule-builder's
  feed picker used to default to showing every folder's feeds regardless, which made
  finding your actual YouTube channel feeds (the common case for this rule type) hard
  once a library has more than a handful of folders. Switching the type dropdown to
  "Add to YT Playlist" now snaps the picker to `window.YT_FOLDER_ID` (a page-wide
  global, main.py's home-route context — has to be correct on first paint rather than
  fetched lazily from Settings, same reasoning as the neighboring `is_yt_folder` flag).
  The folder dropdown itself is untouched; a rule scoped to a non-YouTube feed is accepted but never adds anything.

  **Manual bulk add (`/api/youtube/playlists/add-batch`) is a separate action from
  the rule above** — the post list's multi-selection "Add to YouTube Playlist…" — and
  runs as a background job the client polls, not one blocking request (fixed
  2026-08-30). It used to hold one HTTP request open for the whole batch (an
  existing-contents fetch plus one YouTube API call per video), which on a 50-video
  selection blocked silently for the better part of a minute with no feedback at all.
  Same shape as the refetch-scope status pill: the route validates, seeds a per-user
  job dict (`_yt_playlist_batch_jobs`, one job at a time — a second concurrent batch
  would double the API call rate against the same daily quota and could race the
  duplicate check), and hands the actual work to `_run_yt_playlist_batch_add` in a
  background thread (`_run_in_user_context`, since a bare thread loses tenancy
  binding); `GET .../add-batch/status` reports `phase` (`checking_existing` →
  `adding` → `done`), `processed`/`total`, and running counts, polled every 900ms to
  drive a live-updating toast rather than a silent wait.
  A page load resumes a job its own page lost; whichever client handles the finished job posts `.../add-batch/ack`, and the server-side
  `acknowledged` flag (not browser storage) stops every other browser or machine from replaying the toast.

  **Auto-marks read on completion (2026-08-31)**, so a right-click -> Mark as read
  on the same selection isn't a required second step. The job also tracks
  `ok_video_ids` — videos that ended up either newly-added or already-on-the-playlist
  — and the client marks read only the posts whose video landed in that set; a video
  that failed, or was never reached because the run stopped on quota, is deliberately
  left unread. Bulk "Add tag" does the same unconditionally (tagging implies
  filing/keeping it, and that route either tags every entry or reports one shared
  error — no partial-failure case to exclude).

  **Two bugs found live (2026-08-31), on a real 50-video batch that hit the daily
  quota partway through:**
  - `services/youtube_oauth._raise_for_quota` used to substring-match `"quotaExceeded"`
    against `resp.text[:300]` — but Google's real 403 body repeats a verbose,
    HTML-linked message at both the top level and inside `errors[0]` *before* the
    `reason` field, long enough to push it past 300 chars. Missed there, the batch
    worker treated every remaining video as an ordinary per-video failure instead of
    recognizing quota exhaustion and stopping cleanly — it just kept burning through
    the rest of the selection, each insert individually 403ing. Fixed by parsing the
    full JSON body's `error.errors[].reason` instead of truncated text, and folding in
    `dailyLimitExceeded`/`userRateLimitExceeded`/`rateLimitExceeded` alongside
    `quotaExceeded` (the intermixed 200s/403s in the batch that surfaced this look more
    like a per-second rate limit than a hard daily wall, but both call for the same
    stop-and-preserve-partial-progress handling).
  - The auto-mark-read step only ever ran from the client-side poll loop
    (`_ytPollBatchAddProgress`) started the moment the batch kicked off — but changing
    folders is a real page reload in this server-rendered app (no client-side
    routing), which kills that poll loop along with everything else on the page. The
    background job itself is unaffected (it's a server thread, not tied to the
    request), so the adds kept happening, but nothing was left to mark the results
    read once nothing was polling. `_ytResumeBatchJobOnLoad()` now runs once on every
    page load (gated on the YT account-features flag): it re-fetches the tracked job,
    and if it's still running or finished-but-unconsumed, rebuilds a `posts` array
    from the current page's `.post-item[data-post-video-id]` elements and either
    resumes the same live poller or runs the shared finished-job handler
    (`_ytHandleFinishedBatchJob`, extracted out of the poll loop for this reuse)
    directly. A post that isn't in the current view (a different folder) just can't be
    matched and is left as-is — no worse than before this existed. The job's
    `acknowledged` flag (see above) stops a finished job from re-showing its toast and
    re-running the (harmless but pointless) mark-read call on every subsequent page load.
- **Save to Pinterest (per-user OAuth)** — an outbound-only integration: a per-entry
  **Pin** button saves an article to one of the user's boards. Pinterest has no
  write-without-OAuth path, so `services/pinterest_oauth.py` speaks the **API v5**
  OAuth flow (authorize / token / refresh — the token endpoint authenticates the
  *client* with HTTP **Basic** auth, body form-encoded, unlike Google's JSON) plus
  `boards.list` (scope `boards:read`) and `pins.create` (scope `pins:write`).
  `routes/integrations_pinterest.py` owns the OAuth routes
  (`/integrations/pinterest/oauth/{connect,callback,disconnect}`) and the
  actions (`/api/pinterest/boards`, `/api/pinterest/pin`). Tokens are
  stored **per-user** (`get_pinterest_oauth_token()` refreshes on demand; "" →
  reconnect). The
  OAuth *client* creds are app-level (`PINTEREST_OAUTH_CLIENT_ID/SECRET` from env,
  both modes); only the tokens are per-user. The pin route derives the entry's lead
  image via `_derive_article_lead_image` (the **source** URL, not the `/api/img`
  proxy, since Pinterest must fetch it) and links the pin back to the entry; an entry
  with no image returns 422 (Pinterest requires an image). The Pin button is rendered
  only when connected (`pinterest_connected` context flag); the board picker is a
  lightweight client-side menu fed by `/api/pinterest/boards`.
- **Rule scope (incl. multi-feed and multi-folder)** — automation rules scope to
  `global` (all feeds), `folder` (one id), `folders` (an explicit set of folder ids —
  requested by Josh 2026-08-31, shipped 2026-09-02, `scope_id` is the ids joined by
  newline), `feed` (one URL), or `feeds` (an explicit set of URLs, also newline-joined
  — newline, not comma, since URLs can contain commas). Scope resolution is
  centralized so every runner agrees: `resolve_rule_feed_urls(conn, scope, scope_id)`
  returns the feed set (or `None` for global) for the bulk/dry-run paths, and
  `feed_in_rule_scope(scope, scope_id, feed_url, folder_feed_urls)` is the per-feed
  test the after-refresh runners use against each freshly-refreshed feed. `folder` and
  `folders` share one prewarm/lookup path — `rule_scope_folder_ids(scope, scope_id)`
  returns the folder id(s) either scope references (used to build the per-run
  `folder_id -> feed set` prewarm map once per refresh tick) and
  `rule_scope_folder_feed_set(scope, scope_id, folder_feed_map)` unions the prefetched
  sets for `feed_in_rule_scope`'s per-feed test; `feeds`/`feed`/`global` don't need
  either. Deduplicate accepts `global`/`folder`/`folders`/`feeds` (the latter two
  dedupe across a selected set, resolved via `_resolve_dedup_feed_urls`) but rejects a
  single `feed` — one feed can't cross-dedupe. The rule builder derives scope from two
  independent token pickers, both the same chips-plus-typeahead shape (no `<select>`
  involved in either — a first cut used a folder `<select>` plus a separate "+ folder"
  chips row, simplified to one picker per Josh 2026-09-02): a folder picker
  (`selectedFolderIds`; 0 = global, 1 = `folder`, 2+ = `folders`) and a feed picker
  (`selectedFeedUrls`; explicit feed picks always win over folder scope — 0 = fall
  through to folder scope, 1 = `feed`, 2+ = `feeds`). The feed picker's candidate pool
  is server-fetched from `/api/folder-feeds?folder_id=` — empty for every feed, or a
  comma-separated list of the selected folder ids for their union — and reloads via
  `onFoldersChanged()` on every folder add/remove, pruning any explicit feed pick that
  fell out of the narrowed set. Both pickers, and the "is this rule folder-scoped"
  checks that key off them (dedup's exclude-folders row, tag_filter's vocabulary
  fetch, the YouTube-playlist auto-scope override), live inside one draft-row-builder
  closure in app.js, which is what keeps this a contained rewrite rather than a
  file-wide one each time the picker shape changes.
