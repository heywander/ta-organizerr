# TubeSorter

TubeSorter is a self-hosted companion app for TubeArchivist. It builds a
human-readable media library from TubeArchivist downloads by creating symlinks
without moving the original archive files.

The app includes a Flask API, an Astro/Svelte web interface, SQLite state, first-run
admin setup, scheduled scans, maintenance tools, recovery tools, hidden-channel
management, and optional FFmpeg transcoding.

**New here?** Follow the [Quick start](#quick-start) below, then read the
[user guide](docs/USER_GUIDE.md) for how to use each page.

## Quick start

You need Docker with Compose, a running TubeArchivist, and a TubeArchivist
API token. Re-downloading damaged videos needs TubeArchivist 0.5.10 or newer
and a token that belongs to an **admin** account.

1. Get the files:

   ```bash
   git clone https://github.com/heywander/ta-organizerr.git
   ```

   ```bash
   cd ta-organizerr
   ```

2. Create your settings file:

   ```bash
   cp .env.example .env
   ```

3. Edit `.env` and set at least these three:

   ```env
   API_URL=http://your-tubearchivist-host:8457/api
   API_TOKEN=your_tubearchivist_api_token
   HOST_SOURCE_BASE=/absolute/path/to/tubearchivist/media
   ```

   `HOST_SOURCE_BASE` is the folder on the host where TubeArchivist keeps its
   downloads (the one containing the `UC...` channel folders).

4. Start it:

   ```bash
   docker compose up -d --build
   ```

   A prebuilt image is also published as
   `ghcr.io/heywander/ta-organizerr:latest`. To use it, replace `build: .`
   in `docker-compose.yml` with `image: ghcr.io/heywander/ta-organizerr:latest`
   and run `docker compose up -d`.

5. Open `http://localhost:8002`, create the administrator account, sign in,
   and press **Run full scan** on the Library page.

Your organized library appears in `./target`. Point your media server there.
The downloads themselves are never moved.

Most features only read the downloads. Three change them and need the
downloads folder to be writable by the app's user (`PUID`/`PGID`): replacing
a damaged video with a repaired copy, transcoding, and deleting a
download in Destruct mode. See
[Write access to the downloads](docs/USER_GUIDE.md#write-access-to-the-downloads).

The app only answers requests from the addresses in `ALLOWED_IPS`: by default
this machine and common home-network ranges. See
[Configuration](#configuration) if your network uses a different range or
you put it behind a reverse proxy.

## Using TubeSorter

The [user guide](docs/USER_GUIDE.md) walks through each page and the common
jobs:

- [A video will not play](docs/USER_GUIDE.md#a-video-will-not-play): find
  damaged downloads and have TubeArchivist fetch them again.
- [A channel is gone from YouTube](docs/USER_GUIDE.md#a-channel-is-gone-from-youtube):
  automatic checks, alerts, and `[Terminated]` / `[Deleted]` folder labels.
- [Rebuild a channel whose names were lost](docs/USER_GUIDE.md#rebuild-a-channel-whose-names-were-lost),
  including [finding lost names in the Wayback Machine](docs/USER_GUIDE.md#find-lost-names-in-the-wayback-machine).
- [Repair a damaged video](docs/USER_GUIDE.md#repair-a-damaged-video) by
  cutting out the damaged stretches or rebuilding it with UNTRUNC, and
  [salvage a damaged file](docs/USER_GUIDE.md#salvage-a-damaged-file).
- [On a phone](docs/USER_GUIDE.md#on-a-phone): the phone layout, staying
  signed in, and the [Android app](android/README.md).
- [Write access to the downloads](docs/USER_GUIDE.md#write-access-to-the-downloads):
  which actions need it and how to grant it.
- [What TubeSorter will and will not touch](docs/USER_GUIDE.md#what-tubesorter-will-and-will-not-touch).

The rest of this README is the reference: every setting, the folder layout,
and the technical detail behind each feature.

## Features

- Organizes videos by channel, publish date, and title.
- Creates symlinks in `/app/target` while leaving source downloads in place.
- Keeps hidden channels in `/app/hidden`.
- Gives every channel ID its own folder: two channels with the same name are
  never merged, and an upstream rename does not silently move a folder or
  un-hide a hidden channel.
- Separates livestreams under a `#streams` folder.
- Fetches metadata from the TubeArchivist API.
- Records evidence-first public availability checks for exact channel and
  locally archived video IDs without treating a generic missing response as
  proof of termination or removal.
- Lets an administrator confirm a terminated-channel designation only after a
  guarded dry run; mixed real files and symlinks keep their bytes and link text.
- Tracks linked, missing, and error rows in SQLite.
- Shows library totals, logs, scan controls, and channel filters.
- Checks and repairs broken symlinks and empty folders.
- Scans for unindexed, redundant, rescue, and lost media.
- Lets an authenticated administrator watch or listen to recovery candidates
  in the browser before deciding how to classify or recover them.
- Reconciles tracked records, organized links, source media, and unindexed
  real files on a dedicated page before declaring a broken link truly missing.
- Deep-scans damaged audio/video streams and creates separately validated,
  non-destructive salvage outputs from packets or frames FFmpeg can still read.
- Investigates one raw source-channel ID at a time, persists whole-channel
  decode results and human decisions, then publishes approved files as direct
  exact-ID links under an administrator-named `[Recovered]` channel.
- Watches source downloads for files that no longer play, alerts in the app
  and through an optional webhook, and can ask TubeArchivist to download a
  damaged video again while keeping a copy of the old file until the new one
  checks out.
- Stages recovered videos and metadata into `/app/import`.
- Can transcode media to H.264/AAC with FFmpeg, keeping the original
  filename and container so TubeArchivist's index stays valid.
- Probes and remembers codecs so **Maintenance → Transcode** lists only files that
  still need conversion.
- Works on a phone: the four areas sit in a bar along the bottom, and an
  optional Android app (`android/`) opens the same pages full-screen and
  remembers the server.
- Supports Docker and Unraid-style `PUID`/`PGID` ownership.

## Requirements

- Docker and Docker Compose
- A running TubeArchivist instance
- A TubeArchivist API token

For local development without Docker:

- Python 3.11+
- Bun, for building the Astro/Svelte UI
- FFmpeg and ffprobe, if using transcoding or Listen only recovery previews

## Configuration

Copy the example configuration, then edit it for your deployment:

```bash
cp .env.example .env
```

At minimum, set the TubeArchivist connection and the host-visible source path:

```env
API_TOKEN=your_tubearchivist_api_token
API_URL=http://your-tubearchivist-host:8457/api

# Must be the same host directory mounted at /app/source in docker-compose.yml.
HOST_SOURCE_BASE=/absolute/host/path/to/tubearchivist/downloads
```

`API_URL` must be reachable from inside the container; `localhost` normally
refers to TubeSorter itself, not the TubeArchivist host.

Common optional settings:

```env
SCAN_INTERVAL=60
ALLOWED_IPS=127.0.0.1,192.168.1.0/24,10.0.0.0/8,172.16.0.0/12

# Number of reverse proxies in front of the app (0 = none). Needed for
# ALLOWED_IPS to see real client addresses behind Nginx/Traefik/Caddy.
TRUSTED_PROXY_COUNT=0

# What a scan does when a known channel ID changes its name upstream.
# pin (default) keeps the existing folder until you apply the new name under
# Maintenance → Channel names; follow re-links under the new name automatically.
CHANNEL_RENAME_POLICY=pin

PUID=99
PGID=100

HOST=0.0.0.0
PORT=5000
HOST_PORT=8002

# Set to true only when serving over HTTPS.
SESSION_COOKIE_SECURE=false

# A sign-in ends after SESSION_LIFETIME_SECONDS (8 hours) without use. One
# made with "Keep me signed in on this device" lasts this many days instead.
# 0 removes the option from the sign-in page.
REMEMBER_LIFETIME_DAYS=30

# Optional safety/resource caps.
MAX_METADATA_PAGES=10000
MAX_CONCURRENT_TRANSCODES=1
SALVAGE_DIR=/app/data/media-salvage
MAX_CONCURRENT_SALVAGE_JOBS=1
SALVAGE_JOB_TIMEOUT_SECONDS=86400
SALVAGE_MAX_OUTPUT_BYTES=107374182400
UNTRUNC_BINARY=/usr/local/bin/untrunc
UNTRUNC_JOB_TIMEOUT_SECONDS=86400
UNTRUNC_INSPECTION_TIMEOUT_SECONDS=86400
UNTRUNC_MAX_OUTPUT_BYTES=107374182400
RECONCILIATION_PROBE_WORKERS=2
RECONCILIATION_PROBE_CACHE_MAX=4096

# Optional corroboration for public availability checks. yt-dlp remains the
# primary public probe and no account cookies are used.
YOUTUBE_API_KEY=
AVAILABILITY_PROBE_TIMEOUT_SECONDS=45
AVAILABILITY_MAX_CONCURRENT_JOBS=1
AVAILABILITY_PROBE_RETRIES=2
AVAILABILITY_PROBE_DELAY_SECONDS=6
AVAILABILITY_RETRY_BACKOFF_SECONDS=1
AVAILABILITY_VIDEO_WORKERS=3
AVAILABILITY_VIDEO_START_INTERVAL_SECONDS=1

# Source health: find downloads that no longer play. See "Source health".
SOURCE_HEALTH_ENABLED=true
SOURCE_HEALTH_QUICK_INTERVAL_HOURS=24
SOURCE_HEALTH_QUICK_RECHECK_DAYS=7
SOURCE_HEALTH_PROBE_WORKERS=2
SOURCE_HEALTH_PROBE_TIMEOUT_SECONDS=30
SOURCE_HEALTH_SETTLE_MINUTES=60
SOURCE_HEALTH_CONFIRM_MINUTES=60
SOURCE_HEALTH_OUTAGE_PERCENT=10
SOURCE_HEALTH_DEEP_PER_HOUR=4
SOURCE_HEALTH_DEEP_WINDOW=
SOURCE_HEALTH_DEEP_RECHECK_DAYS=180
SOURCE_HEALTH_AUTO_REDOWNLOAD=false
SOURCE_HEALTH_AUTO_DAILY_LIMIT=5
SOURCE_HEALTH_UNAVAILABLE_RETRY_DAYS=7
SOURCE_HEALTH_REDOWNLOAD_TIMEOUT_HOURS=12
SOURCE_HEALTH_WEBHOOK_URL=
# Wayback name lookup for recovered channels.
WAYBACK_CHANNEL_CAPTURES=12
WAYBACK_VIDEO_LOOKUP_LIMIT=200
WAYBACK_REQUEST_PAUSE_SECONDS=1.5
# Channel watch: automatic follow-up checks and alerts for channels that are
# gone from YouTube. Folder labelling stays manual unless AUTO_LABEL is on.
CHANNEL_WATCH_ENABLED=true
CHANNEL_WATCH_RECHECK_DAYS=7
CHANNEL_WATCH_AUTO_LABEL=false
CHANNEL_WATCH_AUTO_LABEL_DAILY_LIMIT=5
SOURCE_HEALTH_WEBHOOK_FORMAT=json
```

Video availability jobs first recheck the exact channel. Accessible channels
use database-backed smart selection by default; a full source-tree refresh is
an explicit UI option. With a YouTube API key, exact video IDs are checked in
batches of 50 and only absent or identity-mismatched results fall back to
yt-dlp. Without a key, at most `AVAILABILITY_VIDEO_WORKERS` detail probes run
at once and their starts are separated by
`AVAILABILITY_VIDEO_START_INTERVAL_SECONDS`. API absence alone never labels a
video removed.

For an accessible channel, explicit per-video yt-dlp results can be reviewed
and applied as reason suffixes on the immediate metadata-backed video folder
(`Private`, `Community Guidelines Removed`, `Copyright Removed`, `Policy
Removed`, `Uploader Removed`, or `Account Terminated`). The action is a typed,
actor-bound dry run; it refuses flat recovered files, nested channel layouts,
and existing destinations. It journals whole-directory renames, preserves real
files and raw symlink targets, updates database paths atomically, survives
restart recovery, and can restore a designated folder after a later Available
result. Organizer scans consult the persistent designation and retain it.

Compose reads these values from `.env`; values in the shell can override them.
Compose preserves the project's Unraid-compatible `PUID`/`PGID` default of
`99:100`; the bare image defaults to `1000:1000` when those variables are not
passed. Keep `HOST=0.0.0.0` for a port-published container. `HOST_PORT` is the
port opened on the host, while `PORT` is the port Gunicorn listens on inside
the container.

`HOST_SOURCE_BASE` is intentionally required for Compose and is used for both
the `/app/source` mount and generated symlink targets. TubeSorter rejects a
relative value at startup. A wrong absolute value can still point at the wrong
archive, so verify it before scanning. Bare-Docker/local runs temporarily retain the historical
`/mnt/user/tubearchives/bp` fallback and log a warning; set the value explicitly
instead, because that fallback will be removed in a future breaking release.

## Docker Usage

The supplied Compose file mounts `HOST_SOURCE_BASE` at `/app/source`. Edit the
remaining storage paths if you do not want project-local directories:

```yaml
services:
  tubesorter:
    build: .
    ports:
      - "${HOST_PORT:-8002}:${PORT:-5000}"
    volumes:
      - /path/to/tubesorter/target:/app/target
      - /path/to/tubesorter/hidden:/app/hidden
      - /path/to/tubesorter/data:/app/data
      - /path/to/tubearchivist/import:/app/import
```

Before starting, verify the fully resolved configuration:

```bash
docker compose config
```

This command fails when `HOST_SOURCE_BASE` is missing. Check that its resolved
value is the intended archive path, and that the resolved `PUID`/`PGID`,
listener ports, IP ranges, and secure-cookie setting are what you intended.

Then build and start the service:

```bash
docker compose up --build
```

Open `http://localhost:8002` when using the default `HOST_PORT`, or use the host
port you configured. On first launch, the app redirects to `/setup` to create
the admin account. The password hash and generated Flask secret are stored in
`/app/data/videos.db`.

## Output Layout

```text
/app/target/
  Channel Name/
    2025-01-01 - Example Title/
      video.mp4 -> /host/source/path/Channel/Example [video_id].mp4

/app/hidden/
  Hidden Channel/
    2025-01-01 - Hidden Video/
      video.mp4 -> /host/source/path/Hidden Channel/Hidden [video_id].mp4

/app/data/media-salvage/
  video_id/
    remux-job_id [video_id].mkv
    reencode-job_id [video_id].mkv

/app/target/
  The Oversphere [Recovered]/
    8jaoFHJ0SQE.mp4 -> /host/source/path/UC.../8jaoFHJ0SQE.mp4
```

Livestreams are placed below the channel folder:

```text
/app/target/
  Channel Name/
    #streams/
      2025-01-01 - Stream Title/
        video.mp4
```

Channel names that cannot be represented safely as-is receive a stable short
digest suffix. On the first successful scan after this upgrade, TubeSorter
creates and verifies the new link before retiring older generated links for the
same video ID. Real files under target/hidden are never removed by that layout
migration.

## Operations

### Where things are

The top bar has four areas. Each area except Library has a row of sub-tabs
under the top bar.

| Area | Sub-tabs |
|---|---|
| **Library** | Video list, totals, and **Run full scan** |
| **Health** | **Files** (downloads that no longer play), **Links** (broken or stray links), **Online availability** (channels and videos gone from YouTube) |
| **Recovery** | **Unindexed**, **Rebuild channels**, **Jobs**, **Clean up** (only copies, duplicates, marked lost, by channel), **Salvage a file** |
| **Maintenance** | **Tasks**, **Channel names**, **Hidden channels**, **Transcode**, **Activity log** |

Addresses from earlier versions (`/reconciliation`, `/availability`,
`/salvage`, `/transcode`, and `/?recovery=<tab>`) redirect to the new pages.


- The scheduler runs a full scan every `SCAN_INTERVAL` minutes.
- Run one application worker, as configured by the supplied Dockerfile. Job
  threads and long-lived media reader leases are intentionally process-local;
  the shared writer lock prevents cross-process tree mutations but does not
  make a multi-worker deployment supported.
- **Run full scan** on the Library page starts a scan immediately.
- Channel folders are keyed by the exact `UC...` channel ID, not by name. The
  first scan records each channel's folder. When a second channel uses a name
  that is already taken, the channel already in the library keeps `Name/` and
  the other is stored as `Name [UC...]/`. Existing libraries where two such
  channels were merged into one folder are split on the next scan: the channel
  with more linked videos keeps the plain name, and the other channel's links
  are re-created in its own folder before the old ones are removed.
- When TubeArchivist reports a new name for a known channel ID, the folder
  stays where it is and **Maintenance → Channel names** lists the channel as
  renamed upstream, together with its earlier names. **Use new name** moves it:
  the next scan re-links the videos under the new folder and retires the old
  links. A new name that already belongs to another channel becomes
  `Name [UC...]/`. Set `CHANNEL_RENAME_POLICY=follow` to do this automatically.
  Terminated and recovered channels always keep their designated folder.
- Hiding a channel binds the hidden name to the channel IDs that carry it at
  that moment. A hidden channel therefore stays hidden after a rename, and a
  different channel that later takes the same name is not hidden unless the
  name is added again.
- Duplicate scans are skipped while one is already running.
- Maintenance can remove empty folders and zero-byte invalid `video.*` files.
- **Maintenance → Tasks → Check links** counts orphaned links in both the
  target and hidden folders, recursively. It changes nothing.
- Recovery can stage files plus `.info.json` metadata for TubeArchivist import.
- **Maintenance → Transcode** lists linked videos that are not yet H.264/AAC. Run
  "Scan codecs" once to probe existing files; results are stored in the DB and
  survive rescans.
- State-changing API requests must be same-origin (checked via `Origin` /
  `Sec-Fetch-Site`), so the UI cannot be driven from another site.
- Availability checks run as durable, manually started server jobs. Channel
  checks use canonical `UC...` IDs; video checks are limited to exact IDs
  derived by the server from tracked records, recovered cases, and the selected
  source-channel directory. The server persists and returns the job before a
  potentially slow source inventory walk; inventory and probing are visible as
  separate phases. **Check shown IDs** submits the current filtered page as an
  explicit batch when a channel is too large for the 10,000-ID check-all cap.
  A returned channel/video is recorded as available.
  Explicit private, policy-removal, uploader-removal, or account-termination
  messages are kept separately from generic unavailable responses. Network,
  quota, authentication, region, bot-challenge, and rate-limit failures never
  establish termination. Channel enforcement evidence is accepted only from an
  anchored yt-dlp `youtube:tab` response for the exact, case-sensitive requested
  UCID. This includes YouTube's explicit "channel was removed because it violated
  our Community Guidelines" response. The exact response "This channel does not
  exist." is recorded as its own state, **Deleted**: the channel is gone, but
  no enforcement action is stated, so it never counts as termination. Other
  generic unavailable text remains unknown. On upgrade, stored channel
  observations are transactionally re-read from their preserved raw provider
  response (availability-v1 rows in full; later "unknown" rows only when they
  hold the exact "does not exist" message) and retain a classification-history
  audit entry. A channel becomes eligible for administrator review only after
  two matching explicit observations of the same kind (termination, or
  deletion) at least 24 hours apart with no successful, conflicting, or
  other-kind explicit observation between them. Malformed and future-dated timestamps cannot qualify. The Availability
  page shows the exact observations that count and the earliest useful follow-up
  time; YouTube Data API corroboration remains optional. Checks do
  not rename folders or alter media; folder designation is a separate guarded
  action. A confirmed designation appends `[Terminated]`, or `[Deleted]` for a
  channel that no longer exists, to the persisted channel component (for
  example, `Name [Recovered] [Terminated]`). A folder never carries both
  markers. The whole
  folder is atomically renamed when the destination is absent. An existing
  destination is consolidated only when its exact canonical channel ID is
  proven to match and every relative path is collision-free; nothing is
  overwritten. Real media bytes and symlink text remain unchanged. The action
  uses a revision-bound dry run, typed confirmation, database compare-and-swap,
  durable filesystem journals, startup recovery, and a fail-closed block while
  any prior journal remains unresolved. Administrators may explicitly bypass
  only the 24-hour separation after two distinct jobs have returned exact,
  matching availability-v2 termination responses for the current UCID. The
  override retains every filesystem safeguard, uses a separate plan token, and
  requires `BYPASS 24H AND TERMINATE <UCID>` as typed confirmation. The
  `[Deleted]` label uses `MARK DELETED <UCID>` and has no bypass: a deleted
  channel always waits the full 24 hours. Successful
  normal and override designations are written atomically to the designation
  audit table. `YOUTUBE_API_KEY` is optional
  corroboration and is never stored. Jobs continue when the browser leaves the
  page; a server restart records an active job as interrupted, after which the
  administrator can start a fresh check.
- **Channel watch** does the waiting for you. When a channel reads terminated
  or deleted, the second check runs by itself once 24 hours have passed, and
  again 12 hours later if that check came back unclear. Every channel is also
  rechecked every `CHANNEL_WATCH_RECHECK_DAYS` days (0 turns that off), one
  at a time and at most one every ten minutes; a rate-limit answer pauses all
  automatic checks for six hours. When a channel is confirmed gone (two
  matching answers a day apart) one alert is raised: a "channels gone" count
  in the top bar and, when `SOURCE_HEALTH_WEBHOOK_URL` is set, a webhook
  message. A labelled channel that answers again raises one "is back" alert.
  Channel watch runs inside the source-health worker, so it needs
  `SOURCE_HEALTH_ENABLED=true` and the scheduler.
- **Automatic labelling** is off by default. Turn it on under **Health →
  Online availability → Automatic checks and labels**, or with
  `CHANNEL_WATCH_AUTO_LABEL=true`. A confirmed channel's folder then gets
  `[Terminated]` or `[Deleted]`, whichever its evidence says, through the same
  guarded plan as a manual rename, at most
  `CHANNEL_WATCH_AUTO_LABEL_DAILY_LIMIT` a day and only when that plan has no
  blockers. A channel with no library folder yet (for example one whose name
  was lost and that has not been rebuilt) is never labelled automatically.
- **Removing a label.** A labelled channel has a **Remove this label** button.
  It builds the same kind of dry run, asks for `REMOVE LABEL <UCID>`, and
  renames the folder back, keeping any `[Recovered]` marker. A label an
  administrator removed is not put back automatically.
- Advanced Recovery can preview an allowed archive file without changing it.
  Preview requests are authenticated, confined to configured media roots, and
  streamed with byte-range support. Watching the original still depends on the
  browser's container and codec support. **Listen only** provides a compatibility
  fallback by converting the first audio track to a non-seekable MP3 stream with
  FFmpeg; one compatibility stream can run at a time.
- **Recovery → Rebuild channels** lists the raw `UC...` channel folders directly
  from the configured source downloads. It works without TubeArchivist metadata
  or a working TubeArchivist API, including after metadata loss. Choose a channel
  folder, enter a name, inspect its videos, and review the final publication plan.
  The server creates `<name> [Recovered]/` with direct links named by their exact
  video IDs and original suffixes; original downloads remain in place. Files with
  existing library ownership are excluded, and saved investigations can be resumed.
  The channel naming step links to the exact channel on YouTube and to its Wayback
  capture history. Each video review also links to that video's archived watch
  page. When captures exist they may help identify lost names or titles; copy a
  channel name into the form to use it. These are optional browser lookups.
- A channel can have files TubeArchivist no longer knows while it still knows
  others, which already have a library folder. A channel has exactly one
  registered folder, so starting an investigation for such a channel asks
  first: move everything under the new `[Recovered]` folder (the next scan
  re-links the known videos and streams there and retires the old links), or
  keep the existing folder by pairing with it. The server refuses to create
  the investigation until one is chosen; nothing is re-registered silently.
- **Maintenance → Tasks → Find leftover folders** lists top-level library
  folders whose whole tree holds no symlink and no media file and that no
  channel is registered to: what a scan leaves behind when a channel's links
  moved but a media server's poster or metadata file stayed. Removing one
  re-checks the folder under the library lock and deletes only those stray
  files.
- **Names from Wayback.** A channel investigation can look up lost names in
  the Internet Archive. **Look up names** runs in the background: it asks
  Wayback which copies of the channel's page exist, under its channel-ID
  address and under each `@name` address those pages give for it, reads up
  to `WAYBACK_CHANNEL_CAPTURES` copies per address, spread across the years,
  for video IDs, titles and ages, and then
  looks for an archived page of each video in the download folder that still
  has no name or no exact date (up to `WAYBACK_VIDEO_LOOKUP_LIMIT` per run;
  run it again to continue). Results and the list of copies already read are
  stored, so looking again only fetches what is left or what failed. What it finds are suggestions: each video shows **Use this name**,
  and **Use all names** fills in every video that has none, through the same
  path as typing the name in. A name already entered is never overwritten. A
  date is filled in only when it is known to the day; rougher ages
  ("3 months ago") are shown as a hint. The names the channel itself had
  over the years are offered when naming the recovered channel. Only
  `web.archive.org` and `archive.org` are contacted, with nothing but the
  channel ID, its `@name` and video IDs. A name is only ever attached to the
  exact video ID it was listed under, so a video from another channel that
  happens to appear on an archived page never matches one of your files, and
  a page reached through an `@name` is used only when it states this
  channel's ID. Wayback is slow and sometimes offline; a failed
  lookup can simply be started again. A channel page lists only its newest
  videos, so older videos often have no name to find.
- A recovered video can be given a title, an optional publication date, and the
  URL the name came from under **Name this video**, before or after it is
  published. The link is then named `[<date> - ]<title> [<video ID>]<suffix>`
  instead of the bare ID; the exact ID always stays in the name, and clearing
  the title returns the link to `<video ID><suffix>`. Renaming a published link
  creates the new name, switches the database to it, and then removes the old
  name, so nothing ever points at a missing link. Legacy links adopted from an
  existing nested folder keep their path and only record the title.
- A recovered channel can be renamed after publication from **Rename this
  channel** on its published-links page. The folder is renamed in place inside
  its current root, with every link and any other file it contains, and all
  database paths follow in one transaction. A crash between the two steps is
  completed on the next start. Neither rename touches the source downloads.
- Channel inspections are durable server jobs and run **one channel at a
  time**. Starting an inspection while another is running adds it to a queue
  in the order requested. **Recovery → Jobs** lists every investigation with
  its running progress or queue position, lets you move a waiting channel up,
  down, or to the front, remove it from the queue, stop the running one, and
  reopen any investigation. Closing the window never stops a job. After a
  restart, waiting jobs keep their place and resume on their own; only the
  inspection that was actually running is marked interrupted, and reopening
  it continues with the videos that were not finished. Link publication is
  short and is not queued.
- A jobs indicator in the top bar of every page shows how many inspections are
  running and queued, and how many have finished since you last opened
  **Recovery → Jobs**. That "finished" count is remembered per browser.
- **Health** lists source downloads that no longer play; see
  [Source health](#source-health) below.
- From **Recovery → Unindexed**, choose one exact raw `UC...` channel ID and
  open **Investigate channel** to create or resume a durable review. **Inspect
  all videos** applies the same strict Media Salvage diagnosis to each real,
  non-empty exact-ID source file. Results are separated into **Likely usable**
  and **Needs closer review**; this is triage, not proof that historical visual
  or audible distortion is absent. Set an optional expected full duration when
  a file appears clean but may contain only the first part of a longer video;
  changing that baseline clears the old diagnosis and approval until the file
  is inspected again. Preview or listen, then approve one physical candidate
  per exact video ID. The final dry run creates only direct symlinks
  named `<video-id><original-suffix>` beneath the chosen `<name> [Recovered]`
  folder. It does not move, rename, copy, hardlink, transcode, or delete the
  investigated source. Held and inconclusive items stay in durable case history
  for later review, while successfully linked sources leave Unindexed. Saved
  investigations remain selectable even after all their videos leave Unindexed.
  Their **Published / link health** view can recreate an absent managed symlink
  only from that item's original checksum-bound source; it never replaces a
  real file, a wrong symlink, an unsafe path, or a mismatched database owner.
- **Pair an existing Target channel folder** covers archives that already have
  human-readable video directories and `video.mp4` symlinks but no usable
  TubeArchivist metadata. Enter the exact top-level Target folder name or let
  the server suggest folders proven by exact symlink targets. Its dry run
  separates unique exact links, already-tracked links, source-only videos,
  duplicate matches, broken or foreign links, real media, and unrelated files.
  Applying the plan records only unique exact-ID ownership and creates the
  recovered case for still-unowned source videos; it performs zero filesystem
  changes. Existing nested link paths remain valid, while source-only videos
  stay available for inspection and later machine-name symlink publication.
- Link Reconciliation classifies healthy links, exact-ID repairs, ambiguous
  matches, invalid media, real files where links were expected, and truly
  missing entries. Repair is limited to one case-sensitive exact video-ID match;
  similar titles and filenames are never used for automatic repair. Candidates
  are checked as non-empty regular media files with `ffprobe` and can be watched
  or heard before a decision. Inventory scans run as one background job and the
  page reports its current phase instead of holding one request open. Resolving
  links receive a confined, non-empty, exact-ID structural check; full stream
  probing is reserved for files that can affect recovery or adoption. Candidate
  probes use a bounded worker pool and a fingerprint cache. The defaults are two
  workers and 4,096 cached fingerprints; keep the worker count low on network
  storage.
- Media Salvage first hashes and fully decodes each playable audio/video stream
  (up to the configured safety limit) instead of treating a successful metadata
  probe as proof that the whole file is
  readable. An optional known duration helps identify files whose container
  advertises ten minutes but whose decodable content ends after four. An exact,
  case-sensitive video-ID candidate can be inspected beside the source, but it
  is never automatically mixed into or substituted for the damaged file.
  **Remux surviving packets** copies readable packets into a fresh Matroska
  container. **Recover decodable media** re-encodes readable video and audio.
  Both write a new file under `SALVAGE_DIR` and keep the original read-only.
  They require the source SHA-256 from the completed diagnosis before starting
  and publish the result only after another complete decode succeeds. The bracketed
  ID in each output filename keeps it discoverable by exact-ID scans. Missing bytes
  cannot be recreated; a normal MP4 whose `moov` sample table is gone may not be
  recoverable with FFmpeg alone. The recorded SHA-256 is a baseline for future
  comparisons, not proof of historical bit rot without an older known-good hash.
  Entry-name and resolved-target IDs must agree when both are present; conflicting
  IDs are rejected. While a salvage or transcode job is active, its source,
  requested link, and generated output inode are reserved so in-app delete,
  import, link-repair, and library-move actions cannot invalidate the job.
- Recovered Channel Review also offers guarded **UNTRUNC reference repair** for
  completed Needs-Review MP4/MOV/M4V/3GP items. References are limited to
  completed clear/minimal files in the same recovered-channel case and ranked
  by container and stream structure; the administrator still chooses one. A
  reference supplies MP4-family container and track structure only—it cannot
  recreate media bytes that are genuinely gone. Jobs run one at a time, survive
  page navigation, and persist reports, bounded logs, hashes, and candidates at
  `/app/data/media-salvage/reference-repairs/<repair-id>/`. Interrupted work is
  marked safely after restart and can be retried.
- The same panel offers **Cut out the damage**, which needs no reference.
  FFprobe lists the video's keyframes; each stretch between keyframes is
  decoded on its own, and a stretch that reports a decoding error, or that
  FFmpeg had to conceal, is dropped together with its audio. The surviving
  stretches are stream-copied into a candidate of the same container, so
  nothing is re-encoded and the candidate is shorter than its source. The
  report lists every removed range. A file with no isolable damage, or with
  nothing left, produces an error and no candidate. Corruption that decodes
  without any complaint from FFmpeg is not detected.
  A cut runs under the same time, output-size and free-space limits as an
  UNTRUNC job (`UNTRUNC_JOB_TIMEOUT_SECONDS`, `UNTRUNC_MAX_OUTPUT_BYTES`).
- Before and after reports count damage FFmpeg concealed as well as the errors
  it reported, so **Decode: Clean** means neither was seen.
- A candidate never replaces archive media automatically. The review
  panel keeps attempt history and provides paired video/audio playback plus
  stream, duration, decode, size, seekability, error, and SHA-256 evidence.
  Adoption requires a checksum-bound dry run, an expiring single-use token, and
  exact typed confirmation. The server first creates and verifies a permanent
  original backup, stages the candidate beside the source, revalidates pinned
  descriptors and hashes, then atomically replaces only the `/app/source` entry
  at its existing pathname. `/app/target` files and symlinks are not changed.
  **Restore Original** uses the same guarded process and verified backup.
- UNTRUNC, FFmpeg, and FFprobe are native parsers processing potentially corrupt
  administrator-selected media with the app's container identity. Child
  processes receive required media descriptors and a minimal environment, with
  timeout, disk, output, and log limits, but this is not a separate network or
  privilege sandbox. Keep the workflow on a trusted host. The image includes
  the pinned UNTRUNC revision's license and source archive under
  `/usr/share/doc/untrunc/`.
- Transcoding replaces the resolved source media file in place after FFmpeg
  completes successfully. It is limited to MP4, Matroska (`.mkv`), and MOV
  containers. It maps every input stream, copies metadata/chapters and
  thumbnails, converts all audio to AAC, and converts the single primary video
  stream to H.264. Ambiguous multi-primary-video inputs and probe failures are
  rejected without replacing the source. Back up irreplaceable media before
  using it.

### Source health

TubeSorter checks the files TubeArchivist downloaded and tells you when one no
longer plays. Checking only reads; it never changes a source file.

**How files are checked**

- A **quick sweep** runs every `SOURCE_HEALTH_QUICK_INTERVAL_HOURS`. It reads
  each file's container structure, which takes about a second per file, and
  skips files that have not changed since they were last checked within
  `SOURCE_HEALTH_QUICK_RECHECK_DAYS`. Files touched in the last
  `SOURCE_HEALTH_SETTLE_MINUTES` are left alone because TubeArchivist may
  still be writing them.
- A **full decode** works through the library in the background, at most
  `SOURCE_HEALTH_DEEP_PER_HOUR` files an hour and one at a time. It waits for
  salvage jobs, channel inspections, transcodes, and repairs, and is cancelled
  the moment you start a salvage job yourself. Set
  `SOURCE_HEALTH_DEEP_WINDOW=01:00-07:00` to keep it to a nightly window, or
  `SOURCE_HEALTH_DEEP_PER_HOUR=0` to turn the routine pass off. Each file is
  decoded again after `SOURCE_HEALTH_DEEP_RECHECK_DAYS`.
- A file is **suspect** after one failed check and marked **will not play**
  only after a second failure at least `SOURCE_HEALTH_CONFIRM_MINUTES` later
  on the same bytes, or after a full decode finds serious damage. Read errors
  and timeouts never mark a file.
- If the source folder is missing or empty, fewer than half the known files
  are visible, or more than `SOURCE_HEALTH_OUTAGE_PERCENT` of the files
  checked in one sweep fail, TubeSorter reports one **source storage problem**
  and marks nothing. This keeps a missing disk from flagging the whole library.
- Files that belong to a recovered-channel investigation are not included;
  they have their own inspection. Videos TubeArchivist still manages in the
  same channel folder are checked like any other.

**Checking one channel**

Pick a channel under **Health → Files** to list only its videos, then press **Check
this channel**. Every file in that channel's folder gets a quick check straight
away, and each one that opens is queued for a full decode ahead of the routine
pass. These decodes run back to back, one at a time, and ignore
`SOURCE_HEALTH_DEEP_PER_HOUR` and `SOURCE_HEALTH_DEEP_WINDOW`; they still wait
for salvage jobs, inspections, transcodes, and repairs. A large channel can take
many hours. The page shows how many full checks are left, and **Stop channel
check** withdraws the ones that have not run while keeping the results so far.
A single video's **Check again** and any suspect file go ahead of a channel
check. A channel check covers the files in the folder at that moment, apart
from files touched in the last `SOURCE_HEALTH_SETTLE_MINUTES`.

**Alerts**

- The **Health** page lists every flagged video with the finding, and a badge
  in the top bar of every page shows how many need attention.
- Set `SOURCE_HEALTH_WEBHOOK_URL` to also receive alerts elsewhere. The default
  `json` format posts `title`, `message`, `content`, and `text` fields, which
  Discord, Slack, and Gotify webhooks accept. Use
  `SOURCE_HEALTH_WEBHOOK_FORMAT=ntfy` for an ntfy topic URL. Alerts are sent
  for newly damaged videos, storage problems, and re-download results. Several
  at once are combined into one message. Messages never contain file paths,
  and the URL is never logged or shown in the app. **Send test alert** on the
  Health page checks the setup.

**Re-downloading through TubeArchivist**

Needs TubeArchivist 0.5.10 or newer and an admin `API_TOKEN`. Older versions
get alerts only. **Re-download** on a flagged video does this, one video at a
time:

1. Checks with yt-dlp that the channel is still on YouTube, then that the
   video is. A channel answer is reused for a day (a week when the channel is
   gone), so many damaged videos in one channel cost one channel lookup, and a
   channel labelled terminated or deleted under **Health → Online
   availability** is never looked up. If the channel is gone, or the video is private, removed, or
   otherwise gone, nothing else happens and the damaged file is left exactly
   as it is. Such videos are tagged "Channel gone from YouTube" in the list.
2. Copies the damaged file to
   `SALVAGE_DIR/source-redownloads/<attempt>/` and verifies the copy by
   checksum. No free space for the copy means no re-download.
3. Asks TubeArchivist to download the video again with its own re-download
   option. TubeArchivist writes the new file over the old one at the same
   path, and only after its download succeeded, so library links stay valid.
4. Waits for TubeArchivist to finish, then fully decodes the new file.
5. Deletes the kept copy only when the new file decodes cleanly, is not
   shorter than the original, and is not lower resolution. Otherwise the
   attempt is **held for review** with the copy kept: choose **Keep new file**
   to accept it. A kept copy is never restored automatically; copy it back by
   hand if you want the old file.

A failed download leaves the old file untouched and keeps the copy, which the
next attempt reuses. Attempts survive a restart. TubeSorter never deletes a
video from TubeArchivist.

**Automatic re-download** is off by default. Turn it on under **Health → Files → Re-download and alerts**
or with `SOURCE_HEALTH_AUTO_REDOWNLOAD=true`. It only acts on videos whose
damage was confirmed twice, sends at most `SOURCE_HEALTH_AUTO_DAILY_LIMIT`
requests a day, skips dismissed videos, and waits
`SOURCE_HEALTH_UNAVAILABLE_RETRY_DAYS` before trying a video again after any
attempt. Run one manual re-download against your own TubeArchivist before
turning it on.

With `DISABLE_SCHEDULER=true` the automatic sweeps and background decodes are
off, but a re-download you start by hand still runs.

### Destructive operations

Normal organization creates and moves symlinks; it does not move the source
archive. Recovery may hardlink or copy media into `/app/import`.
When a hardlink is possible, the staged import and archive share an inode until
the importer removes or moves its entry. In-place content writes, `chmod`, or
`chown` through either path affect both names during that window; use separate
filesystems if you require copy isolation. The entrypoint never recursively
changes ownership in the shared import tree.

Every delete action permanently removes the selected filesystem entry. Destruct
mode goes further: for each selected entry, it attempts to resolve and delete the
matched source archive file before removing the target entry. There is no recycle
bin and the filesystem and SQLite changes are not one atomic transaction, so a
partially successful batch is possible. Confirm the displayed paths, review the
returned per-item errors, keep a current backup, and test with one disposable
video before running a large batch.

Recovered-channel case sources and their managed links are excluded from the
generic import, transcode, delete/destruct, and reconciliation mutation paths.
Those guards also compare canonical entries and source identities so a spelling
alias cannot bypass them. Organization revalidates the saved fingerprint and
SHA-256 immediately before publishing, never overwrites an existing target, and
uses no-follow directory descriptors so a raced Target or channel-folder swap
cannot redirect publication. It logs each decision, job, failure, repair, and
successful link in SQLite.

Link Reconciliation has narrower guarded actions. **Remove Broken Link** accepts
only a currently broken symlink with one exact database owner, removes that link
and row, and refuses a real file. **Forget Stale Record** changes SQLite only.
**Adopt Existing Real File** records the existing file in place; it does not move
or remove the media. Every reconciliation mutation checks the current inventory
token and revalidates paths and media at action time. Successful mutations write
an audit log entry and trigger an immediate inventory refresh.

The maintenance repair removes only zero-byte invalid `video.*` files, but it is
still wise to stop the service and snapshot `/app/data` before upgrades or bulk
maintenance. The SQLite database contains the admin password hash, Flask signing
secret, hidden channel list, and scan state, so protect backups accordingly.

## Development and Verification

Create a virtual environment and install the backend dependencies:

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
```

Run the backend tests:

```bash
python -m unittest discover -s tests -v
```

Backend syntax check:

```bash
python3 -m compileall -q ta_organizerr
```

Frontend build:

```bash
cd ui
bun install --frozen-lockfile
bun run build
```

Android app (needs a JDK and the Android SDK; see
[android/README.md](android/README.md)):

```bash
cd android
./gradlew testDebugUnitTest lintDebug assembleRelease
```

Docker build:

```bash
docker build -t tubesorter .
```

Production-style configuration and startup smoke check:

```bash
docker compose config
docker compose up -d --build
docker compose ps
curl --fail http://127.0.0.1:8002/api/auth/setup-status
```

Use your configured host port instead of `8002` when you override `HOST_PORT`.

The publish workflow runs the backend unit tests before it builds and pushes an
image. A failed test prevents publication.

## Troubleshooting

- If scans link no files, confirm the video IDs in filenames match
  TubeArchivist metadata.
- If `docker compose config` reports that `HOST_SOURCE_BASE` is required, copy
  `.env.example` to `.env` and set it to the source mount's absolute host path.
- If symlinks look broken inside the container but work on the host, verify
  `HOST_SOURCE_BASE` and `/app/source` point at the same archive tree.
- If the container is unhealthy after changing `ALLOWED_IPS`, retain
  `127.0.0.1`; the container healthcheck connects over loopback.
- If every request is denied behind a reverse proxy, set
  `TRUSTED_PROXY_COUNT=1` so the real client IP is used for `ALLOWED_IPS`.
- If login works over HTTP but not through HTTPS, set
  `SESSION_COOKIE_SECURE=true` only behind a TLS-terminating proxy.
- If the UI lacks icons or fonts, check the browser console for CSP violations.
- If transcoding fails, confirm FFmpeg can read the translated source path and
  the source volume is writable.
- If Media Salvage reports `moov atom not found`, look for a complete exact-ID
  copy before attempting further work. If a salvage result is shorter than the
  expected duration, preview it before adopting it; the missing tail was not
  reconstructed.
