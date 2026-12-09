# TubeSorter

TubeSorter is a self-hosted companion app for TubeArchivist. It builds a
human-readable media library from TubeArchivist downloads by creating symlinks
without moving the original archive files.

The app includes a Flask API, an Astro/Svelte dashboard, SQLite state, first-run
admin setup, scheduled scans, maintenance tools, recovery tools, hidden-channel
management, and optional FFmpeg transcoding.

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
- Provides dashboard stats, logs, scan controls, and channel filters.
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
- Stages recovered videos and metadata into `/app/import`.
- Can transcode media to H.264/AAC with FFmpeg, keeping the original
  filename and container so TubeArchivist's index stays valid.
- Probes and remembers codecs so the Transcode page lists only files that
  still need conversion.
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

- The scheduler runs a full scan every `SCAN_INTERVAL` minutes.
- Run one application worker, as configured by the supplied Dockerfile. Job
  threads and long-lived media reader leases are intentionally process-local;
  the shared writer lock prevents cross-process tree mutations but does not
  make a multi-worker deployment supported.
- The dashboard can trigger an immediate scan.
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
- Orphan checks scan both target and hidden folders recursively.
- Recovery can stage files plus `.info.json` metadata for TubeArchivist import.
- The Transcode page lists linked videos that are not yet H.264/AAC. Run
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
  our Community Guidelines" response; generic unavailable or nonexistent text
  remains unknown. On upgrade, stored availability-v1 channel observations are
  transactionally revalidated from their preserved raw provider response and
  retain a classification-history audit entry. A channel becomes eligible for
  administrator review only after two matching explicit termination observations
  at least 24 hours apart with no successful or conflicting observation between
  them. Malformed and future-dated timestamps cannot qualify. The Availability
  page shows the exact observations that count and the earliest useful follow-up
  time; YouTube Data API corroboration remains optional. Checks do
  not rename folders or alter media; folder designation is a separate guarded
  action. A confirmed designation appends `[Terminated]` to the persisted
  channel component (for example, `Name [Recovered] [Terminated]`). The whole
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
  requires `BYPASS 24H AND TERMINATE <UCID>` as typed confirmation. Successful
  normal and override designations are written atomically to the designation
  audit table. `YOUTUBE_API_KEY` is optional
  corroboration and is never stored. Jobs continue when the browser leaves the
  page; a server restart records an active job as interrupted, after which the
  administrator can start a fresh check.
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
- An UNTRUNC candidate never replaces archive media automatically. The review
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
