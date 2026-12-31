# Changelog

## v1.10.1 — 2026-12-31

### Fixed
- Mobile layout and contrast of the controls on a dark background (1.6.2 on `main`), now together with everything since 1.6.3. Under the Stash Ember theme, outlined red buttons, breadcrumbs and help titles take the theme's colour.

## v1.10.0 — 2026-12-26

### Added
- **Pictures and videos in their own folders.** Settings → "Sort those folders into pic and video" saves an imported MEGA folder to `Holidays/pic` and `Holidays/video` instead of copying its subfolders. Off by default.

## v1.9.2 — 2026-12-26

### Fixed
- Importing again a file with a `/` in its name no longer downloads it a second time when an older version had saved it under a shortened name.

## v1.9.1 — 2026-12-26

### Fixed
- A MEGA folder or file with a `/` in its name (`Ann/Bea`) was saved as `Bea`. It is now `Ann_Bea`. Folders imported before keep their name.

## v1.9.0 — 2026-12-25

### Added
- **Parallel downloads.** The server downloads 3 files at a time by default, 1 to 5 in Settings → "Parallel downloads". The setting did nothing since downloads moved to the background worker. It also applies to an import already running. Writes to a network folder stay one at a time.

### Changed
- The worker no longer reads the whole queue file again for every file, and rewrites it once per file instead of twice. This matters with thousands of files queued.
- A file that MEGA refuses for good (blocked, deleted, access denied) is asked for once instead of three times.

### Fixed
- Files with the same name from different folders no longer share one temporary file.

## v1.8.1 — 2026-12-25

### Fixed
- **Emoji, accents and styled letters** in MEGA names were shown as strings of wrong characters: mega.py reads names as latin-1 instead of UTF-8. An existing file list is corrected in place, without reading the account again, and earlier imports are still recognised.
- New folders on disk get ordinary letters instead of styled ones, and searching for `telegram` also finds the styled spelling.

### Added
- `tools/fix_names.py`: renames the folders and files that 1.7.0 and 1.8.0 saved under garbled names.

## v1.8.0 — 2026-12-25

### Added
- **No more full reload every day.** The account's file list is read in full once, then the plugin only asks MEGA for what changed, at most every 5 minutes. A new login to the same account keeps the list. If MEGA cannot say what changed, the list is read in full again.
- **Free space check.** The import preview shows what will be downloaded and what is free. An import that does not fit is refused before it starts, and 1 GB is always kept free.
- **MEGA's transfer limit is handled.** The import waits on the server and resumes by itself, keeping what was downloaded, instead of failing file after file. "Try now" skips the wait.
- `tools/recover_overwritten.py`: downloads again the files that versions before 1.6.2 overwrote, from the queue file of that import.

## v1.7.0 — 2026-12-25

### Added
- **Imported MEGA folders keep their own folder.** Importing `Holidays` saves it to `<destination>/Holidays/`, subfolders included, instead of mixing every file in the destination. On by default: Settings → "Create a folder for each imported MEGA folder". Files selected on their own still go straight into the destination.
- Several folders at once each get their own. A different folder with the same name becomes `Holidays (2)`, and importing the same folder again goes back to its first place. The record is `.mega_import_folders.json` in the destination.

### Changed
- The scan, auto-tag, identify and tags after an import only cover the folders it wrote to.

### Fixed
- Files with the same name in the same MEGA folder: only one of them was imported.

## v1.6.4 — 2026-12-25

### Changed
- **Much faster login on large accounts.** `Mega.login()` downloaded the entire account tree just to find the trash folder, then the first folder listing downloaded it again. Login no longer touches the tree. This, and not only MEGA's anti-bot check, is what made it take minutes.
- **No more token to copy at login.** Another browser reuses the session already open on the Stash server. The token stays available under Settings → Session.
- Clearer login messages: wrong password, blocked account, too many attempts.

### Added
- **Two-factor authentication.** Accounts that use it could not log in at all. The code is asked for when MEGA requires it.

### Fixed
- `Read timed out. (read timeout=160)` on large accounts: reading the file list now waits up to 10 minutes for MEGA (`MEGA_TREE_TIMEOUT`).
- A network error while checking the stored session no longer logs you out.

## v1.6.3 — 2026-12-25

### Added
- **Stash Ember colours.** With the Ember theme active, the MEGA page and its dialogs use its orange and black. Without it they stay MEGA red.

### Fixed
- **One stable "MEGA Import" shortcut in Stash Custom Links.** The button changed name at login, so its category and pin were lost.
- **The plugin no longer restyles the rest of Stash.** Its CSS turned every primary button and progress bar of Stash red and changed the spacing of every form and dialog.
- File rows in the import preview are aligned in columns again.
- The session token was still printed to the console in two places at login.

## v1.6.2 — 2026-12-25

### Fixed
- **Files with the same name no longer overwrite each other.** Imports are flattened into one folder, so `01.jpg` from two MEGA folders, or any two names without ASCII characters (`download.mp4`), ended up as a single file on disk while every row reported success. Each file now reserves its own name when it is queued; a clash gets the MEGA handle as a suffix (`01_<handle>.jpg`), which is stable across re-runs. An unrelated file already in the destination is not overwritten either.
- **Tags, performers, studio and gallery only apply to the current import.** They were applied to everything ever imported into the destination folder. The step also waits for the scan job to end instead of a fixed 1.5 s.
- **"Exclude images / videos" flags of existing libraries survive the auto-add.** The UI rewrote Stash's library list without having read those flags, which reset them all to off.
- **The library list is never rewritten when it could not be read**, and a destination already inside a library path is no longer added a second time.
- **A paused file keeps its partial past one hour.** Orphan cleanup deleted it, so resuming restarted from zero.
- **The queue no longer hangs on a dead worker** whose PID is a zombie or was reused after a container restart (Linux).
- **"Rename from folder" works for more than one file.** The names were dropped for multi-file imports.
- **An expired MEGA session says so** and asks to log in again, instead of showing `unhandled error: ESID, ...`.
- **The background worker respects the "auto-add to library" setting** and scans only the destination, not the whole library.

### Security
- The MEGA password and session token are no longer printed to the browser console.

## v1.6.1 — 2026-06-23

### Added
- **Built-in Help page.** A collapsible Help panel is available directly inside the plugin — no need to leave Stash or open external docs. Click the ? button in the action bar to toggle it. Covers the full workflow (login → browse → import), all keyboard shortcuts, progress-bar states, the History panel, Settings (env vars, auto-pipeline, cache controls), and common troubleshooting steps (stuck downloads, authentication errors, space errors). Styled to match the plugin's dark theme with section headings in MEGA red.

## v1.6.0 — 2026-06-16

Background-queue robustness pass — fixes four issues reported from real-world prod use: vanishing filenames, off-page stalls, history that never clears, and a cancelled download that left the queue stuck so no new import could start.

### Fixed
- **Progress rows show the file name, not the whole path.** A row rendered the full MEGA path (`/Big Folder/Season 1/episode.mp4`) in a column that ellipsizes on the right — which clipped off exactly the filename. Rows now show the **basename** (with the full path on hover), so the active download is always identifiable.
- **Cancelling a download can no longer leave the queue stuck.** Cancelling a *downloading* file only set a flag the worker had to observe between chunks — if the worker was dead or wedged in a stalled socket, the flag was never consumed, the item stayed `downloading`, the live status poll reverted the UI's optimistic "cancelled" back to "downloading", and the **Import button stayed disabled forever** ("can't add new while there are others"). Now: a cancel/pause is applied **immediately and authoritatively** when the worker isn't responsive; the status self-heal **honors an outstanding cancel** instead of restarting the file; "cancel all" (`queue_clear`) actually purges a wedged `downloading` row; the UI pins the cancelled state (`cancelRequested`) so the poll can't resurrect it; and a locally-cancelled row no longer keeps Import disabled.
- **Off-page stalls recover on their own.** The download used a single 120 s socket timeout, so a half-open MEGA CDN connection could freeze one read for two minutes — no bytes, no progress, no way to cancel. Split into a **(15 s connect, 60 s read)** timeout so a *zero-progress* stall fails fast and the retry resumes from the kept partial (a slow-but-steady link is unaffected — the read timeout is per socket read, not per chunk). Smaller 256 KiB chunks make pause/cancel land sooner and keep the progress bar moving. A dead worker is still auto-respawned (and its interrupted file resumed) on the next `queue_status` poll. New env vars: `MEGA_CONNECT_TIMEOUT`, `MEGA_READ_TIMEOUT`, `MEGA_CHUNK_BYTES`.
- **Finished imports stop piling up.** The backend queue was append-only — completed items lived in `mega_queue.json` forever and were re-surfaced into the progress panel on **every** reopen (and re-folded into History). Now terminal items are **pruned** (keeping the most recent and all errors) by the worker on drain and opportunistically by `queue_status`, and **reopen surfaces only active rows** (finished ones live in History where they belong).

### Changed
- Queue item ids are now a **monotonic, persisted counter** instead of `len(queue)` — a `queue_clear` could shrink the list and make a new same-second batch reuse ids, so the UI (which merges rows by id) updated the wrong row. Eliminates that collision.
- The worker resolves each file by its **stable MEGA handle**, not by re-looking-up the path (paths can collide and the tree index is rebuilt on a TTL), so a queued file can't resolve to the wrong node or spuriously fail mid-queue.

## v1.5.3 — 2026-06-12

### Changed
- **Action bar redesign.** The "Import Selected" button no longer *turns into* a Cancel button while an import runs — it stays visible at all times. The header is now split into two logical groups: utilities on the left (Back, History, Settings, Disconnect) and the primary **Import Selected** action on the right, with a separate red **Cancel** button appearing next to it only while an import is in flight. Import is disabled (greyed) while an import is running or nothing is selected. Cancel now stops *all* active files in the queue (works whether the import was started in this tab or reattached from a previous visit).

## v1.5.2 — 2026-06-12

### Fixed
- **Re-attach to background imports on reopen.** Downloads run in a detached server-side worker that survives a closed tab, but the browser-side progress panel and History didn't reflect that on the next visit. On page load the plugin now pulls `queue_status` and: (a) shows any still-active items (pending/downloading/paused) in the progress panel — with their pause/resume/cancel controls — and (b) folds completed items into History (deduped), which a closed tab never recorded. The top "Cancel" button now also works on a reopened session (clears pending via the queue).

## v1.5.1 — 2026-06-07

### Added
- Import **History** now has a **State** column — a coloured chip showing each entry's state (Done / Failed / Paused / Cancelled / …), so paused and cancelled items are clearly distinguished rather than all looking like failures.

## v1.5.0 — 2026-06-07

Per-file download controls: pause, resume, and cancel each file in the queue.

### Added
- **Per-file Pause / Resume / Cancel.** Each file in the import has its own ⏸ / ▶ / ✕ buttons.
  - **Pause** stops that file mid-download but keeps its partial blob → **Resume** continues from the exact byte where it stopped (via the v1.4.0 resumable engine), no data lost.
  - **Cancel** stops it and discards the partial.
  - Resume also retries a failed/cancelled file.
  Implemented cooperatively: a new `queue_control` action sets a per-item flag the detached worker polls between download chunks (~every 1.5 s), so it stops cleanly at a 16-byte boundary with the partial flushed. A pending (not-yet-started) item is updated directly. New action: `queue_control {id, op}`.
- The progress panel now renders the **actual per-file queue items** (not the pre-expansion selection), each carrying its queue id + MEGA handle. `temp_progress` reports partial blobs with their `handle`, so each row's real-byte progress is matched **exactly** to its partial (no more heuristic guessing).
- The panel stays **live after the import call returns** (polls `queue_status`), so a paused row reflects state when you resume it.

## v1.4.0 — 2026-06-07

Resilient downloads: an interrupted transfer resumes from where it stopped, and the queue heals itself after a crash/restart.

### Added
- **Byte-level resumable downloads** (`_resumable_download`). mega.py can't resume an interrupted file — it restarts from zero and discards the bytes. We now decrypt the AES-CTR stream ourselves (CTR is position-independent) and keep a **deterministic partial blob per file** at `<tmp>/mega_partials/<handle>.part`. On the next attempt — retry, re-import, or queue self-heal — it **resumes from the partial via an HTTP `Range` request** (MEGA returns `206`) at the last full 16-byte block, so no downloaded data is lost. Verified byte-identical to mega.py's full output, and a seeded half-partial reproduces the exact file. Works whether the stop was clean (manual/network/throttle) or a hard kill — resume aligns down to a 16-byte boundary, so a torn tail is just re-fetched. The partial is flushed to the OS every 16 MB so a hard kill keeps (nearly) the latest bytes. This also **retires the unreliable mega.py MAC check** (and its `/tmp` rescue) — CTR decryption is correct by construction.
- **Self-healing queue.** If the worker is killed mid-import (restart / reboot / crash), any stale `downloading` item is requeued and the worker respawns automatically on the next `queue_status` poll or `enqueue` — the queue resumes on its own, and the interrupted file resumes from its partial.
- **Server-side orphan cleanup.** The worker prunes `megapy_*` temps, staging leftovers, and partial blobs older than 1 h on startup (active downloads keep a fresh mtime, so they're never touched) — cleanup happens even with the browser closed, not only when the UI polls `temp_progress`.
- New env var: `MEGA_PARTIALS_DIR` (resumable-download partial blobs).

## v1.3.0 — 2026-06-07

Big reliability + scale release: large imports can't freeze the host or stop when you close the tab, and huge accounts browse instantly. Also verified on a native Windows Stash (Python 3.11), not just Alpine Docker.

### Added
- **Background download queue (survives the browser).** Stash kills a plugin subprocess the moment the client disconnects (verified), so a synchronous download died when you closed the tab. Imports now `enqueue` files to a JSON queue processed by a **detached worker process** (Windows `DETACHED_PROCESS`/`CREATE_NEW_PROCESS_GROUP`, POSIX `start_new_session`) that Stash can't kill — downloads keep running with the tab closed. When the queue drains, the worker registers the destination as a library path and triggers a scan via Stash's GraphQL (using the plugin's `server_connection`), so imports appear without any UI. New actions: `enqueue`, `queue_status`, `queue_clear`; the JS import flow enqueues then polls status. Metadata enrichment (auto-tag / identify / generate) still runs in the browser when it's open.
- **SQLite tree index.** The account tree is ingested **once** into a local SQLite file (keyed by `sid`, 24 h TTL) instead of a flat-JSON blob re-parsed on every call. Each list/find/download answers from indexed queries touching only the needed rows. Measured on a **724k-node / 12 TB** account: per-folder navigation **6.7 s → ~85 ms (root) / ~15 ms (subfolders)**, ~80×. Recursive folder sizes/counts precomputed at ingest; search is an indexed `LIKE`; ingest serialized across processes (flock) + atomic publish (`.building` → `os.replace`). The MEGA API can't list a folder server-side, so the one-time fetch is unchanged — just paid far less often (`MEGA_TREE_TTL`, `MEGA_TREE_DB`).
- **Anti-NFS-saturation batch import.** When the destination is a network filesystem, downloads land in a **local staging dir** and are **published serialized + fsync-paced** (one cross-process writer via `fcntl.flock`, 16 MB chunks, `os.fdatasync` every 128 MB, atomic `.part` → `os.replace`). Bounds kernel dirty pages → no writeback burst → no iowait storm. Auto-detected from `/proc/mounts`; local-disk dests keep the direct fast path. POSIX-only primitives guarded so the module still runs on Windows/macOS. See [TECHNICAL.md](TECHNICAL.md) and `mega-import-batch-redesign.md`.
- **Backpressure** so parallel downloads can't outrun the publisher and fill the local disk (`MEGA_MAX_STAGED_BYTES`, default 8 GB).
- **File-level resume**: a complete file already at the destination (size matches) is skipped, so re-running an interrupted import is idempotent.
- **Retry with exponential backoff** for transient download/publish failures (`MEGA_DOWNLOAD_RETRIES`, default 3).
- **Persistent login + silent restore.** Session token stored in `localStorage` (was `sessionStorage`, wiped on tab close) and re-established server-side from the token on load — no re-prompt, no re-solving the PoW. Only prompts if the token is rejected; a fresh login replaces the token.
- New env vars (see [TECHNICAL.md](TECHNICAL.md)): `MEGA_HASHCASH_THREADS`, `MEGA_DOWNLOAD_RETRIES`, `MEGA_STAGING`, `MEGA_STAGING_DIR`, `MEGA_MAX_STAGED_BYTES`, `MEGA_PUBLISH_CHUNK`, `MEGA_PUBLISH_FSYNC_EVERY`, `MEGA_PUBLISH_BWLIMIT`, `MEGA_TREE_TTL`, `MEGA_TREE_DB`, `MEGA_SESSION_FILE`, `MEGA_QUEUE_FILE`.
- 12 new backend unit tests (staging decision, NFS detection, paced publish, SQLite index ingest/resolve/children/collect/freshness) — **66 total**.

### Changed
- **`download` uses a stall guard instead of a wall-clock timeout.** As long as bytes keep arriving, the download never times out — a multi-GB file on a slow link can take hours. It aborts only after ~3 min of *zero* new data (tunnel dropped / throttled to zero); the idle timer resets on every byte. (`_runTask` gained a `timeoutMs` override.) Backend keeps running past an abort + resume, so aborting is safe.
- **Default download concurrency 3 → 1** (safe for NFS dests; writes are serialized regardless). `MAX_CONCURRENCY` stays 5.
- **Hashcash PoW solver uses all logical CPUs** (was capped at 8) + logs solve time/threads; stderr is line-buffered so progress shows live.
- `list`/`find`/`preview` UI timeout 5 → 15 min so the one-time tree fetch+ingest can't time the UI out mid-ingest.
- Server-side state files use `tempfile.gettempdir()` instead of a hardcoded `/tmp` (works on Windows/macOS; still `/tmp` on Linux). Tree cache moved from flat JSON to SQLite.
- `cleanup_temp` also clears staged-but-unpublished orphans.

### Fixed
- **Non-ASCII paths** (emoji/accented folder names, e.g. `🔞 SiteRip`) returned "Path not found": stdin is now read as UTF-8 instead of the Windows locale codec (cp1252), which mangled the path before the DB lookup.
- **Emoji rendered as tofu boxes**: emoji-capable font stack (Segoe UI Emoji / Apple Color Emoji / Noto Color Emoji), incl. a fallback on `monospace` text. System fonts only — offline-safe, scoped to the plugin.
- **Session didn't persist on Windows/macOS**: the session file silently failed to save under a non-existent `C:\tmp`; now uses the real temp dir.
- **Disconnect button** could appear dead: `logout()` clears local state immediately and runs server cleanup in the background; the page no longer re-pops the login modal the instant you disconnect.

## v1.0.0 — 2026-05-02

First stable release. Fully reworked from the v0.x prototype line.

### Added
- Tile-grid file explorer with breadcrumbs, dark theme, double-click navigation
- Per-folder localStorage cache with stale-while-revalidate (1 h TTL)
- Server-side full-tree cache in `/tmp/.mega_files_cache.json` (1 h TTL)
- Folder import preview modal with per-file and per-extension exclusion
- Folder-name parser → suggested tags / performers / studio / title in preview
- Post-import bulk metadata application with auto-create of missing tags / performers / studios
- Optional gallery creation from imported images
- Auto-pipeline: `metadataScan` + `metadataAutoTag` + `metadataIdentify` (TPDB / StashDB) toggles
- Real-byte progress bars sourced from `/tmp/megapy_*` polling every 2 s
- Size-aware per-file download timeouts
- mega.py MAC-mismatch workaround — recovers the orphan temp file when the library's integrity check trips
- Filename slugification (UTF-8 / emoji / special-char safe)
- Default destination `~/.stash/mega_imports/`, auto-added to Stash library paths via `configureGeneral`
- Hashcash PoW solver (multithreaded SHA-256, GIL release exploited)
- Session token persistence with mega.py uint32-list master-key support
- Stash stashbox configuration helpers (TPDB + StashDB)
- Stale-response dropping in browser (no more old `list` results overwriting current view)
- Single-click select / double-click navigate / Enter to open
- Cleanup actions: server temp files + browser path cache (manual buttons in Settings)
- Settings panel grouped: Stash integration / Downloads / Browser display / Cache
- 54 backend unit tests

### Changed
- Backend rewritten from MEGAcmd subprocess wrapper → direct `mega.py` library
- GraphQL bridge moved from `runPluginTask` + `findJob` polling → synchronous `runPluginOperation`
- Default install destination moved from `<plugin_dir>/mega_imports/` → `~/.stash/mega_imports/`
- Plugin now uses `pycryptodome` instead of unmaintained `pycrypto` (mega.py's declared dep won't build on modern Python)

### Fixed
- `Job N disappeared` race that plagued v0.x
- Multiple races in concurrent download dispatch
- Folder click registering wrong target after sort/filter changes
- Path cache leaking across user logouts

### Documentation
- New [INSTALL.md](INSTALL.md) with prerequisites, ops, debugging, full roadmap
- New [TECHNICAL.md](TECHNICAL.md) with architecture, action protocol, Hashcash details
- README rewritten for v1.0.0
- Sample IPs in install scripts switched to RFC docs (no real personal data in repo or history)

---

## v0.x — historical (2024-2026)

The v0.x line was a series of iterations on a MEGAcmd-based backend. Replaced wholesale by v1.0.0:

- v0.7.0 — concurrent downloads (1-5 in flight)
- v0.6.0 — per-file progress, cancel button, history filter
- v0.5.0 — folder selection + recursive import, search, import history
- v0.4.0 — settings panel, file-type filter, 19 unit tests
- v0.3.0 — MEGAcmd backend + GraphQL bridge + metadataScan + sessionStorage
- v0.2.0 — UI cleanup + integration seams; honest progress note
- v0.1.0 — initial scaffold (UI shell with mocked data)

See git history for the full picture if you need it.
