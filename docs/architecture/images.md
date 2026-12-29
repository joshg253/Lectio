# Images

Choosing, rejecting, sizing and serving the image for a post.

> Split out of `ARCHITECTURE.md` on 2026-08-13. See
> [ARCHITECTURE.md](../../ARCHITECTURE.md) for the index.

## Floated images, and why margins are not kept

`_ALLOWED_STYLE_VALUES` keeps `float`/`clear`. Blogger emits
`clear: right; float: right` on every side-set image, and dropping it turned a
post written *around* a right-set cover into a centred block with the text pushed
below. Floats are admitted where `position`/`z-index`/`width` are not, and the
distinction is not arbitrary: a float stays inside its container, so it cannot
overlay the app's UI or escape the pane. It is prose layout.

The author's `margin-*` is **deliberately dropped** — margins are free-form
lengths, so keeping them means matching a value *pattern* rather than a literal,
the one thing this table promises never to do. The gutter comes from the
stylesheets instead, keyed off the sanitizer's **normalized** output. That is why
the space in `"float: right"` is load-bearing: the rules select on
`[style*="float: right"]`, and an emitter writing `float:right` would silently
stop matching with nothing failing.

**The narrow-screen override needs `!important`.** The float survives as an
*inline* style, which outranks any stylesheet rule, so without it the
`max-width: 620px` block is inert and a 45%-wide image stays floated on a phone.
Caught in a browser at 390px, not by a test; the test now asserts the
`!important` specifically, because a plain `float: none` passes a naive check
while doing nothing.

**Preserving the float was only half of it.** The first body image is what
`_strip_lead_image_opener` hoists into a hero, removing it from the flow — so the
image most likely to be wrapped was the one still losing its wrap. That function
already had the right rule for images further down (*an occurrence further down is
the author placing it in the flow*); a float is that placement stated explicitly,
and it happens to be at the top. A floated opener stays put and the separate lead
is dropped, or the picture appears twice. Only the *article* lead — the list
thumbnail resolves on its own path. "Don't show the lead image in the article"
still outranks the author's layout.

**⚠ `lead_image_url` after the dedup is a RENDERING decision, not a fact.** Every
branch setting it to `None` means "don't draw this twice". `get_entry_detail`
used to persist that `None` into `entry_lead_images`, which is where the **list
thumbnail** reads from — so an article opened after the floated-opener change
recorded itself as imageless and lost its thumb (130 live entries). The resolved
value is now captured *before* the dedup (`_resolved_lead_for_cache`). Anything
added to that function has the same trap.

## Lead image pipeline

`LeadImageService` resolves a hero per entry through four layers.

**1. Feed-level strategy** (`feed_lead_image_strategy`, cached weekly):
`og_scrape`, `inline`, `media_rss`, `youtube`, `artwork`, `webcomic`, `none`,
`unknown`. Two startup auto-taggers: artstation URLs → `artwork`, folder name
containing "comic" → `webcomic`; artwork wins when both apply. Manual overrides
(`manual=1`) are never overwritten.

**2. Plugin fallbacks** — site-specific handlers (e.g. a YouTube thumbnail from
the video id).

**3. Source-page scraping** — `og:image` / `twitter:image` (both attribute
orders), then preload hints, then CSS background, then scored `<img>` tags. A
`<link rel="preload" as="image">` is used **only when there is no acceptable
og:image**: it is a perf hint, and sites preload above-the-fold widgets
(usafacts preloads a stats chart that must not beat the curated hero).

Body scan: the first valid image gets a +10 position bonus, and an `<img>` inside
a `<picture>` with a WebP `<source>` is substituted for the WebP URL.

Rejections, roughly in order of how often they matter:

| rule | what it drops |
|---|---|
| `_LOGO_URL_PATTERNS` | logos, word-boundary aware so "imdblogo" survives |
| `_SITE_CHROME_PATH/DOMAIN_PATTERNS` | `/navigation/` icons, `www.blogger.com` (chrome-only host), `podcast-title*` branding |
| `_SITE_CHROME_CONTEXT_RE` | images whose preceding markup carries nav/dropdown/widget classes |
| `_strip_related_post_blocks` | whole related/recent/Query-Loop containers |
| `_AD_URL/ALT_PATTERNS` | `-ad1`, `/ads/`, alt "advertisement" |
| placeholder list | WordPress.com's 200x200 `blank.jpg` shipped as og:image |
| `_TRACKER_URL_PATTERNS` | statcounter 1x1 pixels, addtoany/addthis share sprites |
| `_EMOJI_URL_PATTERNS` | emoji sprites (kept inline, see below) |
| code-forge avatars | `github.com/<user>.png` — one segment + `.png` on a forge host |

Four refinements worth knowing:

- **Related-block stripping is what makes the context check sufficient.** That
  check only looks ~500 chars back, so a sibling post's thumbnail deep in a list
  would win on pages with no hero of their own. Stripping `wp-block-query` is
  safe because a block theme renders the post's *own* featured image directly
  under `<article>`, never inside a Query Loop.
- **The alt-text logo check is suppressed on explicit large dimensions** —
  a publisher who sizes an image is signalling intentional placement. The logo
  safety valve additionally requires a content-like aspect ratio (0.25–4.0), so
  banner wordmarks like `logo-color-600x100` are still rejected.
- **A `logo`-named image under the post's own URL directory is the post's
  asset.** Site logos live at the root or a CDN, not under a post path.
- **Trackers are rejected even under `skip_logo_patterns=True`**, so the render
  cache-gate drops a *stale cached* statcounter URL without a DB rewrite. When a
  lead is rejected, its alt is suppressed too (`_TRIVIAL_ALT_TEXTS`), so an entry
  whose only image was a share button shows neither thumbnail nor junk caption.
- **A related-block wrapper needs BOTH a matchable tag and a matchable
  attribute.** `_RELATED_BLOCK_OPEN_RE` only strips `<div|section|aside|nav|ul>`
  by class name — gamersguildusa.com's Shopify theme renders its "Blog posts"
  row as `<article id="shopify-section-...__blogs_row" class="shopify-section">`,
  neither a tag the regex looked at nor a class it recognized, so the widget
  survived and several unrelated entries all resolved to whichever post it
  happened to feature at scrape time. `article` is now in the tag set, and an
  `id` containing `shopify-section` plus a blog-listing token is now a second,
  independent way in — reported live 2026-09-06.
- **A widget doesn't have to recommend OTHER *posts* to need the same
  treatment as one that does.** penny-arcade.com's "Feeling Nostalgic?" box
  (`class="nostalgia"`) recommends a random OLD *comic strip*, not a post, on
  every page — comic and text-only news post alike. It isn't a related-posts
  widget by any of the existing token names, so on a news post with no
  image of its own it survived the strip and won the body scan every time —
  a different random strip on every fetch, since the widget itself picks one
  at random. Reported live 2026-09-18 as "thumb/img/post: none match": the
  image was real, just never this article's. `nostalgia` added as its own
  class token in `_RELATED_BLOCK_OPEN_RE`.
- **A filename dimension marker is only trustworthy paired with a check for a
  LARGER one nearby.** `_URL_DIMENSION_RE`/`_TINY_DIM_RE` read any `WxH` token
  in a path as pixels, but Shopify names crop *presets* the same way — `_4x3_`,
  `_4x5_` — genuinely tiny by that reading, and `_TINY_DIM_RE`'s check ran
  unconditionally with no such counterweight. Query-string dimensions
  (`?width=&height=`) are now resolved before any filename scan runs at all —
  skipping it outright when they're already known — and the remaining tiny-dim
  path scan now also stands down when a large dimension appears elsewhere in
  the same path, mirroring the reasoning the later small-vs-large path scan
  already used. Same live report: the correct og:image and the article's own
  body image were both getting rejected this way.

**4. Inline feed content.** The render-triggered chunk backfill does source
fetches for `og_scrape`/`webcomic`/`unknown`; when that yields nothing it falls
back via `_inline_from_reader` rather than caching a blank — which rescues feeds
whose pages are JS-only SPAs with no og:image but which embed the artwork in the
feed (ArtStation). At render time a feed pinned to `inline`/`media_rss` that
extracts nothing also falls back to the cached lead.

### Storage and retry

`entry_lead_images (feed_url, entry_id, image_url, image_alt, image_title,
fetched_at)`. `image_alt`/`image_title` are the raw attributes, stored separately
so `feed_display_prefs.caption_source` (`auto`/`alt`/`title`/`both`/`none`) can
choose. NULL means "no image found": negatives retry after 4h, positives
revalidate after 12h. Both intervals stretch with the post's age (x2 past a week, x6 past 60 days) so old
unread/tagged posts aren't re-scraped all day.

**A non-NULL URL is never overwritten with NULL.** On first resolution an
`og_scrape`-manual feed stores the inline image then falls through to the
authoritative source fetch, and a transient miss must not clobber it — a
brand-new post whose og:image is not generated yet would otherwise lose its
thumbnail for four hours.

**First-open availability is asymmetric on purpose.** The lead image gets a brief
`wait_for_source_fetch(timeout=0.8)` — it is the user-visible payload — capped low
enough that slow hosts fall through and fill on the next open. The **caption**
fetch is fully async: it used to block up to 3s purely to maybe show a caption
that gets persisted for next time anyway.

The in-memory cache is warmed at startup **per enabled user**: lead images live in
each tenant's own table while the render path consults only the shared cache, so
warming only one user's leaves every other user blank until
backfill catches up.

### Caption auto-suppress vs. hover-text-as-attribute

`should_show_caption`'s "auto" heuristic (`main.py`) suppresses a caption already
visible in the body — a `<figcaption>` restating it, say — via a plain substring
check against `content_html`. For a webcomic whose entire body is one
`<img alt="hovertext" title="hovertext">` (xkcd and similar), that same hovertext
is a raw substring of `content_html` purely because it lives in the tag's own
attributes, even though nothing renders it without a hover — the opposite of
"already visible," and the exact case the caption-injection feature exists to
surface for touch readers with no hover at all. The substring check can't tell
attribute text from a real text node, so it suppressed the caption outright;
reported live 2026-09-08 across both a fresh and older xkcd entries, meaning this
was a render-time bug, not a bad cache — `entry_lead_images.image_alt`/`image_title`
were correct the whole time, `_apply_caption_source_pref` just threw the caption
away every time it ran. Fixed by only trusting the substring hit once confirmed
against `BeautifulSoup(content_html, "html.parser").get_text()` — real visible
text, not the raw markup — kept behind the existing substring check so the common
case (no match at all) never pays for a parse.

### Webcomics: the panel beats the publisher's own og:image

Many webcomic CMSes set one generic site banner as `og:image` on every page, so
`_fetch_source_lead_image` calls `_extract_webcomic_panel_image` *before* the
og:image early-return. Backfill treats `webcomic` like `og_scrape`-manual — it
falls through the inline enclosure (a small `/comicsthumbs/` variant with no hover
text) to the source fetch, and skips the feed-XML media lookup entirely.

**The panel is usually marked on its CONTAINER, not on the `<img>`** — a lesson
that cost three feeds. Matching only the img's id/class made `<div id="comic">`
invisible, so pbfcomics resolved to a 79x30 "Home" nav button and mahonoir to a
1200x630 social card. `_WEBCOMIC_CONTAINER_OPEN_RE` selects a wrapper first, and
**inside one the first acceptable image wins with no test on the img at all** —
the container is the evidence. Its tokens are an explicit list, not a fuzzy
`comic` substring, so `comic-nav` and PBF's `comic_categories-comic` post class do
not match.

Its counterpart `_WEBCOMIC_CHROME_OPEN_RE` drops nav/menu/widget/sidebar
containers before either scan, because **`wp-post-image` is a weak signal**: it is
WordPress's featured-image class, added for claycomix, and it also marks PBF's nav
items and claycomix's own sidebar widget — which was serving *another post's*
comic. The class is not evidence; where it sits is. The same strip runs in
`_extract_webcomic_alt_text`, or every PBF strip is captioned "Home". Both share
the balanced-element walker, which takes its tag name from the matched text rather
than a capture group — these patterns are alternations, and a wrong group index
fails silently by stripping nothing.

mahonoir needed more: it publishes each page **twice inside one outer
`<div id="comic">`** — `#spliced-comic` (single panels, first in the document) and
`#unspliced-comic`. Excluding the spliced container does not help, because the
outer one matches and its first image is the spliced panel; the chrome strip
removes the spliced container instead.

Hover text comes from `_extract_webcomic_alt_text`: the WordPress
`comic-alt-text` balloon, then the panel img's `title`/`alt`, then
`og:description`. Captions restating the entry title are dropped at render,
including banner captions padding the title with a decorative word or date.

**ComicControl thumb→full promotion.** These feeds ship only
`/comicsthumbs/<file>` in the enclosure while the full panel is the same filename
under `/comics/<file>`. `_promote_known_thumbnail` rewrites the path segment on
every thumbnail return, the cached read, and the inline path.

⚠ **Timestamp caveat:** the filenames carry a cache-bust unix prefix and the two
files are often generated a second apart, so a naive directory swap keeps the
*thumb's* timestamp — and ComicControl answers a nonexistent timestamp with a
**200 HTML page**, which `/api/img` rejects (422) and the comic breaks.
`_promote_comicsthumbs_in_content` substitutes the resolved full URL whenever its
timestamp-stripped filename matches, falling back to the directory swap only when
no lead is cached.

### A locked strip: `hide_locked_comics` — added 2026-09-06

Some webcomic publishers (cad-comic.com) gate a strip behind a supporter tier
for a stated window — "This Comic is Locked ... exclusive to $3+ supporters
... Unlocks for everyone in 134 days (January 17, 2027)". Reported live as a
lead-image failure (a `comic-image/<id>/?token=...&expires=<epoch>` URL that
403'd) that looked at first like a DeviantArt-style expired-signed-URL bug —
it wasn't: the image is genuinely inaccessible right now, and there is no
fresher URL to resign to.

`LeadImageService._extract_webcomic_lock_until` checks for
`class="single-comic-locked"` and, alongside it, an `unlock-date-text` element
holding the plain-English unlock date. `check_and_cache_webcomic_lock`
persists the parsed date as `entry_lead_images.locked_until` (epoch seconds) —
**reusing the page HTML `_fetch_source_lead_image` already cached for the
lead image**, so detection costs nothing extra, and runs even when no panel
image was found (a locked page has no real comic to extract, which is exactly
the case this exists to catch). A locked page whose date text doesn't parse
gets a 30-day fallback window rather than being read as unlocked or hidden
forever — the date is free-form English, not a machine format.

The render-time filter (`hide_locked_comics` per-feed, `hide_locked_comics_
global` overriding it for every feed, same shape as `hide_unpremiered`) drops
an entry while `locked_until > now()`. No periodic recheck job is needed —
unlike YouTube's "upcoming" status, which has no self-expiring signal and
needs `refresh_upcoming_videos()` polling it, a locked comic's own stated date
does the expiring: the very next list render after it passes shows the strip
again on its own. The starred filter is exempt, same as `hide_unpremiered`'s
— starring is deliberate "track this."

The per-feed unread badge is computed by a separate SQL path
(`_compute_unread_counts_by_feed` in main.py) that has no reason to know about
`entry_lead_images` at all — reported live as "shows an unread for the hidden
post, nothing visible in the feed." `_subtract_hidden_locked_comics_from_counts`
runs a small follow-up query against the (still-locked) rows the pref covers
and subtracts any that are unread from that feed's raw total, rather than
teaching the count query itself to join across the reader and meta databases.

`hide_unpremiered` had the identical gap (fixed 2026-09-11, same session as this
one, via `_subtract_hidden_unpremiered_from_counts`), but can't reuse the same
shape verbatim: there is no indexed meta-DB column keyed by `(feed_url,
entry_id)` for premiere status the way `locked_until` is for a locked comic.
`_youtube_unpremiered_video_id` instead extracts a video id out of the entry's
*link* and checks `youtube_duration_service`'s cached live status (warmed into
memory at startup, so this is an in-memory lookup per candidate entry, not a
DB hit). So its companion walks each qualifying feed's unread entry links and
re-derives that same per-entry check, rather than a single join — candidate
feeds are normally few (a handful of YouTube feeds with the toggle on), so
this costs one small reader-DB query per such feed, not a scan of everything.

**Locked-comic placeholder (readers with `hide_locked_comics` off) — added
2026-09-18.** An entry that isn't hidden still has no fresh lead image while
locked, so `list_entries_for_feeds` and `get_entry_detail` both expose
`is_locked`/`locked_until_ts`/`locked_until_display` on every enriched row
(reusing the same `_locked_until_map`/`entry_lead_images.locked_until` lookup,
not a second query), and the post-list and entry-pane templates render a lock
badge with the unlock date in place of the `<img>` when `is_locked` is true.

### Galleries rank nothing, so they need their own filters

`extract_source_gallery_urls` collects *every* acceptable image in document order
rather than picking a winner, so the scorer's defences do not apply. Two were
live on tinyview, whose comic post injected 14 images (5 panels, 5 chrome, 4
broken):

- **Plugin verdicts now apply here too.** `source_score_adjustment` only fed the
  scorer, so a −200 for chrome demoted it for the lead while leaving it a
  first-class gallery entry. Anything at or below `_PLUGIN_CHROME_SCORE` is
  skipped — a plugin scoring that low is calling a URL chrome, not ranking it.
- **Duplicate filenames collapse** (`_drop_duplicate_basenames`). Tinyview ships
  each panel at a dated path (200) and a bare path (404). Which is real cannot be
  known without fetching, but it can be inferred: prefer the URL carrying the
  entry's own slug. Falls back to first-seen order.
- **The body's one panel folds into the gallery** (`_fold_body_panel_into_gallery`). The webcomic injector puts panel 1 in the
  body and the gallery held the rest, so panel 1 rendered full width above a 2-across grid. When the body's single image is one
  of the source page's gallery images (and there are others), it moves into the grid. Tinyview's per-post
  `tinyview_preview.jpg` share card is plugin chrome.

### Two traps worth keeping

**A plugin verdict is only as good as the paths that honor it.**
`should_skip_source_lookup` was consulted on 3 of 12 `_fetch_source_lead_image`
call sites, and the *storing* paths were not among them — so a plugin-owned host
resolved correctly on render and was overwritten by a background revalidation
hours later (Webtoons episodes reverting to the series thumbnail). Storing paths
go through `_plugin_or_source_lead_image`: the plugin's answer wins, a forbidding
plugin gets no scrape, and a forbidding plugin with no answer yields NULL rather
than a scraped one. The old code stored NULL outright, blanking panels the plugin
could have named.

**Name heuristics must not run against machine-generated filenames.**
`[-_]ad[0-9]` exists for `Cert-ad1.png` and cannot tell it from `-ad27-` inside a
UUID — two Tapas panels were rejected as ad slots. `_UUID_BASENAME_RE` generalizes
the one-host-at-a-time exemptions. Only the *filename* half is exempt: `/ads/`
still names a directory, so a UUID in an ads directory is still an ad. A plugin can claim the same filename-only exemption through
`trusts_image_filename`: SMBC builds comic filenames from the strip's slug plus `_ad`.

## An embed URL wearing an anchor is still an embed

sonarsource ships its video as `<a href="https://www.youtube.com/embed/<id>">`.
`_embed_standalone_youtube_links` knew `watch?v=`, `youtu.be/` and `/shorts/`
only, and `extract_video_id` could not parse `/embed/` either — so nothing
recovered it. Both now accept `/embed/` and `youtube-nocookie.com`.

The paragraph-sole rule is the scope guard and is unchanged: a link inside a
sentence stays a link. The anchor's *text* was never required to be a bare URL.

**The scope guard only checked the anchor's *immediate* parent, so an inline-wrapped
citation link slipped past it (2026-08-30).** `<p>Inigo Montoya once said, <em><a
href="youtu.be/…">the quote</a></em>.</p>` has `<em>`, not `<p>`, as the anchor's
immediate parent — the rule's `if parent.name == "p"` never matched, so the
"other prose present → leave it alone" comparison never ran at all, and the anchor
alone got swapped for the player. Result: the quote text vanished (`replace_with`
only touches the `<a>`), leaving "Inigo Montoya once said," dangling in front of
a video that isn't what the sentence is about — a citation link, not an embedded
one. `_standalone_link_target` (shared with `_embed_standalone_bandcamp_links`,
which had the identical bug) now walks up through inline formatting wrappers
(`em`/`strong`/`b`/`i`/`span`/…) to
find the true block ancestor before running the same text-equality check, so a
styled-for-emphasis link gets exactly the same "sole content of its block" rule a
bare one always had — no exemption, just the correct comparison target.

## A body image that fails has to be able to try again

The hero has always had an `onerror` that retries via `/api/img?u=…`; body images
had none, so a failed load was blank space. Invisible until a post's `og:image`
*is* its body image — `_strip_lead_image_opener` then drops the hero as a
duplicate and the only copy left is the one without a fallback (sonarsource.com).

`add_img_proxy_fallback` adds the same handler. It is a **retry, not a rewrite**:
the direct URL stays the first attempt. Preemptive proxying is
`proxy_hotlink_images`, for hosts where a direct load is known to fail. Only tags
without an `onerror` are touched, so the pass is idempotent.

**Whole-body preemptive proxying is opt-in** (`proxy_body_images` setting,
Settings → Account → Appearance, off by default): every remote `<img src>` in
the article pane routes through `/api/img`, `srcset` is dropped so the browser
cannot pick a direct URL instead, and only the named-host hotlink rewrite above
is skipped as redundant — `add_img_proxy_fallback` still runs. **The fallback
is not just a retry-through-proxy; on an already-proxied image it is the only
thing that hides a genuine failure** (`display:none`), so an image dead at the
source (a wixmp token with no readable `exp` claim that turned out to already
be dead — see "Signed image URLs rot" in Plan.md) rendered as a bare
broken-image icon the first time this shipped, until the fallback was restored
for the proxied case too (2026-08-20). Read Mode has always done this
unconditionally — same job, offline needs the manifest to see same-origin
URLs — via the now-shared `proxy_all_body_images` (renamed from
`proxy_reader_images`, since a second caller no longer makes the old name
accurate). Off by default because proxying every body image (not just heroes
and known-hotlink hosts) raises `/api/img` traffic and cache size sharply, and
losing `srcset` costs high-DPI screens their 2x asset.

## Choosing a lead image: what gets thrown away, and what sneaks through

The selector is a pile of heuristics, and its failures come in two opposite
shapes. Both were live on 2026-08-12 and each one silently produced a *plausible
wrong answer*, which is why they went unnoticed.

**Site chrome that was being kept.** blogs.windows.com made its site icon the
article image. Both available signals missed it: the alt text said `Site Icon`
but `_LOGO_URL_PATTERNS` only allowed `-`/`_` between the words — and that
pattern is matched against alt/title *text* as well as URLs, where words are
separated by spaces. The file was `Windows11Icon.png`, CamelCase, so the
`[-_]icon.png` rule needed a separator that never existed. Separators are now
`[-_\s]`, and the icon-filename rule is separator-optional behind a lookbehind so
`emoticon.png` and `lexicon.png` stay safe.

**Real art that was being thrown away.** Two of these:

- *A title that contains a hint word.* `round` is a shape hint for a cropped
  avatar (`avatar-round.png`) and was matched against the whole path, so Standard
  Ebooks' **"The Third Round"** lost its cover — a perfectly good 1400×2100 JPEG
  — because the word appeared in a *directory segment that is a book title*. The
  hint now applies to the filename only. Same class of false positive the
  `profile` guard in that pattern already documents for DeviantArt.
- *A file honestly named "fallback".* Full Circle Magazine's genuine podcast
  cover art is `covers/podcasts/fallback.webp` — the art used when an episode has
  none of its own — and the placeholder rule reads the name. Declared dimensions
  now override it, since a page sizing an image at 640×360 is asserting intent.
  ⚠ The bar is **hero scale (400×200), not the ordinary minimums (200×100)**:
  WordPress's `blank.jpg` is a 200×200 white box sitting exactly on the floor, so
  an at-or-above rule readmits the canonical placeholder. An existing regression
  test caught that immediately.

**A negative is cached, so a wrong rejection is sticky.** Each of these stored
`image_url = NULL` and stopped re-resolving, so fixing the rule is only half the
job — the poisoned rows have to be cleared for the entries to recover.

**A third shape, found the same day but not fixed until 2026-08-24:
site chrome kept because the check that would have caught it never ran.**
joanwestenberg's own byline avatar became the lead image
(`/p/nobody-wants-your-newsletter-you`) — two independent bugs, found together:

1. **`_extract_first_image_url_from_html` (the feed-body scanner) never
   checked alt/class/id text for avatar hints.** `_is_source_image_tag_acceptable`
   already did — `combined_hint_text` includes `alt`/`title`/`aria-label`/
   `data-testid`/`class`/`id`, checked against `_AVATAR_HINT_PATTERNS` — but the
   feed-body scanner only called it `if source_url`, and every one of its six
   call sites passes no `source_url` (that parameter is for a separately
   *fetched source page*, which a feed-body scan by definition doesn't have).
   So the check was live code with no reachable caller — dead by construction,
   not by regression. The avatar's alt was literally `"JA Westenberg's
   avatar"`; the URL (a wixmp/Cloudinary-style fetch URL) had no such wording
   anywhere in it, so the URL-only checks (`_looks_like_avatar_url` et al.)
   had nothing to catch. Fixed by extracting the hint-text check into
   `_has_avatar_hint(attrs, resolved_url="")` and calling it unconditionally,
   early, in the feed-body scanner too — deliberately *not* also enabling
   `_is_source_image_tag_acceptable`'s other checks (dimension floors, the
   square-at-small-scale heuristic, banner-shape) for the feed-body path,
   since those are a bigger, untested behavior change for other feeds whose
   only available image is genuinely small; the avatar-hint text is the one
   piece of evidence that's unambiguous no matter which path found the tag.

2. **The avatar's `srcset` mangled the URL before either check ran.**
   `_parse_srcset_urls_descending` did `srcset.split(",")` — correct for an
   ordinary srcset, wrong for a CDN URL that embeds its own comma-separated
   transform parameters ahead of the real path (Substack/Cloudinary "image
   fetch" URLs: `.../fetch/f_auto,q_auto,fl_progressive:steep/https%3A%2F%2F
   ...png 2x`). The naive split cut the URL at an internal comma, leaving a
   fragment (`fl_progressive:steep/https%3A%2F%2Fsubstack-post-media...`)
   that doesn't start with a scheme, so `urljoin` resolved it as *relative* —
   producing a URL under the post's own path that 404s. That was the reported
   symptom (a thumbnail that flickered and failed): the list rendered the
   mangled URL, the browser failed it, and the fallback swapped in. Fixed by
   scanning each srcset candidate as one whitespace-delimited token (a URL
   never contains whitespace, however many commas it has) with only the
   *descriptor* comma-terminated — the HTML standard's actual "parse a srcset
   attribute" algorithm, not a plain split. Host-agnostic: covers any CDN with
   this URL shape, not just Substack's.

Either bug alone would have produced a wrong-but-plausible image; together
they compounded (a mangled URL AND an unfiltered avatar). Fixing #1 without
#2 would still store a 404ing URL, just now correctly rejected before it got
that far — so both were needed to actually resolve the case.

**A fourth shape, found 2026-09-16: a hint word matching *inside* another word,
with no boundary at all.** An ArtStation piece by markus_just — filename
`markus-just-greenhouserez.jpg`, the artist's own "Greenhouse" + "rez" — lost
its lead image because `_AVATAR_HINT_PATTERNS`'s `user` alternative had no
boundary guard, so it matched the "user" hiding inside "…hous**er**ez" (`house`
+ `rez` concatenated). `profile` in the same pattern already carries a negative
lookbehind for exactly this class (the DeviantArt `_peccary_profile_` case
above) — `user` was added later and never got the same guard. Fixed by giving
it the identical `(?<![a-zA-Z0-9_])` lookbehind.

A second, unrelated entry (raikoart) hit the same *class* of bug one layer
over: its image filename embeds a real UUID *after* a human-readable artist-
name prefix (`sean-raiko-tay-ddad9lc-2702fb07-6b57-4646-ad1e-200b5c886b11.jpg`),
and `-ad1e-` inside that UUID matched the ad-slot filename rule. The existing
`_UUID_BASENAME_RE` opaque-name exception (see "A basename containing a UUID"
above) only recognized a UUID *at the start* of the basename — Webtoons' shape,
not ArtStation's. Broadened from an anchored `^UUID...` match to an unanchored
search for a UUID *anywhere* in the basename, since the reasoning ("this span
is machine-generated, name heuristics can't read it") holds regardless of what
precedes it.

**Quantified, not assumed systemic.** Swept all 3,460 stored ArtStation
`/artwork/` entries directly against the live resolver: 3,450 already resolved
correctly, 6 have no `<img>` in their stored body at all (nothing to find), and
exactly these 2 were rejected by a boundary bug — both fixed, both re-resolve
correctly post-fix, confirmed via a full re-sweep (3,452/3,460 now). Two more
entries remain unresolved for a *different*, deliberately unfixed reason: one
artist titles a character-design piece "avatar-sho-sheet" (the bare word
`avatar` is a real, common avatar-image signal everywhere else — narrowing it
would reopen the false-negative side of this same tradeoff) and one embeds
"-logo" in their own artwork's filename (a legitimate watermark, not site
chrome, but indistinguishable from one by name alone off-domain, since the CDN
asset lives on a different subdomain than the article page). Left as rare,
understood edge cases rather than a third heuristic — same call already made
for feed-tag suggestion suppression (Plan.md: "do not attempt a third
heuristic").

## Several images in one container are a row — unless they are a comic page

`.entry-content p:has(> img + img)` lays a container's images out as a wrapping
flex row (written for paizo's three 250px covers). Two properties broke
full-width images, measured in Chromium:

| | comic panels | paizo covers |
|---|---|---|
| with `width: auto` | 300x165, 2/line | 16x21 |
| without | 700x384, 1/line | 250x250, sharing |

`width: auto` **discards the `width` attribute**, so the used width comes from
whichever `srcset` candidate is chosen — and `sizes="auto"` in a flex container
picks a small one. `flex: 0 0 auto` is the other half: a flex item shrinks below
its intrinsic width by default. `width: auto` now survives only for `.npf_row`,
whose `width: 100%` would otherwise force one image per line.

A top-level `<img>` also gets `margin-bottom: 1em` — images inside a `<p>` take
spacing from the paragraph, a bare one has none.

## dresdencodak draws its own list crop, for half its comics

`dc_minis_<n>.jpg` is the article image (#27 is 1500x4875, a sliver as a
thumbnail); `dc_minis_<n>_thumbnail.jpg` is a 2500x1000 crop. Derived, not
fetched — `thumbnail_from_lead_image` runs on the render path and is network-free
by contract.

Restricted to `dc_minis_`: every DC Minis strip has the crop, no Dark Science
page does (`ds_185`, `ds_186_silder`, `ds_187_silder` all 404). The **reverse**
derivation is absent on purpose — stripping `_thumbnail` 404s for #25 and #22,
whose only published file is the `_thumbnail` one, so that *is* their comic.
Demoting the crop while scoring the page was tried and is inert: those pages
carry no other candidate.

## A comic's prev/next arrows are not its lead image

dresdencodak's feed opens with `<img alt="Previous" height="30" src=".../prev_002.png">`,
so the arrow won the first-image bonus and became hero and thumbnail. `main.py`
already stripped these from the *body* (`_COMIC_NAV_ALT_RE`); nothing stopped one
being chosen as the lead.

Matched on a basename that is only the nav word plus an optional number, because
these are ordinary English: `first-contact.jpg` is a comic, `prev_002.png` is a
button.

## An `<img>` inside a `<script>` is source code, not an image

monstersoupcomic's bookmark widget does `document.write('<img src="'+imgTag+'">')`,
and the scan produced the lead `https://monstersoupcomic.com/'+imgTag+'`.
`<script>` blocks are stripped once in `_fetch_page_html` rather than at each of
the ten `_IMG_TAG_RE` scan sites. Safe there: this class reads no JSON-LD, and
`og:`/`meta` live in `<head>`.

## An age gate is the one image that is definitely not the post

An adult webcomic serves a content-warning interstitial *instead of* the strip,
so a scrape finds it where the comic should be — and on a feed whose body has no
image, `_inject_webcomic_panel_into_bodyless_entry` puts it in the article
(monstersoupcomic captioned a post about paintbrushes with it).

Matched separator-optional (`maturecontentwarning`, `age_gate`, `nsfw-warning`)
but only in gate shapes: `the-warning-sign-chapter-4.jpg` still passes.

Removing it exposed the next layer — `/images/blog_on.png`, a 99x44 nav button.
`<name>_on.png` / `_off.png` is the rollover convention, and the size floor
cannot catch it: the dimensions are neither in the URL nor on the tag.

## A caption that never changes is the site's, not the post's

Webcomic captions fall back to `og:description`, where many sites put a fixed
blurb. The existing guard rejects one equal to `og:site_name`; Penny Arcade ships
no `og:site_name` and a real sentence, so nothing in a single page marks it as
boilerplate.

What marks it is that it does not vary. The test is **across the feed**: if
another entry already carries this exact caption, neither is a caption. The first
entry cannot know and stores it; the second recognises the repeat and
`_clear_feed_boilerplate_title` drops it from every row and the in-memory cache.
Scoped to one feed; `image_alt` is untouched. The live sweep cleared 530 rows
across 139 captions — mostly taglines, plus stock-photo alt text reused across
opensource.com articles.

## A webcomic wants a different image in the list than in the article

Penny Arcade strips are ~1050×438 — three panels side by side, which is three
unreadable smudges at thumbnail size, while panel 1 is legible. The two are
derivable from each other (`…/comics/<hash>.jpg` ↔
`…/comics/panels/<hash>-p1.jpg`), so the `thumbnail_from_lead_image` plugin hook
returns a thumbnail crop from the already-resolved lead image with no extra
fetch, safe on the render path.

Getting that right needed **three** places to agree, and fixing the first two was
not enough:

1. `should_skip_source_lookup` — without it the page scan takes the first `<img>`
   (panel 1) and stores it as the article image, beating the plugin's own
   og:image fallback. The plugin's docstring described behaviour it never reached.
2. `get_cached_entry_thumbnail` — the panel-bypass returned `None` rather than
   falling back, so a cached panel produced *no thumbnail at all*.
3. `_inject_webcomic_panel_into_bodyless_entry` — re-scanned the source page **at
   render time** and injected panel 1, discarding the strip that had just been
   resolved. It now honours the same `should_skip_source_lookup` answer the
   storing path uses, so a plugin-owned host is never re-scanned; hosts with no
   plugin opinion still scan, which is the case that injection was written for
   (mahonoir's enclosure is a share card, so the page really is the only source).

## A thumbnail URL is often the full-size one with a smaller number in it

Some hosts render a single asset at any width from a query parameter, and a feed
links the small one because that is what its own list view uses — leaving the
subscription permanently at thumbnail resolution when the large render is one
number away and costs no extra request.

`feed_display_prefs.image_size_rule` holds `"<param>=<value>"` (e.g. `"w=1600"`)
and `upgrade_image_size_param` applies it in `_lead_image_display_url`, before
proxying, so `/api/img` caches the size actually shown.

The rule is stored per feed rather than hardcoded, for two reasons. Which
parameter carries the width is a fact about one host, and so is the ceiling: a
host that has one commonly ignores
an over-large value and returns its **default thumbnail** instead of an error or
a clamp, so a rule set too high makes images smaller, not larger — the value has
to be probed per host and remembered next to that feed. A URL without the named
parameter is returned unchanged, so a rule on the wrong feed is inert.

## An image-less feed body is missing placement, not just pictures

A feed that ships complete prose and no `<img>` (paizo's blog) hides two things:
the images, and where they went. `inject_source_images` originally appended every
source image as one gallery at the end, which recovers the first and discards the
second.

`_source_article_body` prefers the source article itself, readability-extracted
from the same cached page the gallery already fetched: on a paizo post that is 7
images interleaved through 1,329 words, at the author's own break points, instead
of 7 images in a pile.

**It declines when the page is not the article.** A client-rendered site (tinyview) serves only its framework, which readability
keeps whole; a `declines_source_article` plugin flag makes the feed use the gallery instead, and an extraction sharing under 30% of
its words with the feed's own text is rejected for the same reason.

**Render-time, never stored.** A feed entry's body is overwritten by the next
refresh — the reason re-fetch refuses feed-provided entries at all — so
substituting on render is the only version of this that survives.

**The fetch is synchronous**, unlike the gallery's prime-and-retry. Deferring to
a later open shows a body still missing its pictures, which is the case
`fetch_source_html_now` exists for. The async path was tried and failed in
practice: a paizo page is ~1MB against a 0.8s wait, and the cache is per-process,
so the first open after any deploy produced *no images at all* — the gallery
fallback reads the same cache. Only the first open of an entry pays.

**A site that marks its content should name it.** `content_selectors` slices the
page to the article before extraction, and the slice then goes through the
*whole-body* path rather than readability — the slice is already only the
article, and re-running readability over a run of sibling section wrappers kept
the single highest-scoring one, emptying two of three test posts. Readability
cannot separate a "Back to Blog" link, a tag row, a sharing widget or a
related-posts rail from the piece, because by its measure they are the same
stuff. Unmatched selectors fall back to whole-page extraction, so a markup
change loses the chrome-trimming rather than the body.

Two guards make it decline, falling back to the gallery: an extraction with no
`<img>`, and one under 50 words. Both describe a page readability could not make
sense of, and the feed's own text is better than a thin substitute. It is also
what keeps a webcomic feed — whose page is one image and no prose — on the
gallery path it already relies on.

**The caller gates on the body already being thin, too — added 2026-09-06.**
Both paths above exist for a body with 0 images (paizo) or 1 (a webcomic's
gallery-append case); neither exists for a normal, image-rich post, but nothing
stopped `get_entry_detail` from calling `_source_article_body` regardless once
a feed's `inject_source_images` pref was on. On a fast host that's merely
wasted work; on play.nobleknight.com, which needs FlareSolverr to pass its bot
challenge, it turned into a 6+ second synchronous render for a post that
already had four images in place — reported live as "missing lead img & thumb,
takes a long time to load" (the images were there; the render was just slow
enough to look stuck). The call site now skips both paths outright once
`content_html` already has 2+ `<img>` tags.

## Image bytes: the dimension cap is not a size cap

`/api/img` downscales a cached image to `LECTIO_IMG_CACHE_MAX_DIM` (3840) on the
longest side. That says nothing about how many bytes it weighs. A 3840x2160 RGBA
**PNG** is exactly at the cap, so `_maybe_downscale_image` returns it untouched —
at 11.6 MB, shipped whole on every article view. Reported as "this image loads
slowly every time", which it did, because it does.

`_maybe_shrink_oversized_image` adds a byte budget (`LECTIO_IMG_TARGET_BYTES`,
default 1.5 MB, 0 disables). Over it, the image is re-encoded to WebP:

- **Lossless** for small, few-colour images — logos, pixel art, diagrams,
  screenshots — where lossy compression visibly damages hard edges and text.
- **Lossy q85** for everything else, on the reasoning that a large full-colour
  image is photographic or painted, which is the case lossy handles best.

**Both gates were measured, and the obvious implementations are wrong.** Trying
lossless first and falling back cost **12.3s** in the request path; lossless alone
on that image is 6s and still 7.9 MB. Its colour count is 42,082 — low enough
that a naive "few colours means line art" test sends painted artwork down exactly
that slow path. So pixels are checked first (cheap, and pixel count is what makes
the encoder slow) and the colour scan only runs where the answer is both fast and
true. Result on the reported image: **11.6 MB → 0.17 MB in 0.54s**, with line art
verified pixel-identical.

Both re-encoders now run via `run_in_threadpool`. `/api/img` is an async route, so
running a multi-hundred-millisecond bitmap decode inline blocks the event loop and
every other request on the worker queues behind one large image. Both settings are
read *before* entering the pool, so the threaded call is pure CPU with no DB access
and no tenancy context to carry.

The budget is an instance setting (**Administration → Image cache**), with the env
var as its default — the same shape as `LECTIO_IMG_CACHE_MAX_DIM` beside it, and
admin-only for the same reason: it decides how every user's images are stored.

## Transparency: `convert("RGB")` paints line art black

`Image.convert("RGB")` keeps whatever RGB sits *under* the alpha channel, and for
line art that is black — so a transparent PNG becomes a solid black rectangle.
Measured on `what-if.xkcd.com/imgs/a/138`: mean luminance **33** the naive way
against **235** composited onto white. Two paths had it, in two disguises:

- **`/thumb`** called `.convert("RGB")` outright, and now composites onto white
  first. White rather than a theme colour because the output is a JPEG cached and
  shared across users and themes, so the background is chosen once — and this
  kind of image (diagrams, logos, line art) is drawn for a light page. The
  zoom<1 letterbox canvas follows the same rule: white when the source had alpha,
  black for photos.
- **The starred archive** tested `"A" in img.mode`, which is `False` for a
  *palette* PNG (mode `"P"`, transparency in `img.info`) — so precisely the
  images this breaks were the ones it flattened. WebP carries alpha, so capture
  keeps it, and normalization moved ahead of the resize since LANCZOS on a
  palette image resamples palette indices rather than colours.

**Neither fix reaches bytes already stored.** A saved entry's images are rewritten
to `/starred-asset/<hash>` at render time, so the body shows the stored copy, not
the live image — only a re-fetch restores the alpha
(`scripts/repair_flattened_archive_images.py`; 143 what-if assets restored
2026-08-04). Candidates are found from the **WebP header** rather than by
decoding: an asset declaring no alpha whose source format *can* carry it is a
suspect, a 32-byte read instead of decoding 25k images (a decode scan did not
finish in ten minutes). A candidate is only rewritten when the re-fetched source
has a *meaningful* alpha channel — xkcd's book covers have a fully opaque alpha
channel and artwork that is simply dark, and an earlier pass "repaired" those into
byte-identical output and reported a fix that never happened.

Cached thumbnails were already black too, so the fix needed a cache bust:
`_THUMB_RENDER_VERSION` joins the cache key (the same idiom as the existing `_p2`
suffix), so old entries are never looked up again and each thumbnail re-renders on
first view — no mass delete of the 59k-row, 431 MB cache and no refetch storm.

At render time the theme paints behind transparent images via `--img-backdrop`,
white in *both* themes: transparent article images are overwhelmingly black line
art drawn for a light page, and an image that changed appearance when you toggled
the theme would be worse than one that never does. Setting the variable to
`transparent` restores the untouched look with no re-fetch — which is the point of
doing it in CSS rather than in the stored bytes. Deliberately not applied in Read
Mode, where `#reader-columns *` forces `background: transparent !important` for
e-ink contrast and transparent art already lands on white.

## Thumbnails must reuse the image proxy's bytes

`/thumb` fetched its source URL directly and never consulted `img_cache`. For an
image behind a short-lived signed URL that is fatal: the article renders fine
(`/api/img` holds the bytes under a token-stripped key — see
[DeviantArt mature images](#deviantart-mature-images-signed-for-minutes-cached-for-good)) while the thumbnail re-requests the dead URL, gets a 401, and is
recorded in the recently-failed set. The result is a post with a working image and
no thumbnail, permanently, plus a failing fetch on every list render. Found on a
deviation whose token expired two days earlier.

The proxy cache is now consulted first, and — importantly — **before** the
recently-failed short-circuit. Ordering it the other way preserves the bug: the
host *is* failing, which is precisely when the cached bytes are the only way to
get a thumbnail.

**A related way to lose a thumbnail: comparing two references to the same file.**
`GunnerkriggPlugin` derives the panel URL from the entry's `?p=` number and
bypasses any *cached* URL that differs, so a stale site banner cannot win. It
compared strings exactly, and lost twice over — the site serves the panel with a
`?v=<timestamp>` cache-buster, and the derived URL inherits the **entry link's**
scheme, which that feed still publishes as `http://` for an image served over
`https://`. So the plugin declared the very image it derives "not preferred" and
suppressed it. The article still rendered the picture, because that path does not
consult the bypass, which is exactly how it presented: a comic post with an image
and no thumbnail. Comparison is now on host+path (`_same_file_key`); the cached
URL is still *served* untouched, cache-buster and all, since rewriting it is the
ComicControl mistake `_promote_known_thumbnail` documents.

## Batched meta-DB writes during the per-feed backfill

`fetch_and_store_lead_images_for_feed` (the refresh-time backfill, one call per
feed) used to call `store_entry_lead_image` once per qualifying entry, each
call opening its own meta-DB transaction and committing on exit. Under a
concurrent refresh pass, dozens of these single-row commits stack up behind
other threads' writes on the same per-thread meta connection (`get_meta_connection`
hands out one persistent connection per thread, and SQLite allows exactly one
writer at a time even in WAL mode) — see Plan.md Tier 1's refresh-contention
item, where a live capture caught a single-row `entry_lead_images` upsert
taking 5.8-7.9s of pure `SQLITE_BUSY` retry.

`store_entry_lead_image` now takes an optional `batch` list: when given, it
appends `(feed_url, entry_id, image_url, fetched_at)` instead of writing
immediately (cache update and the thumb-pin sink call are unaffected — see
above). `fetch_and_store_lead_images_for_feed` passes its own `pending` list
to every call, flushing it via one `executemany` (`_flush_pending_lead_images`)
every `_LEAD_IMAGE_WRITE_BATCH_SIZE` (25) entries, and always once more in a
`finally` around the loop so an early return or an unexpected exception
mid-feed can't drop already-buffered rows — only the last partial chunk (at
most 24 entries) is at risk on a hard crash, versus none before. This is a
per-feed batch, not a global one: two feeds backfilling concurrently in
different threads still each hold the writer lock only for their own chunk's
`executemany`, not for each other's.

Everywhere else `store_entry_lead_image` is called — the async request-path
writer and DeviantArt/dev.to API seeding — still commits per call; the
per-feed backfill's loop and the chunk-level backfill below were sized as
real, measured contributors (see Plan.md).

**The chunk-level backfill (`_do_backfill_entry_list`) got the same treatment
2026-09-03.** It's the render-triggered counterpart to the per-feed backfill —
called with whichever visible entries on a rendered page still lack a cached
thumbnail — and shares the exact same per-entry-commit shape, just grouped by
feed differently: one call can span many feeds' worth of entries (the chunk
backfill semaphore already serializes *calls* to this method, but each call
could still commit once per entry across every feed in that chunk). It builds
the same two `pending`/`pending_alts` lists across its `for feed_url,
entry_pairs in by_feed.items(): for entry_id, entry_link in entry_pairs:`
double loop, flushing at the same 25-entry/`finally` points — a chunk
spanning several feeds still only pays for a handful of `executemany` calls,
not one per visible thumbnail.

**`store_entry_image_alt` got the same treatment 2026-09-03**, after a live
capture showed it, not `store_entry_lead_image`, as the actual `slow_sql`
offender post-fix (8.5s and 3.7s upserts — see Plan.md). It's a separate
UPSERT on the same `entry_lead_images` row (different columns: `image_alt`/
`image_title` instead of `image_url`), reached from 2 of the loop's branches
via `_maybe_store_alt_from_cache` right after a source-page fetch resolves a
caption. It takes its own optional `batch` param and its own
`_flush_pending_image_alts`, flushed at the same 25-entry/`finally` points as
the lead-image batch above but as an independent list — the two streams don't
share a flush, so one running long doesn't delay the other. The
boilerplate-title read (`_title_is_feed_boilerplate`) and its rare
feed-wide clear (`_clear_feed_boilerplate_title`) stay synchronous:
they touch *other* entries' rows, not the one being written, and aren't the
per-entry volume driver.

## Manual-tag eligibility check: bulk per feed, not per entry

The per-feed backfill loop restricts background thumbnail refresh to entries a user still cares
about: unread, saved, or manually tagged (see `_backfill_feed_entries`'s per-entry loop). The
manual-tag check (`_entry_has_manual_tags`, since removed) called `reader.get_tags(resource_id)`
once per read/unsaved entry — every refresh cycle, for every feed with any read history. Two bugs
in one: it checked for a tag-key prefix (`tag:lectio:`) that nothing ever wrote — the real prefix
is `lectio.manual_tag.` (`main.MANUAL_TAG_KEY_PREFIX`, mirrored privately in
`services/saved_articles.py`) — so the check always evaluated false and silently skipped every
manually-tagged read entry from the feature it exists for; and it cost one query per entry via
reader's own SQL query-builder (`reader/_storage/_sql_utils.py`, which rebuilds fragments through
`textwrap.dedent` on every call), which a live `py-spy` capture during a real refresh pass caught
as the dominant GIL-holding cost in the whole request-serving process (82% of sampled
`(active+gil)` stacks — see Plan.md Tier 1's refresh-contention item).

Fixed to one bulk query per feed, alongside the existing `saved_entry_ids` precompute in
`fetch_and_store_lead_images_for_feed`: `SELECT DISTINCT id FROM entry_tags WHERE feed = ? AND
key LIKE 'lectio.manual_tag.%'` against `reader._storage.get_db()`, building a `set[str]` checked
with an O(1) membership test in the per-entry loop instead of a round trip per entry.

## DeviantArt mature images: signed for minutes, cached for good

DeviantArt serves images from wixmp with a signed JWT in the query string. Ordinary deviations are *usually* signed with no `exp` claim at all (which is not the same as permanent — see below); **mature** ones are signed for about **15 minutes** with a readable `exp`, and every variant (`content.src` and every thumb) shares the expiry — so there is no long-lived variant to prefer, and a stored URL is normally dead by the time the post is read, showing neither image nor thumbnail.

Nothing scheduled can fix that: a nightly re-sign yields images dead a quarter of an hour later. The re-sign therefore happens **on open** — `_resign_expired_deviantart_images`, run in `get_entry_detail` just before the hotlink-proxy rewrite.

What keeps it cheap is the proxy's byte cache, which was already most of the answer: `wixmp.com` is in `_HOTLINK_IMG_HOSTS`, so these images render through `/api/img`, and `_img_cache_key_url` strips `token`/`sig`/`exp` (`_IMG_CACHE_VOLATILE_PARAMS`) from the cache key. Once the bytes are cached under *any* valid token they answer for every later one. So the re-sign fires only when a token has already expired **and** the cache has no copy — one API call per image over its lifetime, not one per view. The fresh URL is persisted back onto the entry so the list thumbnail starts from it too.

**"No `exp` claim" does not mean permanent — found 2026-08-20.** A live entry (a GIF) had a JWT with no `exp` field, was trusted as permanently valid on that basis alone, and was already dead (wixmp answered `400 image is invalid` directly, no proxy involved). A feed-wide check found **22,597 of 22,884 stored wixmp tokens carry no `exp` claim** — the code had been trusting all of them blind. Calling the DeviantArt API for every one of those on first open would burn through its rate limit for no reason, since the large majority genuinely are fine — so `_wixmp_url_is_live` interposes a plain HEAD at the image host itself (SSRF-guarded like any outbound fetch, no DA API budget spent) before trusting a no-`exp` token; only a URL that fails that check falls through to a real re-sign.

`scripts/refresh_expired_deviantart_images.py` remains as a manual catch-up over the same routine. Note it must use `get_deviantart_user_token()` rather than reading `deviantart_access_token` directly: DA access tokens last an hour, so any batch reading the stored value 401s on almost every run.

## Pinning a list thumbnail before its signed URL dies

The re-sign above closes the loop for the *article* view, but only because
someone opened the article — that is what makes `/api/img`'s cache hold a
copy. Measured 2026-08-18: of 22,903 stored wixmp lead-image URLs, only 583
(2.5%) had ever had bytes land in that cache. The other 97.5% are entries
nobody has opened, so their **list** thumbnail — which reads the stored URL
straight out of `entry_lead_images` and never goes through `get_entry_detail`
— has nothing to fall back on once the token expires. A feed's thumbnails
stayed broken until each entry was opened once, by hand.

The fix pins bytes proactively, during the enhance pass, while the token is
still fresh — rather than waiting for a page view to populate the cache.
`services.lead_images.LeadImageService.store_entry_lead_image` is the single
choke point every lead-image write goes through (enhance pass, DeviantArt/
dev.to API seeding, the tuning-strategy preview route), so a sink hooked
there (`set_thumb_pin_sink`, wired in `main.py` at import time — the same
shape as `set_page_tag_sink`) sees every candidate exactly once, without
`services/lead_images.py` importing anything from `main` (the fetch/cache
code has to live in `main.py`, where `httpx`/`url_guard`/`img_cache` already
live; services must not import main). The cache update and this sink call are
always synchronous; only the meta-DB write can be deferred (`batch=` — see
"Batched meta-DB writes" below), so the pin still fires the moment a signed
URL is seen regardless of when its row actually commits.

**Detection is host-agnostic.** `_url_is_signed` reuses
`_IMG_CACHE_VOLATILE_PARAMS` — the same query-param set `_img_cache_key_url`
already strips — rather than a DeviantArt-specific check, so any future
signing CDN (S3 presigned URLs, Tapas's `__token__`) gets the same treatment
for free.

**A separate cache namespace, not the general `/api/img` one.** `/api/img`
and `/thumb` share one cache key formula (`sha256` of the URL with signing
params stripped), because both want the *same* bytes at *full* resolution.
Pinning could have reused that key — `/thumb`'s existing fallback already
checks it — but the pinned copy is deliberately smaller (~30 KB target,
`_ENTRY_THUMB_MAX_DIM` = 400px, vs ~121 KB average in the general cache), to
keep a backfill over tens of thousands of entries cheap. Storing that
downscaled copy under the *shared* key would mean `/api/img` serves the
low-res thumbnail as the full article image too. So entry pins get their own
prefix (`entrythumb:`, keyed by `(feed_url, entry_id)` via
`_entry_thumb_cache_key` — sha256 (a CodeQL false positive on sha1 here,
since entry_id is a public feed-entry id, not a credential — not worth
arguing when sha256 is free), not the URL, for the same reason
`_feed_thumb_cache_key` isn't: re-pinning replaces the copy in place and an
expiring source URL can't orphan it) and their own serving route
(`/api/entry-thumb?feed_url=&entry_id=`), exempted from `_evict_img_cache`'s
TTL sweep exactly like the per-feed pin. `list_entries_for_feeds` substitutes
that stable URL for the raw signed one whenever a pin already exists for the
entry being rendered (`_url_is_signed(_thumb) and
has_pinned_entry_thumbnail(...)`) — a cheap indexed lookup per rendered row,
not a bulk pre-fetch, because unlike the feed tree a post list is already
page-bounded.

**Pin once, not every refresh.** The sink is a no-op once a pin exists
(`has_pinned_entry_thumbnail` gates the fetch) — the enhance pass calls
`store_entry_lead_image` for an entry every refresh even when nothing
changed (DeviantArt's wixmp token differs on every fetch even though the
underlying image doesn't), so without that gate every DeviantArt entry would
re-fetch its own thumbnail on every pass. This assumes an entry's image
never changes after publish, true for DeviantArt deviations (the actual
driving case); a feed that legitimately swaps an entry's image later would
need its stale pin dropped by hand.

**Go-forward only.** Pinning happens when a lead image is *stored*, so it
does nothing for the 22,320 already-expired URLs sitting in
`entry_lead_images` today — those still need the article-view re-sign (or a
one-time backfill script, not yet built) to recover. What it does prevent is
the number growing further: every DeviantArt entry ingested from now on gets
pinned before its token can die unread.

## Inline SVG has two lives

The stored body keeps the `<svg>` inline; the thumbnail rebuilds the same markup as a standalone `data:` image, which is XML.

- The body has been through an HTML parser, so `svg_sanitize` restores the case-sensitive names (`viewBox`, `linearGradient`, ...).
- `style` is dropped, but its paint and text declarations are first carried over to attributes; without them art drawn through `style`
  paints solid black. Bodies stored before this stay stripped until the feed re-sends them.
- A thumbnail must draw something itself: a sprite sheet (shapes only inside `symbol`, `defs`, `clipPath`, `mask` or `marker`) or a
  `-bg`/`_bg` backdrop frame is passed over.
- Browsers read SVG attributes as CSS, so any value with a backslash is dropped: `\75rl(` spells `url(`.

## Rendering an entry's markup

> Moved from `tenancy.md`'s security list on 2026-08-13.

- **Presentational formatting is preserved, by enumerated allowlist.** Bold and
  italic always survived (`b`/`strong`/`i`/`em` are allowed tags), but *centering*
  did not: `style` was stripped wholesale, `align` was granted only to `img`/`td`/
  `th`/`tr`, and `<center>` fell through the unknown-tag unwrap. Since feed CSS is
  never loaded, nothing could restore the author's intent afterwards. Now
  `<center>` is allowed, `align` extends to block elements (`p`/`div`/`figure`/
  `figcaption`/`h1`–`h6`/`table` — the same "value-constrained, no scripting
  surface" reasoning already applied to table cells, which had simply never been
  extended), and `_sanitize_style_attr` keeps a **fixed table of property →
  literal values** (`text-align`, `font-style`, `font-weight`,
  `text-decoration`, `text-transform`, `font-variant`).
  **Nothing free-form is ever kept**, so there is no place for `url(…)`,
  `expression(…)`, `-moz-binding`, or an escaped payload to survive — an unlisted
  property *or* an unlisted value is dropped rather than cleaned-and-kept, and the
  declarations are re-emitted from the table so the output string is ours.
  Layout and positioning (`position`, `z-index`, `width`, `display`, `opacity`)
  are deliberately excluded: without any scripting they still let feed content
  escape the pane or overlay the app's own UI. The normalized output spacing
  (`text-align: center`) is load-bearing — `style.css` keys its centering rules
  off that exact string.
- **JS-dependent chrome is stripped at render** (`_strip_js_dependent_chrome`).
  Share widgets and lazy "related posts" carousels only become anything once the
  source page's own JavaScript runs; we don't run it, so they arrive as rows of
  dead icons and empty bullets (paizo.com ends every post with a
  `div.sharing_widget` of href-less anchors plus four
  `<li class="blog-item loading">` holding a dice spinner). The safety rule is
  narrow and load-bearing: **only elements with no text *and* no `<img>` are
  removed**, so a real related-posts block (which has headlines) and a real
  gallery (which has images) can never match on class name alone.
- **Sphinx/dvisvgm math sizing** — blogs like eli.thegreenplace.net emit formulas
  as `<object type="image/svg+xml">` / `<img>` whose *true* rendered height rides on
  an inline `style="height: Npx"` (the SVGs' intrinsic dimensions are in `pt`, which
  renders tiny) plus a `valign-mN` baseline class. Since the allowlist strips inline
  `style`, `_promote_math_height` lifts that px height onto a real `height` attribute
  (already allowlisted) before the strip; CSS then honors the per-glyph height and
  `valign-*` baseline instead of flattening every formula to one size. `_MATH_SCALE`
  (default 1.0) is the single knob to enlarge all math (requires re-ingest to apply).
- **Reader-view embed re-injection** — `python-readability`'s `.summary()` strips
  *every* `<iframe>` during extraction (and sometimes keeps the lead image twice),
  so allowlisted players would vanish from Reader view. `build_readability_response`
  pulls the allowlisted embeds out of the raw page (`_reinject_readability_embeds`,
  reusing `_embed_host_allowed`) and appends any the extracted article is missing
  *before* the sanitizer runs — so the re-injected iframes still get sandboxed by
  `_sanitize_iframe`. `_dedupe_readability_images` then drops repeated `<img>` tags
  sharing an `src`. Responsive CSS sizes the iframes (16/9, Spotify fixed-height).
  Because Reader view is served from Lectio's own origin, relative `src`/`href`
  URLs would resolve against Lectio and 404: `Document(url=source_url)` lets
  readability absolutize the summary, and `_absolutize_article_urls` then runs a
  final `make_links_absolute` pass over the article (covering the BS4 content
  fallback, which returns its element verbatim) — fixes pages that use
  page-relative image paths with no `<base>` tag (e.g. fabiensanglard.net).
- **Feed-side YouTube recovery** — the embed `<iframe>` is stripped at ingest but
  the raw feed still carries it, so the media scan (`extract_youtube_embeds`,
  re-parsing the raw feed with sanitize off) caches the video ids and
  `_inject_recovered_youtube_embeds` refills the empty placeholder it left behind:
  WordPress' `<figure class="...is-provider-youtube">` **or** ArtStation's
  `<div class="video-wrapper media-asset...">` (matched by `_YT_EMBED_PLACEHOLDER_RE`).
  The id scan recognizes both the standard and privacy host (`youtube-nocookie.com`).
- **Source-page embed recovery (feed pane)** — entries ingested *before*
  `services.reader_sanitize` stopped stripping `<iframe>` at feed-parse time lost
  their players, and (unlike the placeholders above) leave *nothing* to refill —
  no `figure`, no `video-wrapper` — and the raw feed item has often scrolled out
  of the window, so the feed-side scan can't help. `_inject_recovered_source_embeds` (called from `get_entry_detail`
  after the cleanups, skipped for native YouTube feeds) handles this: when the
  stored body has no `<iframe>` and the entry has a source link, it reads the
  lead-image **source-HTML cache** (shared with the lead-image scraper, so it's
  often already warm; on a miss it queues `queue_source_html_fetch` and leaves the
  body unchanged — never blocking the render on a network GET — so the embed fills
  in on a later open), then `_extract_source_embed_iframes` pulls the allowlisted
  players (`_embed_host_allowed`) — YouTube rebuilt via `_youtube_embed_html`
  (honors the host preference), the rest sanitized in place (Bandcamp/SoundCloud
  esig/track signatures preserved verbatim). `_place_recovered_embeds` then puts
  each one **in context** rather than dumping them at the bottom: (1) replace a
  bare body link that points at the same media (so the player takes the place of
  the link the feed showed instead — matched by video id for YouTube, by the
  embed's fallback `<a href>` for Bandcamp/SoundCloud), (2) fill empty `<p></p>`
  placeholders that follow a heading (the stripped embed slots, e.g. theobelisk's
  `<h3>title</h3><p></p>`) in document order, (3) append leftovers. Mirrors the
  Reader-view recovery but for the normal entry pane.
- **Bandcamp single-track embeds** — Bandcamp's `.../tracks=<ids>/esig=<sig>/`
  player form is domain-locked: Bandcamp validates the Referer against the
  publisher's site and serves "Sorry, this track or album is not available."
  anywhere else (confirmed by headless test — the same iframe plays from the
  publisher domain but not from Lectio). `_strip_bandcamp_track_signature` drops
  the `tracks`/`esig` path segments so the embed falls back to the plain
  `album=<id>` player, which embeds on any site and streams the same pre-order/
  premiere album. Applied to feed-native and source-recovered embeds in
  `get_entry_detail`, and to both reader-view render paths.
- **Pinned entry thumbnails are capped at 1 MB.** `/api/entry-thumb` serves the stored bytes as-is, and an image too large to
  decode or an animated GIF used to be stored unchanged — up to 77 MB for a 400px list thumbnail, starving the page of bandwidth.
  `_pin_entry_thumbnail_bytes` now refuses anything still over `_ENTRY_THUMB_MAX_STORE_BYTES` after downscaling, and the list
  ignores older oversized pins (`has_pinned_entry_thumbnail(..., usable_only=True)`), falling back to `/thumb`. Oversized JPEGs
  are decoded at reduced scale with `draft()` instead of being skipped.

**Lead-image dedup matches resized variants.** `_bs4_strip_opener` falls back to `_img_variant_key` (host + folder + basename minus a `-WxH` or Future-style `-WIDTH-QUALITY` suffix), so a lead at `…-1280-80.jpg` removes a body opener at `…-1200-80.jpg` instead of showing the hero twice.

## Webtoons panels tile when they are discrete

`_inject_webtoons_episode_panels` reads each slice's `width`/`height` off the page. If every non-banner slice is at most 1.3 tall-to-wide, the episode is discrete panels (Table Top: ~800x970) and renders in the 2-across `.source-gallery` grid; banners under 0.5 span both columns. Taller slices (up to 800x1280) are one strip cut into pieces, so they stay stacked to keep the reading order. Missing dimensions also stay stacked.

Slices of exactly 800x1000 are read as four-panel composites repeating the singles before them (Table Top) in two cases: the first such run
follows exactly four singles each in an episode that opens on a banner (bonus art may follow), or a trailing run follows at least four
singles each. Every single must be at most 1.3 tall-to-wide. The singles are dropped and the banner, composites and anything after render
stacked.

## Inline webcomic panels tile too

A webcomic feed whose body already carries every panel (six images in one paragraph, or one per paragraph) never reaches
`inject_source_images`. `_tile_inline_webcomic_panels` folds a run of two or more discrete panels into the same `.source-gallery` grid,
before the lead-image opener strip so panel 1 is not pulled out as a hero above it. A panel needs declared width and height, a width of
300-1200, at most 1.3 tall-to-wide (taller slices are one strip cut up) and no float. The limit rises to 1.8 when the body has at least
three images between those ratios and no two share a height: those are separate pages, since a fixed-height slicer repeats its slice height.
Anything else ends the run and is kept verbatim, as is a run of one. A panel under 0.5 tall-to-wide (a title banner) spans both columns. Ad
images are stripped first. The separate lead is dropped only when it is one of the tiled panels.
