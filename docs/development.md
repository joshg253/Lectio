# Development

Day-to-day commands (`make test`, `make rebuild`, the lint hook) are in the README. The rest lives here.

- **Rebuilding the container** — `make rebuild` prunes the BuildKit cache to a ceiling (`BUILD_CACHE_MAX`, 2GB), builds, and restarts.
  Capping the cache evicts only the old tail, so recent layers still make builds fast. The target refuses to run while a `docker compose
  exec` is in flight, because recreating the container kills a session mid-write.
  The image applies Debian updates on top of the base image; `make rebuild` re-runs that layer once a week (`APT_REFRESH`).
- **Scratch cleanup** — `make test` runs `make clear-scratch` first, and the local-verification workflow does the same before launching a
  dev server. On a host where `/tmp` is a small RAM-backed tmpfs, each full suite run leaves its per-test SQLite scratch behind; once
  `/tmp` fills, pytest reports mass failures that look like real regressions rather than an out-of-space error.
  `scripts/clear_dev_scratch.py` clears only known-disposable paths (never a bare `/tmp/*` sweep) and skips both the running session and
  anything under two days old, so a concurrent session is safe. `--dry-run` shows what would go.
- **Browser tests** — `make test-browser` runs `tests/browser/`: a seeded server per test, driven by Chromium (install it once with
  `uv run playwright install chromium`). They cover behavior in `static/js/app.js` that loses data or changes read state; layout is
  checked by screenshot. `make test` skips them, and CI runs them as their own job.
- **CI** — GitHub Actions runs the suite on Python 3.15 for every pull request and push to `main`
  ([`.github/workflows/ci.yml`](../.github/workflows/ci.yml)). Dependencies install from the locked `uv.lock` (`uv sync --frozen`), and
  any `DeprecationWarning` is an error.
- **Dependency audit** — `uv audit` (OSV-backed) scans the locked dependencies for known vulnerabilities and deprecated packages. Run it
  with `make audit`; CI runs the same scan. It's a uv preview feature, so it's separate from `make test` and the CI step is informational
  (non-blocking). An advisory with no patched release is skipped with `--ignore-until-fixed` in both places; remove the flag once the fix
  is locked.
- **Snyk** — [`.github/workflows/snyk.yml`](../.github/workflows/snyk.yml) scans dependencies and code on pushes to `main` and weekly, and
  reports to the Security tab. It needs the `SNYK_TOKEN` repo secret and doesn't gate merges.
- **CodeQL, locally** — `make codeql-install` fetches the CodeQL CLI (pinned to CI's version) into gitignored `.tools/`. Don't run it
  while iterating: `make codeql-db && make codeql-fast` (~10 min; our custom queries plus the stock stack-trace rule) once, just before
  pushing a change that touches redirects or error handling. CI runs the full suite on every PR, so the full local `make codeql` (~30 min)
  is only for changes to `.github/codeql/`.
- **Change URL leftovers** — `scripts/repair_feed_url_leftovers.py` restores edits, marks and captures that URL changes before 2026-12-30
  left under the old address. Dry run by default; restart after `--apply`.
- **Backups** — `scripts/backup_databases.py` takes a consistent `VACUUM INTO` snapshot of every database; `scripts/ship_backups_to_b2.py`
  ships it to a Backblaze B2 bucket via `rclone move` and clears it locally on success. `deploy/systemd/` has the daily timer and install
  steps; see its README.

Logs: set `LECTIO_LOG_DIR` for a rotating `lectio.log` (also shown in Admin → Logs); the console gets the same stream. Both mask URL query-string secrets such as `key=` and `access_token=` (`_RedactingFormatter`), because httpx logs every request URL. Lines written before that was added may still hold a key.
