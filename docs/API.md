# HTTP API

## Commands

```text
python -m photo_harbor [--library DIR] serve [--port 8642] [--host 0.0.0.0] [--backup-to DIR]
python -m photo_harbor [--library DIR] panel            # the Harbor window (same as Harbor.pyw)
pythonw Harbor.pyw --startup                            # what Windows runs at sign-in
python -m photo_harbor [--library DIR] key [--new]      # print, or replace, the main key
python -m photo_harbor [--library DIR] profiles [--add NAME]   # list people and keys, or add one
python -m photo_harbor [--library DIR] import FOLDER [--profile ID]  # copy photos in from disk
python -m photo_harbor [--library DIR] backup --to DIR [--check]  # mirror, or verify by hash
python android/build.py                                              # build Harbor.apk for /android/
```

The default library is `%USERPROFILE%\Pictures\Harbor`. Errors print `Error:`, `Why:` and `Fix:` and exit 1; usage errors exit 2.

## Endpoints

| Call | Purpose |
|---|---|
| `POST /api/sync/start` | `{since, started_at}`: which photos to send |
| `POST /api/upload` | raw file body; headers `X-Name` (may be percent-encoded), optional `X-Sha256`, `X-Taken`, `X-Modified`, `X-Profile` (owner only). `{status: stored\|duplicate, answer: yes}` |
| `GET /api/has?sha256=...[&name=...&report=1]` | `{present, answer: yes\|no}` after re-hashing the PC's copy |
| `POST /api/sync/done` | JSON `{started_at}`: records a finished sync |
| `GET /api/status`, `GET /api/outline` `[?profile=]` | counts, sync state, months, coarse places, cameras and lenses with photos |
| `GET /api/android` | served APK availability, version, version code, size, SHA-256 and install page |
| `GET /api/storage` `[?profile=]` | file/byte totals, photo/video split, shared count, per-person shares and the ten largest files |
| `GET /api/backup` | owner: configured target, last attempt, copied/unchanged bytes and any error |
| `GET /api/integrity` | owner: latest full check and outstanding damage |
| `GET /api/activity` `[?limit=]` | recent events, newest first (max 500) |
| `GET /api/people`, `POST /api/login`, `POST /api/logout` | public sign-in: names; `{profile, password}` or `{key}` -> session cookie |
| `POST /api/password` | your own password: `{current, new}` (`current` only once one is set) |
| `GET /api/setup`, `POST /api/startup` | address and start-with-Windows state; owner: `{enabled}` |
| `GET /api/profiles` | owner: everyone; others: themselves (with key, folder, counts, last sync) |
| `POST /api/profiles`, `POST /api/profiles/<id>` | owner: add `{name, password?}`; `{name}` renames (and the folder), `{password}`, `{new_key: true}` |
| `GET /api/photos?offset=&limit=[&month=YYYY-MM&from=YYYY-MM-DD&to=YYYY-MM-DD&day=MM-DD&kind=photo\|video&q=name&profile=id&favorite=1&archived=1&album=ID&tag=ID&place=LAT,LON&camera=NAME&lens=NAME&format=TYPE&missing=date\|place\|camera\|lens&order=newest\|recent\|oldest\|largest\|smallest]` | gallery page; `place` rounds to one decimal; `camera`/`lens` are stored EXIF strings; archived hidden unless `archived=1`; non-owners get their own |
| `GET /api/photos/hashes?` + the same filters | every matching hash in order, up to 10,000, with a `truncated` flag |
| `GET /api/albums`, `POST /api/albums`, `POST /api/albums/<id>` | your albums with counts and covers; create `{name}`; rename `{name}`, delete `{delete: true}`, or choose `{cover: sha256}` |
| `POST /api/album-photos`, `POST /api/favorite` | `{album, sha256 \| sha256s, member}` adds/removes album photos; `{sha256 \| sha256s, favorite}` marks favorites; max 500 hashes per call |
| `POST /api/archive` | `{sha256 \| sha256s, archived: true\|false}` hides or restores your copies; at most 500 hashes per call |
| `GET /api/tags`, `POST /api/tags` | your tags with counts, or `?sha256=` with membership; create `{name}`, optionally with `{sha256 \| sha256s}` |
| `POST /api/tags/<id>`, `POST /api/photo-tags` | rename `{name}` or delete `{delete: true}` a tag; `{tag, sha256 \| sha256s, member}` marks or unmarks a tag |
| `GET /api/similar`, `POST /api/similar/scan`, `POST /api/similar/build`, `POST /api/similar/cancel` | cached perceptual-hash groups within 8 bits and index status; `{limit}` hashes up to 200; build recomputes the cache; cancel stops the current rebuild |
| `POST /api/sidecar` | `{sha256 \| sha256s, format: json\|xmp}` returns a ZIP of JSON/XMP sidecars |
| `GET /api/folders` | read-only person/year/month folder tree with counts and real paths, limited to the viewer |
| `GET /api/trash`, `POST /api/trash` | list your trash; `{sha256s}` moves your copies there |
| `POST /api/trash/<id>`, `POST /api/trash/empty` | `{restore: true}` or `{delete: true}` one entry; empty the whole tab |
| `GET /api/details/<sha256>` | file facts always; dimensions and camera/EXIF fields when Pillow can read the original |
| `POST /api/download` | `{sha256 \| sha256s}` or `{album}` prepares one stored ZIP; returns `{url, name, count, bytes}` |
| `GET /api/download/<token>` | serves the prepared ZIP once to the same person, then deletes it (15 minutes) |
| `GET /media/<sha256>`, `GET /thumb/<sha256>` | original (with byte ranges) and JPEG preview |
