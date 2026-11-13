# How It Works

This document describes the detailed behavior and features of Photo-Harbor.

## The Harbor Window

`Harbor.pyw` opens a window with a **Start/Stop server** button, the iPhone address, everyone's keys with **Copy key**, **Add person**, **Import folder** and an activity log. It remembers the library folder, backup drive, port, "start the server when this window opens" and "open the photo browser when the server starts" in `%USERPROFILE%\.photo-harbor\panel.json`.

## Start with Windows

Tick **Start Harbor when I sign in to Windows** in the window, or flip the switch under **Setup -> This PC** in the gallery (main key only). Harbor writes one value, `Harbor`, to `HKEY_CURRENT_USER\Software\Microsoft\Windows\CurrentVersion\Run`, which runs `pythonw.exe Harbor.pyw --startup`. No administrator rights are needed. At sign-in the window opens minimised and the server starts at once. Untick it to remove the value.

## Built for GBs

Uploads, imports, downloads and re-hashing stream in 4 MB blocks and never load a file into memory; uploads up to 16 GiB are accepted, and video seeking uses byte ranges. Re-importing a folder skips files already imported (same path, size and modification time, photo still present) without reading them. With Pillow installed, a background thread makes thumbnails for new photos first and then for every older one, so a large library scrolls without waiting, and JPEG previews decode at reduced size. At start-up, cached previews whose photo is gone are deleted, so deleting photos also reclaims their preview space. The browser sends 3 uploads at once.

## One Profile Per Person

Everyone signs in to the photo browser with their **name and password** and sees **only their own** photos; the **main** profile sees everyone's and manages people (add, rename, set a password, new Shortcut key). A person changes their own password under **Setup -> My account**, which signs out their other devices. Each person's iPhone Shortcut uses their own key. After 5 wrong passwords a device waits 5 minutes. Passwords are stored only as salted PBKDF2-SHA256 hashes. A name and password change is validated before anything moves, so a rejected request leaves the name and folder untouched.

## Plain Folders

The library is ordinary Windows folders: `D:\Harbor\Ayse\2026\2026-10\IMG_1234.HEIC`. One folder per person (named after them, renamed with them), then year, then month, then the original file. A photo two people have appears in both folders but takes space once (NTFS hard link). A `READ ME - Harbor.txt` in the library explains this in English and Turkish, and Harbor's own files sit in the hidden `.harbor` folder. **Open library folder** and each person's **More -> Open folder** in the window open them in File Explorer.

## File Explorer Integration

At start and every 6 hours Harbor looks through the person folders. A photo dropped into a person's folder joins their photos, a file moved within it keeps its place, and a deleted file leaves it. If many files vanish at once (more than 50 and over 10%), Harbor assumes the drive is unplugged and removes nothing.

## Weekly File Check

Once a week, or with **Check all files**, every file is re-read and its fingerprint compared. Damaged files are listed in the activity log, never deleted; sending the photo again (or the next sync) repairs them.

## Low Disk Warning

Under 20 GB free (or 10% of the drive) the window and the photo browser say so. An upload that meets a full drive is refused with 507 and leaves no partial file.

## Import from PC

**Import folder** in the window, `python -m photo_harbor import <folder> --profile <id>`, or **Upload -> A whole folder** in a desktop browser. Subfolders are scanned, hidden folders and non-media files skipped, the source is never changed, and re-running adds only new photos.

## iPhone Integration

Two Shortcuts built in Apple's Shortcuts app call the server. The gallery's **Setup** tab lists every action, with the server address and key ready to copy.

## Gallery Installation

On the PC, `http://localhost:8642/` is a secure context, so Chrome or Edge can install it as a standalone web app using the 192 and 512 pixel icons. A service worker caches only the page shell for an offline start; `/api`, `/media` and `/thumb` are never cached. A phone opening `http://<pc>:8642/` over plain HTTP still gets the gallery, but browsers refuse service workers and PWA installation on a non-secure origin: use the Android app, or put Harbor behind HTTPS for an installed phone app.

## Android App

A small native Android 8+ client can be installed from `http://<pc>:8642/android/`; it sends new photos and videos with the same hash-first protocol, keeps the phone's copy, can run every 6 hours on Wi-Fi, and appears in Android's share sheet for chosen photos. **Test** checks the address and key before a sync. **Setup -> Android app** shows the served APK's version, size and SHA-256, with a direct download and **Copy install link**; the app can open the gallery and shows its last background result. Android 13/14 partial or selected-photo access is handled, and a missing collection is reported instead of silently skipping it. The **APK** is served by Harbor itself with its version, size and SHA-256 from `Harbor.apk.json`; **Setup -> Android phone** links to the install page, and the app itself offers **Update Harbor** when the server carries a newer build. Build it with `python android/build.py` (JDK 17 and Android SDK 34 at build time only).

## Automatic Sync

Automations run *Harbor Sync* when the phone joins the home network and when it is plugged in. The Shortcut stops at once on any other network.

## Smart Sync

`POST /api/sync/start` returns the time of the last finished sync (minus 10 minutes of clock slack). The Shortcut asks `GET /api/has` before each upload, so photos already on the PC are only hashed, never re-sent. The sync is marked done only if every upload succeeded. A cursor left in the future by an old clock skew is ignored, so the next sync rescans once instead of waiting for the calendar.

## Verified Ingest

The phone sends the SHA-256 of each file with it. The PC streams the upload to a temporary file, hashes it, and keeps it only if the hashes match. Then it fsyncs the file and moves it into `<Person>/YYYY/YYYY-MM/` under its original name. A name clash with different bytes gets a hash suffix; identical bytes are stored once. A name another Harbor process takes at the same moment is never overwritten: the photo moves to the next free name instead. Start-up cleanup removes only upload buffers abandoned for over six hours, so an import cannot delete an upload a running server is still writing.

## Safe Deletion

*Harbor Cleanup* asks `GET /api/has` for each phone photo older than 30 days. The PC answers `yes` only after re-hashing its own copy. Only those photos are deleted, and iOS asks once to confirm. A `no` uploads the photo instead and appears under **Sync -> On the iPhone, not yet on the PC** until it arrives.

## Home Network Only

Requests from public IP addresses are refused even if a router forwards the port. Every API call needs a signed-in browser session or a profile's key in `X-Harbor-Key` (the Shortcuts). Private API answers are sent `Cache-Control: no-store`, so a shared browser cannot replay one person's data after a sign-in switch.

## Library Browser

The gallery has a sidebar of years and months with counts, a Videos filter and search by file name; on a phone the sidebar becomes a scrolling row of chips. Days are labelled in the browser's language. Click any photo for a full-screen viewer (arrow keys, swipe, download the original). <kbd>F</kbd> favorites, <kbd>I</kbd> shows details and <kbd>Esc</kbd> closes; keyboard focus stays inside the viewer and returns to the photo.

## Search

Typing filters the current album, favorites, person, month or date window instead of jumping back to the whole library. Every word must appear in the file name, so `trip beach` finds `trip-beach.jpg`; **Show everything** is the explicit reset.

## Albums and Favorites

Each person can mark photos with a heart and collect them into named albums without moving or copying a single file. Favorites and albums are private to the person who made them; the main profile sees its own, not everyone's. Open a photo and choose **Add to album**; albums appear in the sidebar with a cover (the newest photo until you pick one with **Use as cover**) and can be renamed or deleted there. Deleting an album never deletes a photo.

## Bulk Operations

Press **Select** in the gallery, tap the photos you want, then **favorite**, **unfavorite** or **Add to album** in the selection bar. **Add to album** also offers **New album**, which creates it and adds the selection; **Select loaded** takes the pages in view, **Select matching** takes every photo in the current filters (up to 10,000) and **Clear** empties the selection. Up to 500 photos go in one request.

## Details

**Details** in the viewer shows the file type, size, capture and added dates, and pixel dimensions. With Pillow installed it also reads the camera make and model, lens, exposure time, aperture, ISO and focal length. Videos show file facts only, and a file with unreadable EXIF still opens with the facts Harbor knows.

## Downloads

Select photos and press **Download**, or open an album and press **Download album**. Harbor packs the originals into one ZIP without recompressing them; the link works once, for 15 minutes, and only for the person who prepared it. A selection download takes up to 500 photos; an album can be larger. Downloads are capped at 8 GB and need that much free space plus a 1 GB reserve. A prepared archive abandoned by a crash is cleaned at a later start once it is an hour old; if one vanishes, its link answers 404. Entry names stay unique when two files differ only by case or Unicode form, which Windows and macOS treat as one name.

## Storage Overview

**Sync -> Storage** shows the file and byte total, the photo/video split, how many photos are shared (stored once but counted in each person's share), each person's share, and the ten largest files. A person sees only their own share; the main profile sees everyone.

## Date Filters

**Dates** in the gallery takes a From and To day; both ends are included, either can be left empty, and the range combines with person, album, favorites, kind and name search. **Show everything** removes it.

## On This Day

The **On this day** button shows photos taken on today's month and day in every year, newest first. It combines with the selected person, sort order and search; an empty result says so instead of showing the whole library.

## Tags

Each person can create tags and put them on one photo or a whole selection; the sidebar lists **Tags** with counts, and clicking one narrows the gallery. Tags are private to the person who made them, never move or copy a file, and disappear from the list with the photo's last copy. Open **Add tag** in the viewer to add or remove a tag, or **Add tag** in the selection bar for a batch.

## Places

When an original carries EXIF GPS, Harbor stores the point once at ingest and lists **Places** in the sidebar as coarse one-decimal coordinates with counts (for example `37.0 N, 23.7 E`). Clicking one narrows the gallery to that area; **Details** shows the exact stored point. No map tiles or network lookup are needed.

## Cameras and Lenses

When EXIF names the camera, Harbor stores the make/model and lens once. The **Cameras** and **Lenses** rails list each value with a count; clicking one narrows the gallery, and **Details** shows both. This needs Pillow, works offline, and composes with other filters.

## Virtual Day Grid

Only nearby day sections exist; placeholder heights keep the scrollbar stable. This bounds a 50,000-photo gallery while selection, favorites, viewer indices and the sentinel use the in-memory list.

## Timeline Scrubber

A scrubber above the gallery offers **Year** and **Month** selects plus **Newer** and **Older** buttons, built from the same month counts as the sidebar. It jumps to a month without loading the whole library, and the sidebar and scrubber stay in sync.

## Overview Tabs

Albums, tags and people show counts; **Activity** shows recent events; **Health** shows disk, backup, integrity, trash, formats and metadata gaps.

## Folders

The **Folders** tab mirrors the real `<Person>/<YYYY>/<YYYY-MM>` paths; click a month to open it. Owners see everyone, others themselves.

## Sidecars

Select photos and choose **Sidecars -> JSON** or **XMP** for a metadata ZIP; the viewer's **Sidecar** exports JSON. Tags, GPS, camera and lens are included; originals are never rewritten.

## Offline Map

Embedded SVG world outline with Places markers; click one to open its gallery. No tiles or network.

## Similar Review

The **Similar** tab indexes optional perceptual hashes on demand and lists connected groups whose hashes differ by at most 8 bits. **Scan library** hashes up to 10,000 photos per press; **Build groups** (started automatically after a scan) recomputes the SQLite group cache in the background while the tab polls, so opening the tab only reads cached groups instead of comparing every hash again. **Compare side by side** opens a read-only overlay; photos also open in full size and nothing is deleted. Unreadable files and videos are skipped once. It needs Pillow for the hash and never changes an original.

## Archive

Open a photo or select several and press **Archive** to hide them from the timeline. The **Archive** rail view shows only your hidden photos, with **Unarchive** to bring them back. Archiving is private to each person, never moves, copies or deletes a file, and leaves the bytes counted in Storage. Archived photos disappear from month counts, favorites, search results and **On this day** until restored.

## Sorting

**Sort** offers Newest (the default), Recently added, Oldest, Largest and Smallest. Recently added uses arrival time; the choice stacks with other filters.

## Trash

**Move to trash** from the viewer or a selection. It removes only your copy: a shared photo stays for the other person. The **Trash** tab restores it through the normal hash-verified path, or deletes it forever; **Empty trash** clears the whole tab. Trashed files sit under `.harbor/trash` and are not counted in the library or copied to the backup.

## Browser Upload

Drop files on the page or press **Upload**, from the PC or from the iPhone's photo picker when the Shortcut is not set up. Browser uploads need no hash: the PC computes it. Their date is the phone's, else the EXIF capture date (with Pillow), else the file's modified time.

## Backup

`--backup-to E:\HarborBackup` mirrors the person folders at start-up and every 24 hours. It never deletes anything in the backup. A photo shared by two people is copied twice there, because the backup drive gets plain copies. **Sync -> Backup** shows the target and the last attempt for the main profile; **Check backup** in the window, or `python -m photo_harbor backup --to DIR --check`, re-hashes every source file against its copy and reports missing, different and extra files. A missing library folder is a backup error, never an empty success.
