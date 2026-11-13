# Project Structure

## Directory Tree

```text
photo-harbor/
├── .aikit/                   <- project memory: record, ledger, decisions, state machines
├── .gitignore
├── Harbor.pyw                <- double-click: the Harbor window (Start/Stop server)
├── LICENSE                   <- Aegean License 1.1 (AL-1.1): free personal use
├── LICENSES/                 <- REUSE license texts
├── REUSE.toml                <- Machine-readable SPDX metadata
├── Open Photo Browser.url    <- double-click: the gallery at http://localhost:8642
├── README.md
├── assets/
├── android/                  <- native Android client, build.py and install page source
├── COMMERCIAL.md
├── photo_harbor/
│   ├── __init__.py           <- package version
│   ├── __main__.py           <- `python -m photo_harbor` commands
│   ├── app.py                <- wires storage, APIs and the web page into routes
│   ├── atomic_file.py        <- temp + fsync + replace, and exclusive placement
│   ├── accounts.py           <- password hashes, sessions, wrong-password brake
│   ├── activity_api.py       <- read-only recent journal events
│   ├── albums.py             <- personal albums and favorites; no files move
│   ├── albums_api.py         <- albums and favorites; single or up to 500 hashes per call
│   ├── archive.py            <- per-person hidden photos; no files move
│   ├── archive_api.py        <- archive or restore a single photo or up to 500 hashes
│   ├── auth.py               <- home-network check; who is asking (key or session); sign-in
│   ├── autostart.py          <- start with Windows (per-user Run key)
│   ├── backup.py             <- mirror to a second drive, daily thread
│   ├── backup_api.py         <- owner-only backup status for the Sync tab
│   ├── body_readers.py       <- Content-Length and chunked request bodies
│   ├── catalog.py            <- index of stored originals by SHA-256; per-person views
│   ├── copies.py             <- whose folder holds which photo, and where
│   ├── config.py             <- settings file with the library key
│   ├── control_panel.py      <- the Harbor window (tkinter)
│   ├── database.py           <- SQLite file and its format version
│   ├── details.py            <- file facts and optional EXIF for the Details panel
│   ├── downloads.py          <- one-off stored ZIPs, size limits, tokens and stale cleanup
│   ├── downloads_api.py      <- prepare and serve a selection or album download
│   ├── errors.py             <- the Error/Why/Fix triad
│   ├── exif_dates.py         <- capture date from EXIF, when Pillow is installed
│   ├── folders_api.py        <- read-only person/year/month folder tree
│   ├── geo.py                <- GPS point from EXIF, when Pillow is installed
│   ├── http_server.py        <- HTTP handling, byte ranges, security headers
│   ├── importer.py           <- copy photos in from a folder on disk, skip-list of imported files
│   ├── journal.py            <- uploads, finished syncs, photos reported missing, scans
│   ├── layout.py             <- person folders, guide file, old-layout move, folder renames
│   ├── library_api.py        <- status, month outline, filtered photo list, originals, previews
│   ├── messages.py           <- Request and Reply values, JSON body reading, Range parsing
│   ├── naming.py             <- safe file names, month folders, media types
│   ├── phash.py              <- optional perceptual difference hash
│   ├── pillow_support.py     <- optional Pillow and HEIC loading in one place
│   ├── profiles.py           <- people, folder ids and keys
│   ├── profiles_api.py       <- list, add, rename and re-key people
│   ├── records.py            <- frozen value objects
│   ├── router.py             <- method + path routing
│   ├── runner.py             <- start and stop a server in the background
│   ├── scan.py               <- keeping up with File Explorer; weekly file check
│   ├── selection.py          <- bulk hash parsing and all-or-nothing validation
│   ├── setup_api.py          <- address and key for the Setup tab
│   ├── sidecar.py            <- read-only JSON/XMP sidecar ZIPs
│   ├── similar_api.py        <- read-only perceptual-hash groups and on-demand scan
│   ├── similar_builder.py    <- background cached-group rebuild
│   ├── store.py              <- hash-verified ingest, re-verification, stale upload cleanup
│   ├── sync_api.py           <- the endpoints the Shortcuts call
│   ├── tags.py               <- personal tags and their photo marks
│   ├── tags_api.py           <- list, create, rename, delete and mark tags
│   ├── thumbs.py             <- optional Pillow previews, background warmer, cache pruning
│   ├── trash.py              <- move a copy aside, restore through ingest, delete forever
│   ├── trash_api.py          <- list, move, restore, delete and empty the trash
│   └── web/                  <- gallery, icons, PWA sw.js and web/android/ (APK page)
└── tests/
    ├── __init__.py
    ├── library_fixture.py    <- a throwaway library for tests
    ├── test_activity.py      <- recent journal events and per-person visibility
    ├── test_albums.py        <- personal albums, favorites and format 5 migration
    ├── test_archive.py       <- per-person archive and format 7 migration
    ├── test_cameras.py       <- camera EXIF, camera filter and format 10 migration
    ├── test_dates.py         <- inclusive date-range narrowing
    ├── test_details.py       <- file facts and optional EXIF details
    ├── test_downloads.py     <- ZIP names, tokens and expiry
    ├── test_http.py          <- the server over a real socket
    ├── test_naming.py
    ├── test_folder_view.py   <- read-only folder tree and visibility
    ├── test_folders.py
    ├── test_hashes.py        <- Select matching across the same filters
    ├── test_lenses.py        <- lens filtering and rail counts
    ├── test_parts.py
    ├── test_places.py       <- GPS extraction, place filter and format 9 migration
    ├── test_profiles.py
    ├── test_runner.py
    ├── test_scale.py
    ├── test_search.py       <- multi-word search inside the active filters
    ├── test_sidecar.py      <- JSON/XMP sidecar ZIPs
    ├── test_similar.py      <- perceptual hashes, read-only groups and format 11 migration
    ├── test_sort.py         <- newest, oldest, largest and smallest order
    ├── test_tags.py         <- personal tags and format 8 migration
    ├── test_storage.py      <- whole-library and per-person storage totals
    ├── test_store.py
    └── test_trash.py        <- move, restore, delete and format 6 migration
```

## Library Layout

`<Person>\<YYYY>\<YYYY-MM>\<original name>` holds the originals untouched, next to `READ ME - Harbor.txt`. Libraries from earlier versions (`photos\...`) are moved into this layout file by file the first time the server starts. The hidden `.harbor\` holds `config.json`, `catalog.sqlite3` (format 13; an older catalog is upgraded in place after a copy to `catalog.sqlite3.v<N>.bak`), `incoming\`, `thumbs\` and `trash\`.
