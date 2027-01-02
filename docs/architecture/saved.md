# Saved

Read-it-later capture, keeping, and editing a post in place.

> Split out of `ARCHITECTURE.md` on 2026-08-13. See
> [ARCHITECTURE.md](../../ARCHITECTURE.md) for the index.

## Saved articles (read-it-later capture)

A saved article is an ordinary reader entry in a per-user synthetic feed
`lectio:saved` (`allow_invalid_url=True`, `updates_enabled=False`,
`added_by='user'` so reader never deletes it). Because it is a real feed,
tenancy, read state, tags, keyboard flows and counts apply with no
special-casing — the same reason FakeFeedz uses `file://` feeds.

Saving (`services/saved_articles.py`): entry id = link = fragment-stripped URL;
the page is fetched and readability-extracted server-side, then auto-starred and
enqueued to the archive worker for offline capture. Extraction failure is
non-fatal (title falls back to the URL, the worker retries). A duplicate save
re-stars without re-fetching. The on-star destination fan-out is **not** fired —
saving *into* Lectio should not re-send the article elsewhere.

**Re-fetch follows the entry, not the feed.** A capture does not stay in
`lectio:saved` — auto-filing moves it onto the feed that really publishes it. So
`POST /articles/refresh-content` has two paths: unfiled reuses
`save_article(refresh_content=True)`, filed calls `refresh_filed_article`.
Routing the filed case through the save path would write into `lectio:saved` and
re-create the duplicate filing removed. Feed-provided entries are refused — the
next refresh would overwrite them anyway.

### Batch re-fetch

`services/refetch_batch.py` owns the pacing (`GLOBAL_DELAY`, `PER_HOST_DELAY`,
`HOST_FAILURE_LIMIT`), the host interleave, the estimate, and `run_paced` — the
serial loop returning a fixed vocabulary (`ok / archive / mismatch / dead /
failed / skipped_host`). `POST /saved/refetch-scope` and the two CLI callers all
go through it: bulk re-fetch spends someone else's bandwidth, so pacing is the
design rather than a setting, and one vocabulary stops two callers counting the
same result under different names. `run_paced` takes its clock and jitter as
arguments so tests can assert on delays instead of stubbing them out.

- **The estimate counts the per-host delay**, not the global one — a single-feed
  scope is one host, so 89 articles is 89 x 10s. An early version reported a
  15-minute run as under 4.
- **One job per user, queued not refused.** Two runs would double the rate every
  site sees. A queued scope resolves to entries when it *starts* — an hour in a
  queue is long enough for the scope to change. Runs via `_run_in_user_context`;
  a raw thread loses the tenancy user.
- **`_refetch_worker` owns the `running` flag**, not `_run_refetch_batch`.
  Clearing it per batch made the status pill blink out between queued scopes.
- **A refusal is not a failure** — only real failures count toward dropping a
  host.
- **A hand-picked selection uses the same job.** `POST /saved/refetch-entries`
  queues explicit rows (any entry with a link, not just kept ones); the queue item
  carries its `rows`, so nothing re-resolves a scope for it.
- **The batch passes `ignore_cooldown=True`.** The page ladder's 6h host cooldown is
  tripped by one URL exhausting every tier, and the batch then counted each skip as
  a failure and dropped the host after four. The batch has its own pacing and
  `HOST_FAILURE_LIMIT`, so a host that really refuses still stops the run.
- **A re-fetch never swaps a thumbnail for none.** The cached lead image is cleared
  so the new body can supply one, but restored when that body holds no image.

Progress lives in a fixed pill (`#refetch-pill`), not a toast: a job measured in
quarter-hours needs a surface that does not fade. Time remaining comes from the
job's measured pace, not the up-front estimate.

### The three re-fetch guards

Each catches what the previous one structurally cannot.

1. **Slug mismatch** — refuses a page plainly different from the stored one.
2. **Opaque URLs fall back to the stored title.** `article.aspx?p=2438407` yields
   one usable word, below the three-word floor, so the guard stood down and
   informit's section index overwrote two articles. When the slug gives nothing,
   the stored title becomes the reference — but only together with
   `looks_like_a_link_index(new_html)`, because a genuine link roundup echoes its
   own title. Calibrated on 1,192 captures (p95 anchor ratio 0.32, p98 0.46 →
   fires at 0.40 with a 20-anchor floor). Protects the *first* destruction only:
   once an entry holds the wrong page, its stored title is the wrong page's.
3. **Right article, wrong node.** Chrome extracts *identically for every post on
   a feed*, so `extraction_matches_sibling` refuses an extraction byte-identical
   to one stored against a **different entry of the same feed**. Fingerprint is
   over visible text (markup varies between runs, words do not), scoped to one
   feed (the same text under two feeds is syndication), and exempt under 120
   characters.

**The third guard remembers this run, because the archive cannot.**
`enqueue_archive` is async, so during a bulk repair entry 2 could not see entry
1's write. A 368-entry run wrote identical comment-section text to five entries
that way. The service keeps a bounded per-feed map of allowed fingerprints (300,
6h TTL, `forget_recent_extractions`). An archive-sourced refusal is deliberately
not recorded — a maybe should not become a fact.

**The archive is not evidence of current state.** It lags every repair: after
that run, 129 of 131 repaired entries still looked damaged in the archive, and
the same lag had inflated the original count (327 of 594 flagged were fine).
Find candidates in the archive; decide against the **reader**, which is what a
person reads. `sibling_extraction_entries` is the same judgement in bulk and
lives beside the guard, so a repair script cannot drift from what prevents the
damage.

Scope is kept articles (starred or tagged) with an `http(s)` link — an unkept
feed entry is rewritten by the next refresh anyway.

**A re-fetch moves Received, never Pub.** Surfacing a capture by writing
`published = now` corrupted the data it sorted by, and under a Pub-oldest sort
did the opposite of surfacing. 101 entries had lost their real dates this way,
some by 16 years. `replace_entry_content(bump_received=…)` moves both received
columns — `first_updated` (backs `Entry.added`, the render-path sort) and
`recent_sort` (backs the SQL fast path); they can disagree for entries written
outside the normal path. `scripts/restore_bumped_publish_dates.py` repairs the
damage from `archived_entry.published_at`, cross-checked against `recent_sort`,
forward drift only — all 101 agreed.

### The guards protected re-fetch, not recapture

The three guards above sit in `refresh_captured_article` (`services/saved_articles.py`),
reached from the "Re-fetch content" button and `_maybe_autofetch_on_keep`. A second
path rebuilds the same `readability_html_zlib` column without going through any of
them: `StarredArchiveService._archive_entry`, run by every normal `enqueue_archive`
call and, at scale, by `scripts/recapture_archived_entries.py` (delete a `complete`
archive row's assets, then re-enqueue — the only way to force a rebuild, since
`enqueue_archive` is a no-op against a `complete` row). Found investigating a report
that a refetch had replaced a post with unrelated content: `_archive_entry` fetched
the source page fresh and ran `Document(source_html).summary()` straight into
`readability_html_zlib` with no mismatch check at all — and that column is not a
fallback for orphaned entries only. `_resolve_archived_readability_html` (main.py)
feeds both Reader View (`/entries/readability`) and the e-ink `/read` view, and it
prefers the archived copy over a live fetch for **any** starred entry with a
complete archive. A recapture landing on a parked/replaced page would silently
become what Reader View shows from then on, with no snapshot to revert — the
recapture script deletes the old row before the new fetch even runs, so there was
nothing left to fall back to.

Fixed by reusing guard 1 (slug/title mismatch, `_page_is_a_different_article`)
inside `_archive_entry` itself, comparing the freshly-fetched page's title against
the URL slug and against reader's own stored `entry.title` (untouched by the
archive deletion). On a mismatch, `readability_html` stays empty rather than
storing the wrong page — `content_html`/`summary_html` are unaffected either way,
since both come from reader's stored entry, never from the live fetch. Guard 2
(opaque-URL link-index fallback) was not ported — it needs the *old stored
title* as a positive reference, which `_archive_entry` overwrites unconditionally
from reader on every run regardless of outcome.

A fourth, `is_richer`, applies only to the automatic callers (auto-refetch on keep, ingest full-content fetch), including the archive
fallback: the stored body stays unless the fetch has more text (`_autofetch_is_richer`; images only break a tie, since the extractor
prepends the page's og:image and a blurb with a share card would otherwise win). "Thin" can just mean a short post, and tagging a one-
line shell command had it replaced by the site blurb (2026-10-19). A refused fetch writes nothing, puts no host in cooldown, and is
remembered for 24 hours per entry so a later star or tag edit doesn't fetch again. The Reader View route applies the same plausibility
test to the archived copy as the e-ink reader.

**Guard 3 was wrongly believed unavailable, and its absence caused real damage
the same day.** `extraction_matches_sibling` was first assumed to be scoped to
`refresh_captured_article`'s in-memory batch dedupe with "no equivalent notion
in the archive worker's queue" — wrong: it is a `StarredArchiveService` method,
the same class `_archive_entry` belongs to, already DB-backed (checks every
other `complete` row of the feed) *and* has its own in-run memory for a batch
that hasn't landed in the DB yet. The 1MB+ recapture sweep run the same day hit
exactly the shape it exists for: guitarworld.com's retired `/lessons/<slug>`
URLs now all 301 to a generic "Lessons Coverage | Guitar World" category page —
whose title shares the word "guitar" with essentially every slug on the feed,
clearing guard 1 every time. Found live from a user report ("Reader View on
this one looks like just nav stuff"); a scan afterward found **1,524 entries
across 230 feeds** already carrying a sibling's extracted text this way —
including commandlinefu.com and informit.com, the two sites guard 3 was
originally built for, now recurring in this second path. Fixed the same way as
guard 1: `self.extraction_matches_sibling(feed_url, entry_id, candidate_html)`
checked before committing, `readability_html` stays empty on a match rather
than storing the boilerplate.

### A guard-refused entry still needs somewhere safe to fall

Refusing to store a mismatched page (above) closes the write-time hole, but the
1MB+ recapture sweep run the same week surfaced the read-time half of the same
problem: `entry_readability` (`GET /entries/readability`, the desktop Reader
View button) and `resolve_reader_article_html` (the e-ink `/read` view) both
called `_resolve_archived_readability_html`, and on empty — a guard refusal, or
a live fetch that failed outright — fell straight through to *another* live
fetch of the same page (`build_readability_response` / `fetch_readability_article`).
For an entry whose source has moved or been squatted, that second fetch is just
as likely to succeed and show the wrong thing as the first one that the guard
already refused — it does not know the guard fired, only that the archive had
nothing.

Fixed by checking `StarredArchiveService.has_complete_archive` before that
second live fetch: a *kept* entry (starred or tagged — a complete archive row
exists) with no usable readability copy now shows its own stored
`content_html` (reader's copy, from `get_entry_detail`, never touched by any of
this) instead of re-fetching. Scoped specifically to kept entries with an
archive — an ordinary entry that was never starred has no archive at all, and
must still reach the live fetch below it; that is the whole reason Reader View
exists, to recover a full article from a thin RSS stub. Gating on
`has_complete_archive` rather than "archived_html is falsy" is what keeps that
distinction: both are falsy for "never archived," only one of them means "archived,
but this piece came back empty."

`resolve_reader_article_html` already had a similar-looking fallback
(`_reader_copy_is_richer`, for the illogicalcontraption case — an implausibly
*short* archived copy losing to richer stored content) but its guard required
`archived_html` to be truthy, so a fully empty archived copy skipped it
entirely and went straight to the live fetch same as `entry_readability` did.
Broadened the same condition rather than add a second branch.

**The stored-content fallback has its own hole when there is no stored content
either.** Clearing the 994 sibling-boilerplate rows below (`content_html`
falls back to nothing for 581 of them — the feed only ever shipped a stub, so
these entries' *only* real copy was the now-blanked archive) sent
`resolve_reader_article_html`/`entry_readability` straight to a plain,
unguarded `fetch_readability_article`/`build_readability_response` call — the
same live fetch that has no idea the URL redirects to a dead hub, because
nothing about it changed. Confirmed live on the entries that started this
whole investigation: clearing their corrupted archive made Reader View show
raw, unstyled widget markup (a `Lessons` page's `wdn-listv2` grid, 138K chars)
instead of the earlier boilerplate — worse, not better, for exactly the
population with nothing to fall back to.

Fixed with `looks_like_a_link_index` (guard 2's structural anchor-ratio check,
already built for the opaque-URL branch of `_page_is_a_different_article`) at
both live-fetch call sites: `build_readability_response` refuses to build the
article template around a link-index extraction and shows the honest "could
not extract" message instead, and `resolve_reader_article_html`'s live-fetch
branch treats one the same as a failed fetch and falls through. Applied to
*every* live fetch, not scoped to kept entries — a page that reads as a link
index is never a real article, whether or not the entry has an archive to fall
back to, and the check is self-contained (structural, no stored-sibling
dependency), unlike `extraction_matches_sibling` which needs a persisted
sibling to compare against and would have found nothing here — clearing all
994 rows in the same pass left no reference to match against.

### Whole-page capture (`mode="full"`)

Swaps `fetch_readability_article` for `fetch_full_page_article`: same sanitizer
and tail, but the body-selection step keeps everything. Readability does not
merely under-extract on document-shaped pages, it picks the *wrong node* — on a
DocBook export (84 `<p>` across 68 `<div>`, 13 `<pre>`) it returns one
shell-session `<pre>` and drops the prose, because it scores by paragraph
density.

On both save and re-fetch, because the re-fetch form only helps once an entry
exists. **Never the default, matched exactly against `"full"`** so a stray value
cannot widen a capture — on a blog-shaped page it keeps the chrome readability
strips. The modal checkbox resets on every open: it describes one page's shape,
not a preference. The UI gates on a per-entry `captured` flag, not feed identity;
gating on the feed stripped the escape hatch from every filed article.

### Per-site capture adapters (`services/site_content_plugins.py`)

Four things a site can override, all defaulting to "no opinion" so an unlisted
site behaves exactly as before:

- **`prefers_full_page`** forces `mode="full"` for pages whose content IS their
  images. Readability scores by paragraph density, so on a basslessons.be
  transcription (six sheet-music scans in `div.transImgBorders`) it keeps the one
  scan it ranks highest, drops the other five, and promotes the cookie banner
  above them. An explicit `mode="archive"` still wins — the user asked for the
  snapshot.
- **`extra_embed_html`** supplies an embed the page never ships. This is the case
  `_reinject_readability_embeds` cannot reach: that recovers iframes present in
  the fetched HTML, but basslessons ships an empty `div.videoMask` and fills it
  from `POST /ajax/a_transcriptionVideo.php` (`trans_id` = the link's `?i=`).
  One guarded POST, JSON out, and only the `<iframe>` is taken from the payload.

- **`strip_selectors`** names chrome to remove before extraction. Full-page
  keeps every node by design, including nodes the page never shows: basslessons
  ships its consent banner as `display: none` first in the DOM, so the first
  capture opened with ~700 characters of cookie policy ahead of the music. Scoped
  to the site, so full-page's "keeps everything" contract is unchanged elsewhere.

- **`content_selectors`** also applies on the readability path (`extract_readability_article`), not just source-article capture: when a
  plugin names the body, that slice goes through the whole-body extractor. The Sound Publishing papers (Renton/Kent/Issaquah Reporter)
  need it — their photo gallery is slides with almost no text, so density scoring dropped the photos and kept the page around them.

- **`strip_selectors` on a CMS carousel**: howtogeek.com (Valnet) renders each gallery four times (main slides, thumbnail strip, expanded
  strip, lightbox swiper) and hides three with JS; Reader view has no JS, so a 13-photo gallery showed 52 images. The plugin strips the
  three duplicate lists. Other Valnet sites likely share the markup (`.valnet-gallery`) but are unverified.

- **`embed_at_top`** places that embed after the article's first heading rather
  than at the end: the scans are a reference you scroll, the video is the point.

The caption drawn under the hero is deliberately NOT a plugin concern. It comes
from `entry_lead_images.image_alt`, filled by the lead-image strategy scraping
the source page, and it is already user-controlled per feed by `caption_source`
(Feed Properties → Caption). Stripping the alt attribute at capture would have
suppressed the caption by taking away what a screen reader announces, to
duplicate a setting that already exists.

The append runs *after* extraction, so `_append_site_embeds` sanitizes its own
block — otherwise the iframe would join already-sanitized output and never meet
`_sanitize_iframe`. A rejected embed is dropped silently rather than failing the
capture. `youtube-nocookie.com` was already on the embed host allowlist.

Both hooks fire per entry — on Re-fetch and on the star/tag auto-fetch — never as
a bulk pass. Rewriting a whole feed's stored bodies in one go is irreversible;
that is how a Standard Ebooks body was lost on 2026-08-12, recovered only from a
backup.

### Entry points

The **+ Save Article** modal, a bookmarklet (`GET /articles/save?url=…` — a
top-level navigation, so the SameSite=Lax cookie rides along), and
`GET|POST /api/save` for share sheets. `/api/save` follows the Fever model:
session/CSRF-exempt, authenticated by `username` + per-user API token, bound with
an explicit `tenancy.user_context` before the threadpooled save.

**Extension save protocol** (`POST /api/bookmarklet/save`) implements the Readit
extension's wire format `{token, url, html, title}`. The point is `html`: the
**rendered DOM from the user's authenticated browser**, so paywalled and
bot-walled pages arrive with full text and the server performs no fetch. Auth is
token-only (the payload carries no username); CSRF-exempt with a wildcard CORS
preflight — safe because auth is in the body, not cookies — which is required
since the extension's `host_permissions` do not cover third-party backends.
Captured HTML is capped at 6.5M chars.

A captured-DOM save of an already-saved URL is a deliberate re-capture (the user
often cleaned the page first): extraction re-runs, content is replaced by direct
column write (EntryData has no setter), and it bumps to the top. A pinned title
is never clobbered; URL-only re-saves stay light no-ops. One special case: a
capture made *from inside Lectio* would bookmark Lectio's own UI, so
`_unwrap_lectio_reading_url` detects an on-instance URL and stars the wrapped
entry instead. If that entry has aged out but its id is itself an http(s) URL
(common — many feeds use the article URL as the guid), that URL is saved
normally.

### PDFs

A saved PDF link, or a PDF uploaded from the Save Article modal, becomes an ordinary article built by `services/pdf_article.py`: text as
paragraphs, each page's images after its text. No layout reconstruction and no OCR. The original and the images are written straight to the
starred archive, ignoring the feed's attachment-extension policy, **before** the capture is enqueued so the worker never fetches the link as
a page. Their source URLs use a `lectio-pdf:<sha>/…` scheme that is never fetched; it is only the key `rewrite_html_assets` swaps for the
local copy.

Because the scheme has no origin to fall back on, the pane rewrites it whether or not the entry is starred, dropping a duplicate capture
moves those links to the survivor, and only kept entries ever get a body that references them. The worker rebuilds the files for a capture
whose first fetch failed or whose archive was removed and re-added. Extraction is bounded (pixels, image attempts, content stream size,
text, wall clock) because a tiny PDF can demand minutes of pure-Python work.

An upload has no URL: its entry id is `lectio:pdf/<sha>`, it has no link and can't be re-fetched, and removing its archive removes the only
copy. A link is detected by a `.pdf` path or the response's content type (the latter costs a second request, since the page ladder decodes
bodies as text), capped at the attachment size limit.

### Saved Articles sidebar view

The tree's top row opens the all-starred view (`star_only=1` at root) with an
unread-starred badge, kept live client-side on single-post toggles (bulk
operations let it drift until the next render).

Saved mode and Feeds mode are **mutually exclusive tree blocks**; the pane-swap
path toggles them in `updateScopeActiveState`, since it never re-renders the
tree. Entering Saved opens on **All** and stashes the current read filter in
`resume_read_filter`; **All Feeds** exits star mode and restores it. Within star
mode the read filter **composes** rather than being ignored — only `history`
stays exclusive, since it sorts by read time. Archive-only orphans are excluded
from unread narrowing: they are read by definition.

Clicking the header is an expand-only landing (`saved_home=1`) — loading the
whole backlog is expensive. The sublist runs **All** … **Uncategorized**. The
`lectio:saved` feed is excluded from the Uncategorized *display* set but stays in
its *view* set, so the sublist reaches its entries.

### Tag-as-keep — the unified Kept view

A post is kept — offline-archived, never auto-pruned — when it is starred **or**
manually tagged. Tag is "keep forever", Star the lightweight to-do. The archive
(`archived_entry`) is independent of `saved_entries`, so tagging can enqueue a
capture with no star row.

- **Enqueue on tag.** `set_manual_tags_for_entry` archives on the first tag and
  releases on the last one removed *and* unstarred; the star toggle is guarded
  the same way. Shared guard: `_entry_should_keep_archive` (starred OR ≥1 manual
  tag), so dropping one axis never wipes an archive the other needs.
- **Kept view.** `list_entries_for_feeds` with `star_only=1` filters on star OR
  tag: a `tagged_entries_set` is unioned with `saved_entries_set` into
  `kept_entries_set`. `saved_entries_set` still drives the per-row `saved` flag.
  Counts use the union too.
- **Kept-but-unsubscribed feeds.** reader requires a feed to exist for its
  entries, so unsubscribing a feed carrying curation defaults to keep
  (`keep_entries=1`): folder rows go, the feed is disabled and recorded in
  `kept_feeds`, pending captures are flushed, and `purge_orphaned_feed` is *not*
  called. Hidden at the source — `get_all_reader_feed_urls()` subtracts
  `get_kept_feed_urls()` — while the Kept view unions them back, grouped under
  their original feed name. Re-subscribing clears the row.

**Tagging orphan archives.** An orphan (feed gone from reader, capture survives)
had working stars — `apply_star_state` writes `saved_entries` by
`(feed_url, entry_id)` with no reader dependency — but tags piggyback on reader's
`entry_tags`, keyed to a `resource_id` that no longer exists, so tagging silently
no-op'd while reporting success. `orphan_entry_tags` gives tags the same
independence, as a **fallback only**: every manual-tag entry point tries reader
first and falls back only on a miss. The post list builds orphan rows separately (`merge_orphan_saved_entries`), so a field the row
template reads from live rows (`has_tags`, `applied_tags`) has to be set there too.

**A surviving capture is not itself a keep signal.** The orphan detail used to
hardcode `"kept": True` because a capture existed — weaker than everywhere else,
where kept means star OR tag. Of 1,279 orphans, 1,089 were genuinely starred and
190 carried neither. Both flags now reflect the real signals, and
`get_orphan_saved_entries` filters before the Kept view sees a row. Direct links
still open (the fallback does not gate on curation).

**Orphans and search.** Orphans have no reader row, so SQL-narrowed search cannot
reach them; they used to be dropped from search entirely.
`get_orphan_saved_entries` now takes `search_terms` and matches in Python against
title/link/feed_title/author — same AND rule, same tokenization. Metadata only:
decompressing every archived body per search costs more than the orphan set
justifies.

**A kept feed's union was missing the same folder-scoping gate the synthetic
`lectio:saved` feed already has.** `get_kept_feed_urls()` belongs to no folder
(folder rows were dropped on unsubscribe, per "Kept-but-unsubscribed feeds"
above), so like `SAVED_FEED_URL` it should only widen the root/Uncategorized
Saved view — but it was unioned into `entry_feed_urls` unconditionally
whenever `star_only` was set, in both `_home_inner` and `_resolve_view_posts`
(the Select-All-visible scope resolver). Reported live 2026-09-17: a feed
that had been unsubscribed and later resubscribed left a stale `kept_feeds`
row (a separate, smaller issue — "Re-subscribing clears the row" above is the
intended behavior and normally holds, per `test_readd_clears_kept_state`;
this one row didn't for reasons not tracked down), and every folder's Saved
view showed that feed's starred posts at the top, not just the root view.
Fixed by folding `get_kept_feed_urls()` into the exact same
`selected_folder_id in (root_id, UNCATEGORIZED_FOLDER_ID) and not
selected_feed_url` gate `SAVED_FEED_URL` already used — the stale row itself
is harmless now regardless of whether it ever gets cleaned up, since the
union it feeds is correctly scoped either way.

**Why the 190 were deleted.** Once kept meant star-OR-tag they appeared nowhere
— not the Kept view, not search — with no path back except a bookmarked URL. An
item you cannot find is one you cannot curate.
`scripts/purge_uncurated_orphan_archives.py` deletes exactly that set via the
`delete_archive` cascade. A curated orphan is untouched however dead its feed.

### Search: why reader's FTS index is retired

The kept branch runs *ahead* of the generic search fast path, so for a long time
it took no fast path at all — ~11k `get_entry` lookups, ~19s per search.
`_filter_star_keys_by_search` narrows keys in SQL first: ~1.2s.

reader's FTS is deliberately unused. `search_entries` builds a highlighted
snippet per result at ~7.8ms/row — 76s for one common term across 133k entries,
*worse* than the scan it replaced. `_search_entry_keys_in_sql` gave the Feeds
view the same treatment: `python` 19.7s → 1.45s, `guitar` 9.3s → 1.3s.

Two consequences. The two surfaces now share a predicate, so they agree — a Feeds
search reaches article text, not just metadata (`coffee`: 833 → 1,237 hits) — and
both inherit the raw-HTML caveat, since content is matched as stored. And when
the feed set fits under SQLite's 999-variable limit the scope goes into the
query, so `LIMIT` applies to visible rows; above that it matches unscoped and the
caller drops out-of-scope feeds. On any SQL error the helper returns `None` and
the caller post-filters in Python.

Nothing called `search_entries`, and the index was not free: 1.3ms per new entry
on every refresh, plus **564MB against a 743MB reader DB**. It is no longer
built, enabled or updated. `scripts/drop_search_index.py` reclaims the space —
`disable_search()` alone does not, because the DROPs land in the WAL and SQLite
never shrinks a file, briefly *doubling* disk use. The index is derived, so
`enable_search()` + `update_search()` rebuilds it; that walk takes minutes, which
is why dropping it is a script rather than a startup side effect.

### Auto-filing saved articles

`services/saved_autofile.py`, driven from Settings → **Utilities**. An imported
read-later library is mostly articles from feeds already subscribed, so they can
be filed onto their real feed — which collapses cross-feed duplicates for free,
since `_move_entry_to_feed` matches by GUID else normalized link.

Matching is by **article host**, from two independent signals:

- **evidential** — which subscribed feed already carries entries on that host;
- **declarative** — the hosts a feed advertises (its own URL host and its `link`
  host).

Entry links alone fail twice: a feed subscribed but not yet fetched has no
entries, and a link-proxying feed (FeedBurner) points its evidence at the wrong
host. 696 of 2,881 feeds advertise a site on a different host than their feed
URL; adding the declarative signal took unmatched articles from 698 to 66.

A declared host makes a feed a *candidate*; it makes it *confident* only when the
feed is also stocked (`feed_sizes` ≥ `MIN_SUPPORT`). Without that, a scraped
one-article URL on the right host would collect the site's whole backlog —
measured, `guitarworld.com`'s target had 77 supporting entries while
`guitarplayer.com`'s only candidate had **one**, and filing 303 articles into it
would have been wrong. Two guards decide what may be pre-approved: `ambiguous`
(more than one on-host feed) and `support` (below `MIN_SUPPORT` → shown, not
pre-checked). The service is pure — it takes extracted rows, not a reader — so
the guards are testable without a database. Preview is read-only and strips
`entry_ids`; apply takes the target from the request rather than recomputing it.

**Filing is batched, and has to be.** `_move_entry_to_feed` runs at ~17
articles/second, so an uncapped call over 1,300 articles is cut off in flight —
observed as `status 0, 16180ms` with 278 articles really filed and the UI looking
untouched. Each call caps at `_AUTOFILE_BATCH` and reports `remaining`; the
client loops. A batch reporting work outstanding while moving nothing breaks the
loop rather than spinning.

**Moving a saved article deletes its source.** `_move_entry_to_feed` normally
leaves the source (reader cannot delete feed-provided entries), but
`lectio:saved` entries are `added_by='user'` and properly deletable, so the
source is hard-deleted once the move succeeds. Without this the backlog never
shrank as it was filed, and duplicate scans re-read husks.

**A synthesized target gets a real date, not whatever reader defaults an
absent one to.** When no existing entry matches in the target feed,
`_move_entry_to_feed` (and `migrate_entry_to_new_host`'s identical synth path)
creates one via `reader.add_entry(ed)`. `ed["published"]` used to be set only
`if src.published:` — true for a real date, but also (falsily) skipped for a
source whose only "date" is a feed-supplied garbage value real_published_date
already treats as invalid (e.g. epoch-0), leaving the synthesized copy with no
`published` key at all. Reader then has nothing to fall back to either, while
the synthesized entry's own `added` (ingest time) is simply *now*, since it
was just created — so the same post reads as ancient wherever something sorts
on the raw column and brand new wherever something displays via the
`entry_effective_date` fallback (`published`, else `updated`, else `added`).
Reported live 2026-09-12 (mid-triage, moving misfiled guitarworld.com posts
into the real feed) as dozens of just-moved entries suddenly at the top of the
Inbox reading "Now" — "confusing as hell." Fixed by setting
`ed["published"] = entry_effective_date(src)` instead of the raw attribute:
the *source's* effective date, under the identical chain every other
date-based view already agrees on, rather than leaving the synthesized copy
to fall through reader's own default.

**`_move_entry_to_feed` now also accepts an orphan-archive source.** Its very
first step, `reader.get_entry((feed_url, entry_id))`, used to return `None` —
"Entry not found." — for a starred entry whose feed is gone from reader
entirely, or whose subscribed URL merely drifted (a trailing slash added or
dropped on resubscribe) out from under an old star. Reported live 2026-09-14:
142 MakeUseOf stars stuck exactly this way after the feed's URL lost its
trailing slash — reader had zero entries under the old `.../feed/`, only
`saved_entries` and the starred archive still pointed at it. The move helper
now falls back to `starred_archive_service.get_archived_entry_detail`, same
source `_build_orphan_entry_detail` already uses, whenever `reader.get_entry`
misses — title/link/date/body come from the archive, manual tags come from
`orphan_entry_tags` instead of `reader.get_tags`, and the source is always
treated as read (an orphan carries no reader unread state to inherit). There
is no reader entry to hard-delete on this path, unlike the Saved-Articles
case above, so only the archive capture is re-homed (`rekey_archive`, or
`delete_archive` if the target already has a complete one) — the source's
`saved_entries`/`orphan_entry_tags` rows are already cleared by the normal
star/tag-move steps that run either way.

**Barred targets** (`_autofile_excluded_targets`, on preview *and* apply): Saved
Articles itself, and every YouTube feed — a saved page is never a channel post,
and channels routinely share a name with the blog they accompany. For the same
reason the picker shows each candidate's **feed URL** inline, and folds it into
the option label when two candidates share a title: feed titles are frequently
unlike their URLs (`rss.beehiiv.com/feeds/XYZ.xml` titled "The Woodshed").

**Two different "this isn't a feed" decisions**, labelled apart because they can
appear on the same row:

- **`non_feed_subscriptions`** (*not a feed*) bars a **subscription** from being
  a destination — some subscriptions are a single article URL on exactly the
  right host, the target you would pick by mistake. The subscription is left
  alone; it is also barred on the apply path.
- **`autofile_non_feed_hosts`** (*one-off saves*) settles a **host** whose saves
  never came from a feed. The filer can only observe that nothing matches, so it
  re-proposed them forever. Purely a worklist decision — the articles are
  untouched — reported back collapsed with an undo, keyed on `article_host()`.

**Reviewing an ambiguous host by hand.** Each row links to
`list_feed_url=lectio:saved&read_filter=all&q=site:<host>`. `lectio:saved` holds
only articles not yet attached to a feed, so this drops already-filed posts; it
is synthetic, so `filter_feed_urls` allows it explicitly. `site:<host>`
(`_split_site_terms`) matches the entry's *link host*, boundary-checked, never
the body text, and forces the full-scan path so nothing is clipped.

**Nothing in the plan is ever pre-checked.** `confident` drives a *label*, never
a selection — a scan result is a claim, not an instruction.

### Unstarring tagged articles

`services/unstar_tagged.py`, Settings → Utilities. After the tag-as-keep flip a
tag keeps an article on its own, so a star on an already-tagged article is
redundant and only clutters the read-later queue. Nothing is lost: pruning
protects both axes independently, and the route only enqueues archive removal for
an entry with no manual tags. Only the star row is deleted. The service is the
pure decision layer; DB access and cache invalidation stay with the route, which
recomputes the plan server-side rather than trusting a client id list.

**The UI inverts the API's opt-out on purpose.** The endpoint takes `keep_tags` —
tags to *protect* — but rendering that directly would show ~58 tags pre-checked,
making "unstar everything" the default and *unchecking* the destructive act. The
panel selects tags to **clear** and derives `keep_tags = affected − selected`, so
an empty selection is an empty action. Pinned by tests because it looks
redundant.

**Per-tag counts cannot be summed.** An entry is protected by *any* kept tag, so
an article tagged both `python` and `books` survives a `python`-only selection
while being counted in that row. Every change re-requests the preview and shows
`to_unstar`, with an out-of-order guard. Queue-like tag names (`read`, `todo`,
`later`, …) are excluded from "select all topical tags" — there the star *is* the
queue.

## Saving an article you already subscribe to

An extension save used to create a `lectio:saved` entry unconditionally, so an article you already follow ended up as two posts — and they were never equivalent. The feed entry carries the publisher's tags (`entry_feed_tags`) and keeps updating; the capture carries a body the server often cannot fetch at all (Medium and treblezine refuse this host outright). Split apart you get an article with tags and no text beside one with text and no tags, which is exactly what happened to a Medium post on 2026-07-26 — before a "move to feed" onto the empty twin dropped its 44KB body entirely.

`save_article` now takes an injected `find_existing_entry`. `main._find_subscribed_entry_for_url` resolves an article URL to an entry in another feed by **canonical link**, not id: the two rarely agree (Medium's guid is `/p/<hash>` while the URL is the long slug) but both carry the same `link`, and `get_dedupe_host_aliases` folds declared domain migrations in. A feed-provided entry wins the tie — it keeps updating and holds the tags a capture cannot supply.

The merge keeps whichever body is longer, pinned through `entry_content_overrides` so the feed's thinner copy can't overwrite it on the next refresh, then applies the resurface a save already implies: star, un-archive, mark unread. A save that finds nothing behaves exactly as before. Without the hook — any caller that doesn't pass it — behavior is unchanged, which is what keeps the service testable in isolation.

This is the primitive the cross-feed duplicate work (Plan #6) needs as well: a save that merges is a duplicate that never happens.

## Re-fetch on keep

Both Star and Tag already `enqueue_archive`, so an offline capture (page +
readability) is taken on either. That capture is what Read Mode and
`/entries/readability` read. It does **not** touch the entry pane, which shows
stored feed content — so a truncated feed still showed its teaser there.

`_maybe_autofetch_on_keep` closes that, narrowly:

- **Only when the stored copy is thin**, judged by `_archived_copy_is_plausible`,
  the same test the reader uses to reject a failed extraction. Re-fetching a good
  copy can only make it worse — the live page may now be a paywall, a cookie wall,
  a 404, or a readability miss that locks onto a sidebar (the illogicalcontraption
  case). Overwriting a good article at the exact moment the
  reader marked it worth keeping is the failure being avoided. An ellipsis-cut
  excerpt plus a "Read X on Y." trailer (`_is_truncated_teaser`) still counts as
  thin: the trailer alone can clear the length floor.
- **Only from the star and tag ROUTES**, never from `set_manual_tags_for_entry`.
  That service is also driven by the feed auto-taggers, at ingest, across
  everything a refresh just delivered — hooking it would turn one refresh into a
  burst of outbound requests at a single host.
- **Never for a `lectio:saved` capture**, which was fetched from the page already.

It runs off-request through `_run_in_user_context`, since a bare thread would lose
the tenancy user and fetch as the default one.

**A refusing host is remembered.** Because this is a side effect of tagging rather
than a request, a site that declines us must not be re-asked on every tag —
DeviantArt answers this server with 403 every time, and tagging across a watchlist
would be dozens of requests it has already refused. After a failed automatic
re-fetch the host is paused for six hours (in memory; it is a politeness memo, not
a record, and it is bounded). Manual Re-fetch ignores the pause entirely: that is
a person asking on purpose.

**The mismatch guard was too blunt, and it broke this feature on arrival.**
`_page_is_a_different_article` compared the URL slug against the fetched *title*
only, and refused on zero overlap. But a descriptive slug and a specific title
disagree routinely: whiskyadvocate.com/peated-whisky-cocktail-for-summer is headed
"Charred Garden Smash", the drink's name, sharing not one word with its own slug.
That refused the manual re-fetch and the automatic one alike — one bug reported as
two. The guard now also consults the fetched **body** before refusing, which does
not weaken what it was built for: a parked "Empowering Relationships" page does not
mention ornaments or dingbats either, and a section index does not discuss the
article it replaced. Zero overlap across title *and* body is a far stronger signal
than zero overlap with a title, which is normal.

**Re-fetch is available on any entry with a link** (2026-08-02). It used to
require a capture, star or tag, on the reasoning that the next feed refresh would
undo the replacement — but the **pin** is what prevents that, and
`refresh_captured_article` applies it to every non-capture entry
(`pin_content=not is_capture`) regardless of whether anything keeps it. The gate
was guarding a hazard already handled, and its practical effect was that repairing
a truncated post meant tagging it first, filing something you may not want filed
just to read it properly. The real protections are unconditional and stay: the
mismatch guard, and the pre-replacement snapshot in `entry_content_edits` that
makes any re-fetch one click to Revert. Kept-ness still decides one thing — the
offline **archive** enqueue, since a capture with no keep signal holding it is
precisely the husk the unstar path has to clean up.

Separately, the right-click **Re-fetch** items gate on `data-post-kept`, and only
starring kept that attribute current: tagging re-rendered the entry *pane* and
left the list row — the thing actually right-clicked — stale until a reload. The
tag handlers now sync the row from the server's reply (`data.tags`, the normalized
and capped set), OR-ing the star back in so clearing the last tag off a starred
post does not un-keep it.

### The open pane didn't notice its own auto-refetch landing

`_maybe_autofetch_on_keep` runs off-request specifically so the star/tag click
stays instant — but that means the pane has already rendered the stale stub by
the time the background thread's re-fetch actually lands. Reported live
2026-08-30 as what looked like a bad extraction (an entry rendering with only
its embedded video, no body text); root-caused via a second repro the same
day: the DB already held the full article seconds after tagging, but the open
pane kept showing the stub until closed and reopened. "A manual re-fetch fixed
it" in the original report was most likely just forcing a re-render onto
content the background fetch had already filled in, not a better extraction.

Fixed by giving this call site the same job-record shape `_refetch_jobs`/
`_yt_playlist_batch_jobs` use for the bulk re-fetch and YouTube-playlist status
pills — but keyed per `(feed_url, entry_id)` in a `_PerUserDict`, not a single
running slot, since many stubs can be mid-refetch across different panes/tabs
at once and each poller only cares about its own entry:

- `_maybe_autofetch_on_keep` now returns `True` when it kicked off (or found
  already running) a background job for this entry, and stores a small job dict
  — mutated in place from inside the background thread, the same by-reference
  pattern `_refetch_worker` uses, so the update needs no tenancy re-binding.
- The star (`/entries/saved`) and tag (`/entries/tags`) routes' JSON responses
  gained an `autofetch_pending` flag built from that return value.
- `GET /entries/autofetch-status?feed_url=&entry_id=` is the poll target — a
  three-state reply (`pending` / `done` with `success`), no job history or
  cancel, unlike the bulk endpoints' fuller status payload; this one job only
  ever needs "is it done yet."
- `pollAutofetchAndRefreshPane` (app.js) starts polling when a star/tag
  response carries `autofetch_pending`, checking the pane is still open on the
  *same* entry on every tick before it fetches again (the user may have
  navigated on) and re-rendering via `loadEntryPaneWithoutFullRefresh` once the
  job resolves successfully. ~30s across 15 ticks, generous for one
  readability fetch; a still-running job past that just stops polling quietly
  rather than nagging.

### The re-fetch date picker: Now / Original / Pub date

Raised 2026-08-23, decided 2026-08-24. `replace_entry_content`'s
`bump_received` was a binary "surface it at the top" or "leave it alone" —
right for the two cases that motivated it (a deliberate single re-fetch
should bump; a bulk Refetch-All across dozens of old articles should not,
since bumping every touched `saved_at` at once used to dump the whole
Inbox's order onto whatever finished last), but with no way to say "put it
where the article's own publish date would sort" instead of either "now" or
"nowhere new."

`date_choice` (`refresh_captured_article`, threaded down from `POST
/articles/refresh-content`'s form field) adds that third position and
overrides `bump_received` outright when set:

- **`"now"`** forces the bump — the button explicitly asking to surface it.
- **`"original"`** forces no bump — same effect as `bump_received=False`,
  named for what a person reading the menu sees rather than for the
  implementation.
- **`"pub"`** bumps to the entry's own `published` date instead of today.
  Deliberately still not touching `published` itself — that field moving on
  a re-fetch is the older, already-fixed bug this whole area exists to
  avoid (see the "It used to move `published` instead" note above): a
  re-fetch does not republish the article. What "Pub date" changes is where
  the **Received** columns (`first_updated`/`recent_sort`/`saved_entries.
  saved_at`) land, via a new `replace_entry_content(bump_to=...)` — the same
  columns "now" already moves, just aimed at a different target datetime
  instead of `datetime.now()`. Falls back to "now" when the entry has no
  published date to land on.
- **Unset** (the menu's default — nothing pre-selected, same "nothing pre-
  checked" convention as the dupe scans) preserves the pre-existing
  `bump_received=None` behavior exactly: a capture bumps, a feed entry
  doesn't. Existing callers (the batch Refetch-All worker, which explicitly
  passes `bump_received=False`) are untouched — `date_choice` is additive,
  not a replacement for `bump_received`.

**The unset default is now shown, not just true (2026-08-30).** Asked directly: "if I don't pick
one, what happens?" — the picker's own "nothing pre-selected" convention meant there was no way to
tell without reading the code. Fixed by mirroring the server rule client-side as a passive hint —
`contextPostCaptured ? 'now' : 'original'` gets a dashed `.ctx-refetch-date-opt--default` outline,
deliberately distinct from the solid `--active` fill an explicit pick gets, so it reads as "this is
what happens" rather than "you already chose this" (a pre-checked-looking chip would misrepresent
the choice, the same reasoning as the dupe scans' own nothing-pre-checked rule). Recomputed on every
menu open alongside the existing reset, using the same `data-post-captured` attribute the Re-fetch
guard already reads.

**Why `saved_at` needed its own fix alongside this.** The star-order bump
used raw SQL `CURRENT_TIMESTAMP`, which cannot be pointed at an arbitrary
date — landing the Received columns on the pub date while `saved_at` still
jumped to literal now would have reordered the Inbox one way while showing
"received" dated another. Both now write the same computed `stored_received`
string.

**UI**: the post context menu's Re-fetch flyout gained a "Land on:" row of
three toggle buttons above the existing Content/Full page/From Internet
Archive buttons — pick a date target once, then whichever re-fetch mode is
clicked uses it. A toggle, not a required radio choice: clicking the already
-active option clears it back to unset. Reset every time the menu opens for
a (possibly different) post, in `updateRefetchGroupVisibility` — a choice
made for the last post re-fetched must not silently carry over.

**Extended to the batch picker** (2026-08-30, raised as "shouldn't Refetch-All
have one too?"): the folder/feed context menu's "Re-fetch all articles…" grew
the same three-button Land-on row, its own `refetchScopeDateChoice` variable
rather than sharing the post menu's `refetchDateChoice` — that one resets to
unset every time the *per-post* menu opens (deliberately, so a choice made for
one post can't silently carry to the next), and sharing it would let opening
either menu wipe out a choice made in the other.

`date_choice` still overrides `bump_received=False` exactly as above, and
still per-article — "original"/"pub" land each article on its own date,
`"now"` (deliberately, since it's an explicit ask, not the incidental
side-effect the `False` default exists to prevent) bumps the whole batch.
Threaded through `POST /saved/refetch-scope`'s JSON body → `_refetch_begin`
→ the job dict → `_run_refetch_batch`'s call to
`_refresh_captured_article_for_current_user`, and into the queue entry too
(`{"date_choice": ...}`) so a scope queued behind a running batch keeps its
own choice rather than inheriting whatever's running when it finally starts.

## Node bulk actions, and what a re-fetch may replace

**Node bulk actions are scoped to the drilled-into view, and Read Mode gets buttons
rather than a menu.** `_scope_starred_keys(folder_id, list_feed_url, tag)` resolves
the stars in the *current* view — feed **and** tag together, since the case is
"drilled down to a single feed with stars I don't need". Stars only: a tagged-but-
unstarred entry has no star to remove, and unstarring is not how a tag is dropped
(that is *Delete tag everywhere*, which already existed in the sidebar context menu).

`POST /saved/unstar-scope` recomputes the set server-side and goes through
`apply_star_state` **per entry** rather than issuing one bulk `DELETE`. That is not
fastidiousness: the unstar path releases the offline capture and (eventually —
see "A husk's deletion is deferred to the undo window" below) removes a
`lectio:saved` husk once no keep signal remains, and a bulk delete skips both,
leaving orphaned captures and invisible husks.

### A husk's deletion is deferred to the undo window

**Changed 2026-08-28, alongside bulk Add/Remove star in the multi-select
context menu.** `apply_star_state` used to hard-delete an untagged
`lectio:saved` husk the instant it was unstarred. That raced the undo
token the caller may have just written (the single-post toggle always does;
the new bulk star/unstar action does too): the star row could be restored by
Undo, but the entry it pointed to was already gone, so Undo silently lied for
exactly the case this matters most for — bulk-unstarring a pile of articles
in the Saved view by mistake.

The hard-delete now happens in nightly maintenance instead
(`_sweep_husked_saved_articles`), which only removes a husk once no
`entry_unstar_batch` row for it is still inside the undo window (reusing
`_undo_token_problem`, the same window check `/entries/undo-unstar` uses). A
husk with no such row at all — not every unstar path writes one — is swept
immediately, same as one whose window has simply expired. `undo_unstar`
itself was also fixed to restore *every* row sharing a token instead of
`.fetchone()`-ing just the first: `entry_unstar_batch`'s schema always
supported several entries under one shared timestamp, but nothing had
actually written more than one until the bulk action existed.

Net effect: a husk now lives for up to one undo window (currently 15
minutes) plus however long until the next nightly maintenance run, not
"until the next server restart" — it is genuinely deleted, just not
synchronously with the unstar that triggered it. Anything that assumes an
unstarred, untagged `lectio:saved` entry is *already* gone right after
`apply_star_state` returns is now wrong; check `reader.get_entry(...)`, don't
assume.

Read Mode has no right-click, and long-press there offers only text selection — so
the actions render as visible buttons in the browse header, plain forms in the same
navigation model as the Sort switcher (no JS, one e-ink repaint). **Deleting a tag
takes two taps**, the first arming a row that spells out what goes, because a
browser `confirm()` is awkward to hit on that WebView. The row never appears on the
Archive node: that is a review surface, not a place to bulk-destroy curation.

**A re-fetch snapshots the body before replacing it, and falls back to the archive
when the live page is refused.** Two entries were destroyed before either existed —
the-digital-reader served a parked page returning 200, and informit's
`/articles/article.aspx?p=…` hid its subject in the query string while its path
("articles") matched the site index title. Each needed a backup dive, and one was
unrecoverable.

The snapshot reuses `entry_content_edits.original_content`, the same row the cleanup
feature reverts from, with `INSERT OR IGNORE` so the FIRST original wins — reverting
means "as the feed served it", not "as the last re-fetch left it". Sharing the row
also lights up the existing Revert control with no further wiring.

The archive fallback is one JSON call to `archive.org/wayback/available` — no
crawling, and nothing further asked of a site that already refused. It runs only
when the guard rejected the page or the source is gone, and the refused result is
kept unless the archived copy actually succeeds. The guard still applies to the
archived fetch, comparing the ORIGINAL URL against the archived page's title, so a
snapshot of the same parked page is refused just as the live one was.

**An archive-fallback capture's own images need unwrapping, not just absolutizing.**
`_absolutize_article_urls` resolves relative image `src`s against the page it
extracted from — which, for this fallback, is the Wayback *snapshot* URL, so a
relative src absolutizes into `http://web.archive.org/web/<ts>im_/<original>` rather
than the plain original. That `im_` image-proxy hop is markedly flakier than the
site it wraps (caught live 2026-08-31: a beehiiv-hosted image 404'd through it while
the exact URL it wraps, fetched directly, returned 200). `_unwrap_wayback_image_urls`
runs in `_finalize_article_html` right after absolutizing and rewrites any such
wrapper back to the original URL it already carries — nothing is gained by routing
the image through Wayback once the HTML capture itself is done.

**og:image and the readability body can each name a different re-encoded copy of the
same photo.** Raised 2026-08-31 against a live Substack post: og:image pointed at one
CDN-proxied asset id, the post's own in-body header image at a different one — same
source photo, regenerated separately, so the exact-URL check in
`extract_readability_article`'s hero-prepend guard didn't recognize the body already
had it and stamped a visible duplicate above the title. Both filenames still carried
the original upload's pixel dimensions as a suffix (`..._2884x1622.jpeg`) even though
the asset id differed, so `_image_dimension_signature` uses that as a same-photo
fallback when the exact-URL match misses.

**A CDN that identifies images by query string, not path, breaks path-based "same
image" checks.** Also raised 2026-08-31, on premierguitar.com: its media-library CDN
serves every image at the literal path `.../image.jpg`, distinguished only by `?id=`.
Both `_dedupe_readability_images` (which used to strip the whole query string before
comparing, to catch the common case of a repeated image differing only by a resize
param) and the hero-prepend guard's filename check treated every image on the page as
"the same src" — silently dropping a second, genuinely different tab-diagram image as
a duplicate, and treating og:image as "already shown" by any unrelated image sharing
the generic filename. `_dedupe_img_src_key` is the fix both now share: normalize to
path + query, but with a small blocklist of known presentation-only keys (width,
height, quality, crop, coordinates, dpr, ...) dropped first — a pure resize-param
difference (`?w=2`) still dedupes, but an identifying `?id=` does not.

**RebelMouse CMS (premierguitar.com and siblings) needed two more fixes to actually
reach its images.** `_bs4_content_fallback` gained a `body-description` selector —
readability's own scoring was locking onto the page's `<article class="...
image-article...">` header/hero wrapper (matched first by the generic `tag: article`
fallback), losing every "Ex. N" tab-diagram image that lives in the real body
alongside it. And its lazy-loaded images ship a blank `data:image/svg+xml` `src` with
the real URL only in a nonstandard `data-runner-src` attribute — not one of the
`data-src`/`data-lazy-src`/`data-original`/`data-image` names `normalize_proxy_lazy_media`
already promoted — so `sanitize_readability_html` stripped the placeholder with nothing
to replace it. Both fallback call sites in `extract_readability_article` (the `< 300`
char branch and the low-image-count branch) also needed `normalize_proxy_lazy_media`
run on their result before sanitizing — it previously ran only on readability's own
primary summary, so a selector-fallback image's lazy attrs never got the same
promotion. See Plan.md for a remaining gap: the fallback-acceptance gate only compares
image *count*, so a text-only lesson page can lose a clean selector match to
whole-body-rescue on a 0-vs-0 tie.

**Re-fetch is gated on KEPT, not on the star.** Both re-fetch items (readability
and whole-page) appear when the post is one Lectio is keeping — a capture, starred,
**or manually tagged** — because only then is there a stored copy worth replacing.

The gate originally checked the star alone, on both sides (`postCanRefetch` in the
client, `refresh_captured_article` on the server). Tag-as-keep made a tag a keep
signal everywhere else and neither followed, so a tagged-but-unstarred post showed
in the Saved view with no way to re-fetch its content — **14,695 items**, the
majority of the library.

An *unkept* feed entry is still refused, and the reason is what makes the kept case
safe: `replace_entry_content(pin_content=not is_capture)` writes an
`entry_content_overrides` row for a feed entry so the next refresh cannot clobber
the fuller copy. Without that pin the re-fetch would be silently undone, which is
exactly the failure the original refusal existed to prevent.

## Keeping the files a post links to

Some posts are a wrapper around a download: guitar-pro's tab posts link `.gp`
files and PDF lyric sheets that disappear with the article. A per-feed extension
list (`feed_display_prefs.attachment_exts`) drives a scan of the captured HTML on
star/tag, storing matches through the existing `_archive_asset` — which already
stores non-image bytes untouched and dedupes per `(entry, source_url)`, so
attachments inherit retention and the orphan sweep for free and differ from images
only in how they are **found**. 25 MB per file (`ATTACHMENT_MAX_BYTES`).

What counts as a file is the whole design:

- **No bare wildcard.** `*` on an ordinary post also matches every link to a
  homepage, a category or a social profile. A **prefix** pattern is allowed
  (`gp*` → gp/gp3/gp4/gp5/gpx) because it still names a family of file types and
  cannot reach a page, and it must be at least two characters — `p*` (pdf, png,
  ppt, psd…) is a wildcard wearing a hat.
- **Page extensions are refused everywhere** (`html`, `php`, `aspx`, `jsp`, …),
  dropped on save *and* re-checked in the finder, so a stored value cannot smuggle
  one through. Dropped rather than rejected: typing "pdf html" means the pdf, and
  the UI says which were ignored.
- **Any host, matched on the URL path.** A same-host rule was rejected —
  guitar-pro serves tabs from `assets-wp.guitar-pro.eu` while the post is on
  `blog.guitar-pro.com`, so it would miss exactly the case this exists for.
  Path-only matching also keeps `/post.php?download=song.gp` a page.
- **Anchors are judged on the path, not the whole URL.** Requiring an href to
  *end* in an image extension let a Pinterest `/pin/create/button/?…&media=….jpg`
  share button be stored as an asset. Capture refuses HTML outright as well,
  whatever led it there.
- **The Attachments list is decided by stored content type**, not guessed from
  the URL, so a Gravatar (`/avatar/<hash>?s=48`) and an extension-less CDN path
  stop being offered as files without needing a re-capture.
- **Named data attributes are decoded, never a blind base64 sweep.** guitar-pro
  ships `<span class="obflink" data-o="<base64>">`, reachable by a browser and
  invisible to an href scan; `data-o`/`data-url`/`data-href`/`data-link`/
  `data-file` are decoded and the result still has to satisfy the feed's
  extension list. This widens where links are *found*, not what counts as a file.

**Enclosures now go through the same extension list** (fixed 2026-09-12; were
captured unconditionally before). An `<enclosure>` is the publisher *declaring*
that a file belongs to the post (Standard Ebooks attaches the epub, a
software project's release-notes feed attaches an installer) — a stronger
claim than a body link, which is why this was originally left ungated. But
"stronger claim" isn't "the user wants it kept regardless of their own
attachment policy": reported live as a feed explicitly configured to keep no
attachments (`attachment_exts` empty) still archiving ~200MB of installer
enclosures, because this path never consulted that setting at all. Gated
through the same `attachment_allowed` callable
(`StarredArchiveService.__init__`) the body scan already uses — one policy,
whichever way the file was found. A feed relying on the *previous*
unconditional behavior (no extension list ever configured) needs its
extensions added explicitly now, same as any body-linked attachment always
has. Audio is still skipped outright (podcast enclosures are large and stream
fine) and images are still captured as images, neither ever consulting this
policy.

An archived asset is addressed by content hash, so a bare `download` attribute
made the browser save `cfc24ad676…` with no extension — unopenable and
unidentifiable. The name derived from the source URL's basename is carried in
three places: the Attachments list, in-body links rewritten to the archive (unless
the publisher set their own `download` name), and the `/starred-asset/` route via
`Content-Disposition`, so "Save link as" and a pasted URL are named too. Skipped
for images/audio/video, which render inline and would only be made un-viewable by
an attachment disposition.

### Managing attachments per entry — delete one/all, save one/all beyond policy

Built 2026-09-12, after a "which saved articles are hoarding space for no
reason" pass turned up entries whose attachments were legitimate (Guitar
Pro's `.gp` tabs, a magazine's PDF/EPUB issue) with no way to individually
prune the odd unwanted one, and no way to keep a file the feed's
`attachment_exts` policy doesn't happen to cover without widening that policy
for every other post from that feed.

**Reuses the existing server-rendered footer instead of adding a second one.**
`_render_entry_attachments` already bakes an `<div id="entry-attachments">`
into `content_html` when the entry has kept enclosures/body files (see above);
`loadEntryAttachments` (app.js, runs on every pane load/swap) finds that same
element, adds a delete "×" to each existing row, and appends rows for file-like
body links found but not kept — the panel's "available to save" list — rather
than rendering a competing section. When nothing is server-rendered yet (no
enclosures, nothing captured under the feed's policy) but there's something
available to save, the same structure is built fresh in JS and appended to
`.entry-content`.

**"Available" deliberately ignores the feed's attachment-extension policy.**
`candidate_attachment_links_in_html` is `attachment_links_in_html`'s sibling
with the extension *allowlist* replaced by the same *exclusions*
`scan_feed_attachment_extensions` already uses (page types, images, bare-domain
TLD lookalikes) — everything else counts as a candidate. That's the entire
point of a per-entry override: a link outside the feed's policy is exactly
what an "available" list needs to surface, and `archive_one_attachment` (the
"Save" action) doesn't consult the policy either, only the size cap
(`ATTACHMENT_MAX_BYTES`) every attachment already respects.

**Candidates are scanned from what the article pane actually renders**
(`_resolve_entry_content_html`, or the archived readability capture for an
orphan whose feed is gone) — **never `source_html`**, the raw fetched page.
That's the exact mistake the same-day image-scope fix undid for the automatic
image scan (see "Image harvesting scanned the whole fetched page, not the
article" above): scanning page chrome for file-like links would offer the
user "save" buttons for a site's nav/footer/related-posts links that were
never part of the article.

**Enclosure-only files need their own candidate source — the body scan alone
was a real gap.** A magazine's issue PDF/EPUB (Full Circle) or a devblog's
demo video is routinely declared *only* as an `<enclosure>`, never linked
anywhere in the article body — `_render_entry_attachments`'s own docstring
says as much. Reported live 2026-09-13, twice within minutes of each other:
untagging+unstarring one of these (which deletes the whole archive once
nothing keeps it) left the file with **no way back into the panel at all** —
kept correctly emptied, but "available" stayed empty too, since the body
scan had nothing to find. `_filtered_file_enclosures` (the same
audio/image/page-type exclusions `_render_entry_attachments` already applied,
now shared rather than duplicated) is added as a second candidate source
alongside the body scan in `_entry_content_html_and_base`; an orphan has no
enclosure data preserved in the archive, so this only ever adds candidates
for a live entry.

**That server-side fix alone still didn't put a Save button on either
report.** `_render_entry_attachments` lists *every* enclosure regardless of
kept status — it's the whole reason enclosures needed their own candidate
source in the first place — so a not-yet-kept enclosure was already a
server-rendered `<li data-source-url>` before this fix, just with neither
button. `loadEntryAttachments`'s reconciliation loop only ever *added* a row
whose URL wasn't already present (`existingUrls.has(url) → skip`), which is
right for a body-linked candidate (never server-rendered) but wrong here: the
row already existing was mistaken for the row already being handled. Fixed by
splitting the reconciliation into "does a row exist" and "does it have the
control it needs" — an existing non-kept row whose URL is in `available` now
gets `addSaveButton` (mirroring `addRemoveButton` for kept rows) instead of
being passed over. Confirmed against production data first — calling
`entry_attachments_route` directly showed the server had been returning the
right `available` list all along, ruling out a stale-cache explanation
(hard refreshing was already confirmed happening before each report) and
pointing back at this reconciliation bug instead — then reproduced and fixed
against a seeded entry matching Full Circle's exact three-enclosure shape.

**A bare social-handle link is a bare-domain problem, not a new one.**
`scan_feed_attachment_extensions` already excludes `_TLD_LOOKALIKES` (a link
to a bare domain leaves its TLD looking like a file extension — the reason
`.il`/`.com`/etc. exist in that set at all), and `candidate_attachment_links_in_html`
reuses the exact same set. Reported live 2026-09-13: a Bluesky profile link
(`bsky.app/profile/<handle>.bsky.social`) showed up as an "available"
attachment because its path ends in `.social`, which wasn't in the list.
Added `"social"` to `_TLD_LOOKALIKES` — the list was already the right
mechanism, just missing an entry a Bluesky-embedding feed made newly common.

**A server-rendered row's `href` isn't reliable as a row identity.** It's the
local `/starred-asset/<hash>` copy when one exists (`_attachment_list_item`'s
"local copy wins" rule) — so `_attachment_list_item` also stamps
`data-source-url` (the original URL) and `data-kept="1"` on each `<li>`,
letting the JS panel identify a row and add its delete control without
re-deriving anything. `list_non_image_assets` (the "kept" half of `GET
/entries/attachments`) returns each row's `asset_hash` for the same reason —
`entry_attachments_route` turns it into a `local_url`, and any row this panel
*rebuilds* (which happens after any mutation — see below) links to that,
not the source, so re-fetching after a delete/save never regresses a row
back to linking the publisher's copy.

**A refresh clears and rebuilds the list; the initial render only augments
it.** The reconciliation that adds missing rows is add-only — it has no way
to know a row present at initial render is now stale. `loadEntryAttachments`
tracks this with the same flag it uses to guard against double-binding
(`container.dataset.boundClick`): unset means this is the first render
(existing server-rendered rows are kept, just augmented with delete
controls), set means a prior mutation already bound the click handlers, so
the list is cleared and rebuilt purely from the fresh API response. The only
visible cost is a server-rendered row's nicer enclosure label (from
`_enclosure_label`) becoming a plain filename once it's rebuilt this way — a
fair trade against a stale or duplicated row.

**Bulk actions gate on there being more than one item**, not merely one-plus
— removing/saving a lone item is what its own row's button is for, and a
delete-all/save-all button doing exactly the same thing as the row it sits
next to is just noise. `delete_all_attachments` and the client-supplied
`urls` list `save-all` posts are otherwise no different from repeating the
single-item action.

**Go-forward for delete, not for save.** Deleting an attachment is immediate
and synchronous (`delete_one_attachment`/`delete_all_attachments` — direct
SQL, no network). Saving one re-fetches over the network through the same
`_archive_asset` the automatic capture path uses, so a dead link, a page
returned instead of a file, or a file over the 25MB cap fails exactly the way
an automatic capture would — `archive_one_attachment` checks the link table
afterward rather than trusting `_archive_asset`'s silent-skip return to know
whether it actually landed.

## Source-fetch status on captured archives

A failed source-page fetch still completes the archive (the feed's own content may be all there is), so `status='complete'` alone
can't tell a dead link from a real empty post. `_archive_entry` records the fetch outcome in `archived_entry.source_fetch_status`
(`ok`, `no_link`, `http_<code>`, `timeout`, `tls`, `connect`, `blocked`, `error`; see `_classify_fetch_error`). Rows captured before
2026-09-23 are NULL. It's a column, not just a log line, so it can be queried.

The Saved filter menu's **Capture failed** item (`read_filter=capture_failed`, Saved scope only) is that query: failed statuses plus
complete archives with `content_size_bytes = 0` and no status (`StarredArchiveService.get_capture_failed_keys`, covered by
`idx_archived_entry_capture`). It covers unsubscribed feeds too (`merge_orphan_saved_entries(capture_failed=True)`). The item shows only
while something has failed. No per-row badge.

Nightly maintenance retries transient failures (`timeout`, `connect`, `http_5xx`) through `requeue_transient_failures`: at most 20 rows a
night and 3 per source host, 3 tries per row (`capture_retries`), 7+ days since the capture or last try (`capture_retried_at`). Blocks, TLS,
4xx, bad links, other errors, and saves whose entry has left the reader (nothing to re-capture) are never retried. The row stays `complete`
the whole time, so its current capture keeps serving and a failed retry loses nothing; the worker picks it up via `capture_retry_pending`,
after any normal pending captures. After 3 tries the row stays on the filter.

## Saved/Kept item size: maintained, not computed live

`archived_entry.content_size_bytes` is written once, at archive-completion
time, rather than derived with `LENGTH()`/`SUM()` on every render — decided
2026-08-24, so pruning the biggest captures doesn't cost a live join over
however many thousand kept items exist by then. It is the stored body
(`source_html_zlib` + `readability_html_zlib` + `content_html_zlib`, the
compressed capture blobs) plus every linked `archived_asset`'s `byte_size`,
computed at the very end of `StarredArchiveService._archive_entry` — after
every `_archive_asset` call for that entry has landed, so the asset-link join
sees the complete set. `enqueue_archive` (the only path into that worker)
fires from both a genuine star/tag **and** a re-fetch
(`refresh_captured_article`), so both halves of "written at capture/re-fetch
time" fall out of hooking this one place rather than needing two.

An asset is content-addressed (`archived_asset.asset_hash`) and can be shared
across entries — a site's repeated logo, say. Its full `byte_size` is still
attributed to every entry that links it: the question this size answers is
"what does keeping *this* item cost," not "what would deleting only this item
free," and for that the shared bytes really are part of each entry's weight.

**But only once per entry, not once per link.** `archived_asset_link`'s key is
`(feed_url, entry_id, source_url)`, and the *same* asset routinely gets found
at more than one URL for one entry — a raw CDN download link and a
display-CDN mirror of the identical file, say — so a raw `SUM(byte_size)`
over the join counted that asset once per link row instead of once per
distinct asset, double-counting (or worse) it within a single entry. Reported
live 2026-09-12 as "some Saved articles are basically empty yet a couple
hundred MB": a GitLab post whose real content was ~3KB of text (a handful of
large tutorial GIFs did the actual work) reported 498.5MB where `SUM` over
`DISTINCT (asset_hash, byte_size)` gives the correct 249.4MB — 10 of its 17
distinct assets were each linked twice. Fixed in both
`StarredArchiveService._archive_entry` (the live capture path) and
`scripts/backfill_archived_entry_sizes.py` (which had copied the same
formula); the live library's already-computed sizes needed a second backfill
run with the corrected query to fix entries affected by this specifically.

**Image harvesting scanned the whole fetched page, not the article.**
`_archive_entry` collects every `<img>` URL it can find and archives each one
as an asset. Until 2026-09-12 that scan included `source_html` — the raw
fetched page, not the article — alongside `content_html`/`summary_html`/
`readability_html` (what actually gets rendered). A page's chrome (nav,
sidebar, related-posts rails, footer, author headshots) routinely has far
more images than the article itself, so this archived a pile of images no
saved-article view ever shows. Reported live 2026-09-12 on two unrelated
entries: a Dropbox blog post whose `readability_html` has zero `<img>` tags
(genuinely a text-only piece) had 1053 assets archived at 145MB, because the
raw page has 1620 `<img>` tags in its template; an AdGuard blog post with an
empty extracted body had 65 assets at 29MB, all site-mascot/product-icon
artwork from the same page chrome, not the post. Fixed by dropping
`source_html` from the image scan — it stays in play for the readability
extraction above it and for the separate linked-FILE attachment scan (4b),
which is opt-in per feed via the attachment-extension policy and doesn't
share this cost. Like the enclosure and double-counting fixes above, this is
go-forward only: it stops new captures and re-fetches from repeating the
problem, but doesn't shrink an entry already archived under the old scan —
that needs the entry re-captured (delete the archive row and its now-orphaned
assets, then re-enqueue), which nothing currently automates; doing it by hand
against the live archive DB was refused by the sandbox's write classifier as
too risky for an ad-hoc script, so it's Plan.md follow-up work, not something
done in the moment for the three entries reported live.

**Go-forward only, same as the DeviantArt pinning fix the same night** — until
`scripts/backfill_archived_entry_sizes.py` (2026-09-11). Reported live as
"sorting Inbox by Biggest First doesn't seem to work": on the real library
only 373 of 18,664 archived entries had a size at all (2%), so the sort
mostly ordered ties. The script does the exact computation
`StarredArchiveService._archive_entry` does at capture time — blob lengths
plus linked-asset bytes — against content that's already fully captured
(`status='complete'`), so it needs no re-fetch or network call, just reading
stored lengths and writing one column; run once against the live library
(17,056 rows, ~44s). New captures/re-fetches keep writing it going forward as
before — this was a one-time catch-up, not a standing behavior change.
Nothing backfills existing archives *automatically*; the column was `NULL`
(not `0`) until an entry's next capture, re-fetch, or this backfill.
`list_entries_for_feeds` reads it into
`size_bytes`/`size_display` only when `star_only` is set (Saved and Kept
views; an ordinary feed list has no use for a third database's worth of
query on every render) and treats a missing row as "not yet measured," never
as "measured at zero" — `NULL` sorts as if it were 0, at the small end,
which is correct either way (nothing is captured for it to weigh).

Two sort-path consequences worth knowing before touching either:

- **The windowed fast path merges from a third database.** A large kept
  backlog already merges `saved_entries.saved_at` (meta DB) into a
  reader-DB-only windowing query (`_sorted_star_key_window`) rather than
  hydrating every key to sort a few thousand entries — `sort_by="size"`
  follows the exact same shape, merging from the starred-archive DB instead.
  Extending that function for a third value source is the whole reason it
  takes a `sort_by` string rather than a bool.
- **The merged sort value has to sort as a string.** Both the windowed path
  and the general in-Python sort compare a single shared value column; date
  strings (ISO-ish) already sort correctly lexically, but a raw byte count
  does not (`"9000" > "10000"` as strings). Zero-padded to a fixed width
  (`f"{n:020d}"`) before merging is what keeps it numeric.
- **A third merge step has its own, separate sort-key map.** `merge_orphan_saved_entries`
  (root Inbox/Kept views merge in archive-only orphans whose feed is gone —
  it runs on every plain root-folder request, not just when orphans exist)
  re-sorts `posts + additions` itself, with its own `{"post": ..., "starred":
  ...}` lookup that had no `"size"` entry — so a `sort_by=size` request
  silently fell through to the default (`received_sort_value`), undoing the
  size order `list_entries_for_feeds` had just computed and re-clipping to
  `limit` in received-date order instead. Reported live 2026-09-12 as "sort by
  Size Big still not quite right — maybe only sorting each chunk": each
  chunk's own fetch really was sorted by size going in, but this merge step
  ran on every one of them and re-sorted the result by received date before
  handing it back. Fixed by adding `"size": "size_sort_value"` to that map,
  giving orphans a `size_sort_value` from `archived_entry.content_size_bytes`
  (added to `get_orphan_saved_entries`'s query — it only selected the date
  columns before) and re-deriving it for existing posts from the surviving
  `size_bytes` field the same way the date sort keys are re-derived from their
  `_timestamp` twins, since `list_entries_for_feeds` pops whichever
  `*_sort_value` it used before returning.

## Editing a post's published date (overrides)

**Edit date…** (`POST /entries/set-date`) fixes garbage publish dates (epoch-0 entries sink to the bottom of every date sort). reader's `EntryData` is ingest-owned with no public setter, and the entry list sorts in SQL on reader's `entries.published` column — so the corrected date is written directly into that column (via `reader._storage.get_db()`), in reader's naive-UTC `YYYY-MM-DD HH:MM:SS` format. A meta-DB override row (`entry_date_overrides`) records the correction, and the refresh service re-pins it after every update batch (`reapply_entry_date_overrides`) in case a refresh re-ingested the feed's original value. Clearing the date deletes the override row only — the stored value stays until the feed next updates the entry.

**Edit title…** (`POST /entries/set-title`) is the same mechanism aimed at `entries.title` (`entry_title_overrides`, re-pinned by `reapply_entry_title_overrides`): it fixes "(untitled)" posts and garbage feed titles, and renames saved articles whose readability-extracted title is off (for `lectio:saved` entries the feed never refreshes, so the direct column write alone would already stick; the override row is kept anyway for uniformity).

**Canonical entry links** (`entry_link_overrides`, re-pinned by `reapply_entry_link_overrides`) rewrite feed-redirector links — FeedBurner's feedproxy.google.com / feeds.feedburner.com and CNAMEd burner domains (the `/~r/` path signature), FeedsPortal — to the URL the redirect resolves to, so the title's href outlives the redirector service (feedproxy is already dead). Detection lives in `services/link_canonical.py`. Three write paths: (1) the **starred-archive capture** already fetches the source page on every star, so its `on_canonical_link` hook canonicalizes at zero extra requests (and the archive row + relative-URL resolution follow the final URL); (2) **Save Article** pre-resolves redirector URLs before storing; (3) the **Inoreader importer** picks whichever of an item's `canonical`/`alternate` hrefs isn't a redirector. For stars whose redirector died before any of this existed, `scripts/backfill_canonical_links.py` recovers the real URL from the starred archive's captured page HTML (`rel=canonical` / `og:url`) — dry-run by default, `--live-resolve` for still-alive redirectors. Ordinary redirects (http→https, trailing slash) are never rewritten: only known-redirector sources qualify.

**Edit URL…** (`POST /entries/set-link`) is the manual write path into that same `entry_link_overrides` table, and exists because every automatic path can fail at once. Measured on the live library (2026-07-22): of 37 starred redirector links, **zero** were recoverable — no captured archive HTML to mine, feedproxy.google.com answers 404 with no redirect chain, and Archive.org holds no snapshot of the redirector URLs. 22 of the 37 are opaque ids (`~3/vGL5XCHkyww/`) with not even a slug to reconstruct from. When the machine can't resolve it, the user can: find the article's new home by hand, pin it here, then **Re-fetch content** to pull the body from that address.

**Only `link` changes — never the entry id.** For a Lectio capture the id *is* the original URL, and it keys the `saved_entries` star row, manual tags, and archive rows; re-keying would scatter all three. Changing the link alone suffices because both the "open original" href and `refresh_filed_article` read `link` first, falling back to the id. The route accepts http(s) only — `safe_link_url` also passes `mailto:`/`tel:`, which are legitimate hrefs but not source URLs a re-fetch could follow.

**Other domains** (`POST /feeds/url-rewrites`, `…/delete`; listed in the `/feeds/properties` payload) is the direct way to manage `feed_url_rewrites`, added 2026-07-25. Edit Website below can only seed a rule for a host it can *infer* — the channel `<link>`, or the host most posts link to — so an author's *older* dead domain, one with no surviving entries to infer from, had no way in at all. It also had no way out: nothing rendered the rules, and no route deleted one, so a wrong alias could only be undone in SQL. Adding one migrates matching entries inline through the same `migrate_feed_host_rewrite` Edit Website calls; a domain with nothing left on it reports 0 migrated and the rule still stands, because it governs ingest and the global dedupe alias map from then on. Removing one stops future rewrites only — entries already migrated keep their new ids, since the old id is gone and re-deriving it would scatter the star, tags and archive rows that followed it. Hosts are accepted as bare domains or pasted URLs, with `www.` dropped to match how `get_dedupe_host_aliases` stores its keys.

**Edit Website…** (`POST /feeds/set-website`) is the *feed*-level counterpart, for an author who moved domains without updating their feed's `<guid>`/`<link>`. Unlike Edit URL, the id here *must* change: the feed keeps re-serving the old-domain guid, so a link-only override is undone every refresh. Editing the Website seeds a `feed_url_rewrites` rule (old channel-link host → new Website host) — which rewrites the host at *ingest*, before reader derives ids — and migrates the existing posts inline via `migrate_feed_host_rewrite`/`migrate_entry_to_new_host` (recreate under the rewritten id, carry star+archived_at, manual tags, read state and the offline archive, delete the old). The batch `scripts/apply_feed_url_rewrites.py` now imports that same per-entry logic from `main`, so the one-off and the UI share one implementation. A subtlety this surfaced: the list/pane link **rebase** (`_rebase_proxy_entry_link`, built to move feedburner-proxied entry links onto the publisher host named in the feed's channel `<link>`) would take a feed whose channel link still names the *dead* host and rewrite already-correct entry links back onto it. The caller now folds the channel link through the declared migrations (`get_dedupe_host_aliases` → `_rewrite_url_host`) before rebasing, so a declared migration wins; the same fold corrects the Feed Properties Website field and the favicon lookup.

## Editing a post's body — Aardvark-style cleanup

**Clean up article** (🧹 in the pane; `POST /entries/content/clean`) arms `.entry-content` into an element-picker: hover outlines the node under the cursor, click or `R` removes it, `I` isolates it, `W`/`N` widen and narrow the selection, `Ctrl+Z` undoes. It is the manual counterpart to `_apply_feed_content_cleanups` — the hand-coded per-site strips (NASA nav, mynorthwest's related block, JWPlayer control DOM) exist because there was no way for the user to do it themselves; this is that way.

**The browser sends what it removed, not the edited HTML.** Each op is a structural path (element-child indexes from the content root) plus a fingerprint of the node — tag, id, classes, normalized text prefix, element-child count, and the last path segment of `src` with any `/api/img?u=` wrapper unwrapped. `services/content_edits.py` replays that list server-side. Posting the DOM back would be simpler and wrong: the rendered body is not the stored body (hotlink images are routed through `/api/img`, `referrerpolicy` is injected, starred assets are rewritten to local copies, and app.js rewrites more `src`s on error), so the edited DOM would bake render-time artifacts into stored content. The op list is also the durable record of *what* was removed, which is what a per-feed rule would be promoted from.

Matching is two-tier because the rendered tree and the stored tree are not guaranteed identical: walk the path and accept where it lands only if the fingerprint agrees; otherwise search the whole tree for the best fingerprint match and accept it only if it is unambiguous. An op matching neither is returned as `unmatched` rather than guessed at — a rendered-only node (an injected embed, something a render-time cleanup already removed) genuinely has nothing to delete, and silently deleting the wrong node is the one outcome worth failing over. Ops apply in order against a tree that mutates as it goes, mirroring the client, whose paths are derived from the DOM as it stands at each click.

**Persistence reuses the re-fetch path.** The result is sanitized through the normal allowlist (a cleanup must not be a way to widen what a body may contain) and written into reader's `entries.content` via `saved_articles.replace_entry_content` with `pin_content=True`, so `reapply_entry_content_overrides` re-pins it after every refresh and the feed can't re-serve the junk. `entry_content_edits` snapshots the pristine body **on the first edit only** (repeated cleanups must still revert to the feed's version, not to the previous cleanup) alongside the accumulated ops; `POST /entries/content/revert` restores it and drops both the pin and the edit row. While an edit exists, `_inject_recovered_source_embeds` is skipped for that entry — re-adding an embed the user just deleted is the one way a cleanup could look undone.

Saving or reverting re-renders **only the article pane**, via `window.lectioReloadEntryPane` (app.js's `loadEntryPaneWithoutFullRefresh`, exposed for this). The sibling edit routes (title/date/URL) full-reload because what they change is *in the list*; a body edit is not, so a reload would rebuild the list and move the reader's place in it for no reason. The loader's post-swap `centerActivePostInView` keeps the open post where it was; measured on a 30-post list, the list's scroll position is unchanged across a cleanup save. A pane fetch that fails still falls back to a full reload — `/entries/pane` requires `folder_id`, so a URL lacking it (a hand-typed link) degrades rather than breaking.

Deferred: promoting a recorded removal into a per-feed rule. That rule belongs at render time inside `_apply_feed_content_cleanups`, *not* as a bulk rewrite of stored bodies — feed-wide it would touch hundreds of entries irreversibly, and the render-time form covers old and new posts alike and can be switched off.

**The snapshot must fall back to `summary`, not just read `content`.** `read_entry_content_json` (shared by this route and re-fetch) used to read only reader's `entries.content` column. A feed with no `<content:encoded>` — the normal shape, not a broken one — stores its body in `summary` instead, leaving `content` empty. The first edit or re-fetch on such an entry found nothing to snapshot, silently skipped the `entry_content_edits` insert, and the bad result then became the only copy with no Undo ever having appeared — root-caused 2026-08-30 on a premierguitar.com lesson whose re-fetch grabbed only the author bio. Fixed by falling back to `summary`, wrapped into the same JSON content shape, mirroring the fallback the display path (`_resolve_entry_content_html`) already had.

## Archive old stars ("Inbox bankruptcy") — the saved_at trap

Settings → Feeds → Utilities → **Archive old stars** clears the Inbox of stars from long enough ago that they are, by any honest reading, not something still being gotten to. `services/archive_old_stars.py` is a pure decision function; `main.py`'s `_current_archive_old_stars_plan` supplies the dates and does every write.

**Why it shipped with a "DO NOT RUN YET" in Plan.md, and what fixed it.** The cutoff originally sorted only on `saved_entries.saved_at`, which is not a real star date for most rows: the 2026-06 multi-user migration stamped its own run date over years-old Inoreader stars. Measured on the live library, 6,091 of 10,002 stars carry a `saved_at` in that one week; only 419 are a genuine Lectio-made star, the rest (3,492) predate it honestly. A 30-day cutoff would have swept the 6,091 migration-stamped rows in and a 90-day cutoff would have protected them — neither for any date-related reason.

The fix (2026-08-25) is a **date basis**, not a smarter cutoff: `basis="published"` (the default, in both `GET /saved/archive-old/preview` and `POST /saved/archive-old`) measures age off the article's own `entries.published`, read directly from reader's DB (`_bulk_reader_published_dates`, same raw-connection-read pattern as `get_tagged_entry_keys`/`_sorted_star_key_window` — reader's high-level API has no bulk-by-key lookup). `basis="saved"` is kept as an explicit option for anyone who genuinely wants star-date bankruptcy, with its unreliability caveat shown in the UI only when picked. An entry with no date under the chosen basis is left alone rather than guessed at — the same policy `build_archive_plan` already applied to a missing `saved_at`.

## `backfill_saved_entries_from_archive` didn't know about the Archive (done) axis

`backfill_saved_entries_from_archive` (`services/starred_archive.py`, run at
every startup) exists to recover from a wiped meta DB: if `archived_entry`
still has a `status='complete'` row for an entry reader still holds, and
nothing else explains it, it re-inserts the `saved_entries` row. It already
knew to skip a **manually tagged** entry — tag-as-keep means a tag archives
too, so "has a complete archive" stopped implying "was starred" the day that
shipped.

It didn't know about the **Archive (done)** axis, which broke the exact same
assumption a second way: `entry_has_keep_signal` (main.py) treats Archived as
a third independent reason to keep an entry's capture, and `apply_star_state`
correctly never enqueues removal for an Archived-and-unstarred entry — the
capture is *supposed* to survive. But `backfill_saved_entries_from_archive`
had no way to tell "Archived, deliberately left unstarred" apart from
"genuinely lost the star row," so every restart silently put the star back.
Reported live 2026-09-12 as "it keeps coming back after I unstarred it
multiple times" — several `make rebuild`s in one working session raced ahead
of what would otherwise be a rare, invisible bug in a longer-lived deployment.

Fixed the same way the tag case was: a new `archived_keys` callable (bulk
`get_archived_saved_keys()`, mirroring `manually_tagged_keys`) is checked
alongside `tagged`, and either explains away a complete archive without
restoring its star. A failing lookup bails the whole function rather than
guessing, same as the existing tag-lookup-failure rule — inventing thousands
of stars is worse than skipping one restart's worth of disaster recovery.
