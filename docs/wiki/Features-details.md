# Features — the detail behind the bullets

> Behavior detail that doesn't belong in the README's feature bullets. The README links here; add new detail here, not there.

Dates are worked out rather than trusted blindly. A publisher that ships no
date — or ships a placeholder like the Unix epoch, which importers and parsers
both like to write — no longer strands a post at "1970": Lectio falls back to the
date in the permalink (`/2019/07/06/` or `/2025-11-22/`), then a month-precision
permalink, then a date in the title, and only then to when it first saw the post.
Posts nothing can date say so instead of quietly showing their arrival time as a
publication date. You can also correct any post's date by hand, including saved
posts whose feed you've since unsubscribed from.

When a saved article's page rots, **Re-fetch from Internet Archive** pulls the
snapshot instead — and because archived copies usually still carry the byline the
publisher has since dropped, that often recovers the date as well as the text.

The Saved filter menu's **Capture failed** item lists saves whose page couldn't be fetched (dead link, block, timeout) or came back empty,
including saves from feeds you've unsubscribed from, so you can re-fetch or delete them. Timeouts, connection errors and server errors are
retried automatically by nightly maintenance (a few rows a night, at most 3 times, a week apart); after that they stay on the list.

**Save a PDF.** Paste a PDF's link into Save Article, or upload the file there (25 MB limit). Text and images are extracted into a readable
article and the original is attached. Tables, columns and page layout stay in the original; a scanned PDF shows its page images but no text. Images embedded inline in the page (usually tiny ones) are left to the original. AES-encrypted PDFs can't be read (only the original is kept), and very large or complex pages are
skipped. Unstarring an uploaded PDF deletes Lectio's only copy.

**Keep the files a post links to.** Some posts are really a wrapper around a
download — guitar-pro's tab posts link `.gp` files and PDF lyric sheets that
vanish with the article, so keeping the text without them keeps the wrong half.
Name the extensions in Feed Properties and they're captured alongside the post
when you star or tag it, served from the same offline archive. Extensions only:
there's deliberately no wildcard, and page types (`html`, `php`, …) are always
ignored — that list is what keeps this a capture of named file types rather than
a crawl of every link on the page. Files on a separate asset domain are fine,
which is the normal case.

**Folder switches reach subfolders.** Full content, page topics and full-screen images ticked on a folder (All Feeds included) apply to
every folder under it. A feed's own setting still wins.

**Images full screen.** Turn on "Open article images full screen on click" in Folder Properties, or per feed in Feed Properties → Content
(a feed's own setting wins). A click on an article image then opens it over the whole app, in Read Mode too, instead of following its link;
X, Esc or a click outside the picture closes it. It fits the width and scrolls, so a tall strip stays readable. Ctrl, Cmd and middle click
still follow the link, and so do emoji and share icons.

**Suggested tags per feed.** A feed with a stable subject rarely tags its own
posts — a guitar blog doesn't tag anything "guitar" — so filing meant typing the
same word every time. Pin tags to a feed in Feed Properties and they're offered
as chips on every post in it, ahead of the feed's own tags and never shown twice
if the publisher happens to ship the same one. They're a suggestion, not an
automatic tag; a tag rule already covers that. Picking a tag from the
autocomplete applies it straight away rather than making you confirm.

Some comic hosts publish a thumbnail where the comic should be. Tapas and
Webtoons feeds carry one image per episode — fine in the post list, wrong in the
article, since the episode itself can be fifty stacked panels. Lectio reads the
episode and shows all of them, keeping the feed's picture as the list thumbnail.

Transparent images keep their transparency and the theme paints behind them
(`--img-backdrop`, white in both themes) — black line art on a dark page was
otherwise invisible.

Scheduled refresh is watchdogged. Feeds are fetched sequentially, so one host
that accepts a connection and then goes silent can stall every feed behind it —
invisibly, since the app keeps serving. Every fetch carries a read deadline, the
scheduler loop cannot be killed by an exception, and a watchdog trips when a pass
stops *advancing* (not merely when it takes a while — a full-library pass runs for
an hour legitimately). Past a longer threshold it exits so the container restarts,
since a thread wedged in a socket read cannot be cancelled. `/healthz` reports the
stall but keeps returning 200: a reader whose refresh is stuck is still readable,
and failing the probe would take the whole app out of the reverse proxy. Tunable
via `LECTIO_FEED_READ_TIMEOUT`, `LECTIO_SCHEDULER_STALL_SECONDS` and
`LECTIO_SCHEDULER_STALL_RESTART_SECONDS` (see `.env.example`).

Pages stay light at large subscription counts: per-feed row sections (the
sidebar folder feed lists, the Settings → Feeds table, and the Stale view)
load as HTML fragments on first open instead of shipping with every page, and
the app script is a cacheable static file rather than inline JS.

**Opening a post in a new tab.** Ctrl/Cmd-click or middle-click on a post title opens the article itself in a new tab (the browser decides
foreground or background) without opening it in the reader, so the post stays unread. Settings → Account → "Mark read when opened in a new
tab" (off by default) marks it read as well. The O and B hotkeys act on the selected post, which is already open in the reader.

**Automation details.** An **auto-read age** (off by default) marks new posts read at fetch once they're older than N days, so a quiet site
that finally updates doesn't flood the unread list; set it for the instance, an account, a folder or a feed, each only able to shorten the
one above. Tag-filter rules also work on tags scraped from article pages: for a feed whose tags exist only on the page, saving the rule
turns on page-tag capture, so matching posts are filtered as they arrive rather than when opened. That capture reaches sites that block
plain fetches (Cloudflare-fronted ones) through the same fetch ladder as opening a post. Tagging a teaser-only post fetches the full page
even when the excerpt plus its "Read X on Y" footer looks long enough.

**Rule keyword box.** Wrap a keyword in slashes (`/^live (at|from)/`) for a regex; there is no regex toggle, and rules that used it were
rewritten to the slash form. In a Mark as Read rule, a keyword starting with `=`, `<` or `>` is a YouTube duration (`=2-10` minutes,
`<2:00`, `>=1h`), the same syntax as "Filter this view"; it never matches a non-video post or a video whose length isn't known yet. A
`/regex/` or duration term can't be one item of a comma list (the rule is refused), so give each its own rule.

**IsThereAnyDeal waitlist posts** render one compact line per offer (price, discount, store, voucher) instead of a column of short lines.

**Clean up YouTube playlists** (Settings → Utilities → YouTube, needs the YouTube connection). Pick playlists, nothing pre-selected, and
it removes duplicate videos, keeping the first copy. Two optional extras: remove deleted and private videos (your own private uploads
stay), plus members-only ones Lectio has already identified; and remove videos blocked in a country you give, using the country blocks
YouTube lists for each video, which can miss some rights-holder blocks. Because YouTube sometimes removes both copies when you delete
one, it checks each video afterward and re-adds one that disappeared (it lands at the end of the playlist). Each delete or re-add costs
50 of the day's YouTube API quota, so a big clean-up can stop partway; it says so and names any video it couldn't put back.

**Add to playlist** (button, auto-add rules, star-to-playlist) works only on posts from YouTube feeds and adds only that post's own video,
never other videos linked in its description. Every add is logged.

**Combining dead duplicate feeds.** When none of a duplicate group can be fetched, Combine is still offered if the addresses differ only by
scheme, `www.` or a trailing slash. Articles, stars and tags move to the feed you keep.

**Admin → Logs** opens on the last 15 minutes. Besides level and time range, a Category filter narrows to automations, maintenance, refresh
and fetch, YouTube, integrations, images, or other (untagged records such as HTTP access lines). Categories group the `[tag]` that log lines
carry, and a line can belong to more than one (a YouTube playlist automation is both).

**Reddit feeds** work through a [Redlisten](https://redlisten.com/docs) API key, because Reddit's own RSS no longer works. Put the key in
Settings → Integrations → Reddit (or Administration for everyone, or `REDLISTEN_API_KEY` in `.env`; your own key wins). Add a feed in Add
Feed as `r/name`, `u/name` or a reddit.com link; search, top and single-thread links are not supported and the dialog says so. Without a key
the feed stays empty and Feed Properties says why. New posts arrive about hourly (profile feeds daily); Refresh checks right away. The free
plan allows 1,000 requests a month: up to 10 subreddits share one request, more than that costs a second request per check and goes over the
limit. A quota or rate-limit reply pauses checks and the log warns at 80%. Settings → Integrations → Reddit shows the plan, requests used
this month (updated after each check), how many subreddits and profiles you follow, the projected monthly requests and hints; the "Check
plan and usage" button asks Redlisten directly and costs one request. Self posts show their text; a link post's title opens the linked
page, and its body links to the Reddit thread.

**OPML keeps folder refresh intervals.** An export records each folder's custom refresh interval, All Feeds included, and an import restores
it to any folder that doesn't have one of its own, so importing never replaces an interval you've already set.
