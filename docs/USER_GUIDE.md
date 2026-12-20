# TubeSorter user guide

How to use TubeSorter day to day. For installation see the
[README](../README.md#quick-start); for every setting and the technical
detail behind each feature see the [README reference](../README.md#operations).

- [What TubeSorter does](#what-tubesorter-does)
- [First run](#first-run)
- [Finding your way around](#finding-your-way-around)
- [On a phone](#on-a-phone)
- [Library](#library)
- [Health](#health)
  - [A video will not play](#a-video-will-not-play)
  - [Check one channel's files](#check-one-channels-files)
  - [A link is broken](#a-link-is-broken)
  - [A channel is gone from YouTube](#a-channel-is-gone-from-youtube)
- [Recovery](#recovery)
  - [Files TubeArchivist does not know about](#files-tubearchivist-does-not-know-about)
  - [Rebuild a channel whose names were lost](#rebuild-a-channel-whose-names-were-lost)
  - [Take names from a backup of your library](#take-names-from-a-backup-of-your-library)
  - [Show each video's original picture](#show-each-videos-original-picture)
  - [Ask YouTube for names it still has](#ask-youtube-for-names-it-still-has)
  - [Find lost names in the Wayback Machine](#find-lost-names-in-the-wayback-machine)
  - [Repair a damaged video](#repair-a-damaged-video)
  - [Salvage a damaged file](#salvage-a-damaged-file)
  - [Clean up leftovers](#clean-up-leftovers)
- [Maintenance](#maintenance)
- [Alerts](#alerts)
- [Write access to the downloads](#write-access-to-the-downloads)
- [What TubeSorter will and will not touch](#what-tubesorter-will-and-will-not-touch)

## What TubeSorter does

TubeArchivist stores downloads as `<channel ID>/<video ID>.mp4`. That is fine
for TubeArchivist and unreadable for people and media servers. TubeSorter
builds a second folder tree of **links** named by channel, date and title:

```text
target/
  Channel Name/
    2025-01-01 - Video Title/
      video.mp4  ->  the original download
```

Point Jellyfin, Plex or a file browser at `target/`. The downloads themselves
stay where TubeArchivist put them. On top of that, TubeSorter watches the
downloads for damage, notices channels that have left YouTube, and helps you
rebuild a channel when TubeArchivist's own records are gone.

## First run

1. Open TubeSorter in a browser (port `8002` by default).
2. You are sent to **First-run setup**. Create the administrator account.
3. Sign in. On the **Library** page press **Run full scan**.
4. When the scan finishes, the video list fills in and `target/` holds your
   library. After that a scan runs by itself every `SCAN_INTERVAL` minutes.

If the list stays empty, check `API_URL`, `API_TOKEN` and `HOST_SOURCE_BASE`
in your `.env` (see [Troubleshooting](../README.md#troubleshooting)).

## Finding your way around

The top bar has four areas. Each area except Library has a row of sub-tabs
under it. On a phone the four areas are in a bar along the bottom instead
(see [On a phone](#on-a-phone)).

| Area | Go here to |
|---|---|
| **Library** | See every organized video and run a scan |
| **Health** | See what is wrong: files that will not play, broken links, channels gone from YouTube |
| **Recovery** | Deal with files TubeArchivist no longer knows, rebuild channels, salvage damaged files |
| **Maintenance** | Housekeeping: repair links, channel names, hidden channels, transcoding, the activity log |

Three things work the same on every page:

- **How this works** under the page title opens a short explanation. It stays
  open or closed the way you left it.
- A row usually shows **one main button** for what that row needs next. Other
  actions are under **More**.
- Results of an action appear as a short message in the bottom corner.

Two badges can appear at the right of the top bar. Both are hidden when there
is nothing to report, and both are links:

- **Jobs** ("2 running · 1 queued · 3 finished"): channel inspections.
- **Health** ("3 will not play · 1 channel gone"): things that need attention.

The person icon at the far right shows who is signed in and holds
**Sign out**.

## On a phone

Every page works on a phone, in the phone's browser or in the Android app.

- The four areas are in a **bar along the bottom**. The bar steps aside while
  you type, so it does not sit on top of the keyboard.
- The sub-tabs under the top bar scroll sideways; the current one is always
  brought into view.
- Lists become cards, one video or channel per card.

**Keep me signed in on this device** on the sign-in page makes the sign-in
last 30 days after its last use instead of eight hours. Use it on a phone you
keep locked; **Sign out** ends it at once. The number of days is
`REMEMBER_LIFETIME_DAYS`; `0` removes the option.

### The Android app

The app opens TubeSorter full-screen, without the browser's address bar, and
remembers your server. It shows the same pages as the browser, so nothing is
missing from it and nothing has to be learned twice. It is built from the
`android` folder; [android/README.md](../android/README.md) explains how to
build and install it.

1. Open the app and type the address you use for TubeSorter in a browser,
   for example `http://192.168.1.10:8002`, then **Connect**. The app checks
   that TubeSorter answers there and tells you what is wrong if it does not:
   nothing answering, something else answering on that port, or the server
   refusing the phone because its address is not in `ALLOWED_IPS`.
2. Sign in. **Keep me signed in** is already ticked.
3. To use another server, tap the person icon and choose **Change server**.

The phone has to be able to reach the server: on the same network, or
through a VPN into it. Links to YouTube or the Wayback Machine open in the
phone's browser, and the back button goes back one page.

## Library

The list of every video TubeSorter has organized, with filters for status and
channel and a search box. The three numbers at the top are total videos,
videos whose link is in place, and videos that are missing or in error.

- **Run full scan** reads TubeArchivist's video list and creates or repairs
  links. Use it after adding channels or changing settings.
- **Activity** at the bottom opens the live log of what a scan is doing.

## Health

### A video will not play

**Health → Files** lists downloads that no longer play.

How files get onto the list:

- Once a day every file gets a quick check that it opens as a video.
- A slow background pass fully decodes files a few per hour, which finds
  damage in the middle of a file that the quick check cannot see.
- A file is marked **Will not play** only after it fails twice on the same
  bytes, or fails a full decode. Checking never changes a file.

The tiles at the top are also the filter: click **Will not play**,
**Suspect**, **Re-downloads** and so on to change what the list shows.

What you can do with a row:

| Button | What it does |
|---|---|
| **Re-download** | Asks TubeArchivist to download the video again. Needs TubeArchivist 0.5.10 or newer and an **admin** API token. |
| **Check again** | Queues a full decode of this file ahead of the routine pass. |
| **Dismiss** | Hides the row if you accept the damage. **Show dismissed** brings such rows back. |
| **Keep new file** | Appears when a re-download finished but looks shorter or lower quality than the old file. Accepts it anyway. |
| **Delete kept copy** | Deletes the copy of the damaged file that was kept during a re-download. |

What a re-download does, in order:

1. Checks the channel is still on YouTube, then the video. If either is gone,
   it stops and leaves the damaged file exactly as it is.
2. Copies the damaged file aside and verifies the copy.
3. Asks TubeArchivist to download the video again.
4. Fully decodes the new file. Only when it is clean, and not shorter or
   lower resolution than the old one, is the kept copy deleted.

**Re-download and alerts** at the bottom of the page has a switch to do this
automatically for videos whose damage was confirmed twice. It is off by
default. Try one manual re-download first.

### Check one channel's files

On **Health → Files**, pick a channel in the **Channel** box and press
**Check this channel**. Every file in that channel gets the quick check right
away and is then fully decoded, one after another, ahead of the routine pass.
A large channel of long videos can take many hours. **Stop channel check**
withdraws what has not run yet and keeps the results so far.

### A link is broken

**Health → Links** compares the library's links with the files they should
point to. The tiles are the filter: **Healthy**, **Repair available**,
**Manual review**, **Invalid / corrupt**, **Real file in link path**,
**Truly missing**.

Each entry shows the action that fits it, for example **Repair Link**; other
allowed actions are under **More**. **Preview** plays a candidate file before
you choose it. Nothing here deletes a real media file: **Remove Broken Link**
only removes a link that is already broken, and **Forget Stale Record** only
removes a database row.

### A channel is gone from YouTube

**Health → Online availability** records what YouTube answers for each
channel.

| Badge | Meaning |
|---|---|
| **Accessible** | The channel page loads. |
| **Terminated** | YouTube says it removed or terminated the channel. |
| **Deleted** | YouTube says "This channel does not exist." The channel is gone, with no reason given. |
| **Unavailable unknown** | Something else went wrong. Not proof of anything. |

TubeSorter does the waiting for you:

- When a channel reads Terminated or Deleted, the second check runs by itself
  24 hours later. Every channel is also rechecked every 7 days.
- When two matching answers lie at least 24 hours apart, the channel is
  confirmed gone. The top bar shows "1 channel gone" and an alert is sent if
  you set up a webhook.

Labelling the folder so you can see it in your library:

1. Select the channel and look at the **folder label** panel. It reads
   "Evidence threshold satisfied" once the channel is confirmed.
2. Press **Review folder rename**. A dry run shows the current and the new
   folder name, for example `Channel Name [Terminated]` or
   `Channel Name [Deleted]`, and everything inside it.
3. Type the confirmation phrase shown and press **Apply**. Only the folder of
   links is renamed. The downloads are not touched.

To have TubeSorter rename confirmed folders without asking, open **Automatic
checks and labels** at the top of the page and switch on **Rename confirmed
folders automatically**. It is off by default.

If a channel comes back, you get one "is back" alert. Select the channel and
press **Remove this label** to rename the folder back.

A channel that is confirmed gone is also skipped by Re-download, since its
videos can no longer be fetched.

## Recovery

### Files TubeArchivist does not know about

**Recovery → Unindexed** lists video files in the downloads whose video ID
TubeArchivist has no record of. Press **Run scan** to fill the list.

- **Recover** fetches the video's details from YouTube and stages the file
  with them in the import folder, for TubeArchivist to import again. If
  YouTube no longer has the video, the file moves to **Clean up → Marked
  lost** instead.
- **More → Preview** plays the file. **More → Salvage this file** opens it in
  [Salvage](#salvage-a-damaged-file).
- To bring back a whole channel, choose its channel ID in the **Source
  channel ID** box and press **Investigate channel**. That starts the flow
  described next.

### Rebuild a channel whose names were lost

Use this when TubeArchivist has lost a channel's records and you are left
with a folder named by a raw channel ID such as `UCO6gtr...`, full of files
named by video ID.

1. Open **Recovery → Rebuild channels**, choose the channel folder and press
   **Name and rebuild channel**.
2. **Step 1, Channel.** Type the channel's name. The links **Open YouTube
   channel** and **Find channel in Wayback** help you find it, and
   [Names found](#find-lost-names-in-the-wayback-machine) can offer
   the names the channel used over the years. Press **Continue to
   inspection**.
3. **Step 2, Inspect.** Press **Inspect unaccounted videos**. Every file is
   fully decoded to see whether it plays. This runs on the server; you can
   leave the page. **Recovery → Jobs** shows progress, and several channels
   wait in a queue.
4. **Step 3, Review.** Videos are sorted into **Likely usable** and **Needs
   closer review**. **Preview** a video, give it a name under **Name this
   video** if you know it, and **Approve** the ones you want. **Prepare
   likely usable** builds a plan to publish all the clean ones in one go.
5. **Step 4, Organize.** Review the plan and publish. TubeSorter creates
   `Your Channel Name [Recovered]/` in the library with a link per video.

**If the channel is already in your library.** Sometimes TubeArchivist
still knows some of a channel's videos and has lost others. Step 1 then
shows "This channel is already in your library" and asks you to choose,
because a channel has one folder:

- **Move everything under `Name [Recovered]`.** On the next scan the videos
  TubeArchivist still knows, streams included, are re-linked under the new
  folder and the old folder is emptied. Your media server will see them move.
- **Keep the existing folder and consolidate.** Nothing moves. This opens
  "Consolidate with a folder already in your library", described next.

**Consolidate with a folder already in your library.** Use this whenever
the channel already has a folder of named links, whether or not
TubeArchivist still knows any of its videos. It is in Step 1, below the
channel name.

1. Leave the folder name empty and press **Find the folder**, or type the
   folder's exact name and press **Check this folder**. Only links that
   point at one of this channel's files count; a similar name is ignored.
2. Read the summary: how many links will be brought in, how many carry a
   date and title, and which videos have no link yet.
3. Leave **Take dates and titles from the folder names** ticked to carry the
   names over. A folder called `2020-10-14_-_Some_Title` gives its video the
   date 2020-10-14 and the title "Some Title". Punctuation a folder name
   could not hold is already lost, so check the titles during review.
4. Press **Consolidate into "Folder"**, then **Yes, consolidate**.

Nothing on disk changes: no file or link is renamed, moved, deleted or
created. TubeSorter records that the links belong to the investigation.

What happens next depends on whether the folder covered every video:

- **Some videos had no link.** You continue with Step 2. Inspection, review
  and publishing apply to those videos only.
- **Every video already had a link.** There is nothing to inspect or
  publish, so the investigation opens on the list of its videos.

**Better names later.** A title taken from a folder name is a placeholder.
If [the Wayback Machine](#find-lost-names-in-the-wayback-machine) finds the
real title, **Use all N names** replaces the placeholder; a title you typed
yourself is kept. Whenever a video's title or date changes, its link in
the library is renamed to match: the link becomes
`2020-10-14 - Real Title [videoID].mp4` in the channel folder, and the old
`2020-10-14_-_Old_Title/` folder is removed if the link was all it held.

**Do these videos play?** A link only proves that the file is there. On the
list of videos, **Check N videos** decodes every linked file from start to
end, one at a time, on the server. You can leave the page; **Recovery →
Jobs** shows progress. Each video is then marked **Plays cleanly** or with
what was found, and **Check all again** repeats it. The check changes
nothing: no link, name or decision.

**Send back to TubeArchivist.** TubeArchivist's API cannot be given a
video's title or date; the only way a video YouTube no longer has can
enter it is its import folder. On the list of videos:

1. **Prepare N videos** copies each ready video into the import folder
   with a small file holding its title, date and channel, and a thumbnail
   taken from the video. Every copy is compared with the file that was
   checked, because TubeArchivist puts the imported file where the original
   is now.
2. **Start TubeArchivist's import** runs TubeArchivist's "Manual media
   files import", the same as pressing it under **Settings → Actions**
   there. It imports everything in the import folder. For each video it
   asks YouTube first and uses YouTube's details if the video is still
   online; otherwise it uses the file TubeSorter wrote.
3. At the next scan, every video TubeArchivist took leaves the
   investigation. It is linked like any other video, under
   `Channel/2020-10-14 - Title/`, and its old link is removed.

Between TubeArchivist's import and that scan, the videos are listed as
**Taken by TubeArchivist** and cannot be renamed or checked: TubeArchivist
wrote their files again, and the scan has not handed them over yet. The
panel then offers **Run a scan now**.

When every video has gone back, the investigation is empty and says so.
Its videos are on the **Library** page from then on. **Close this
investigation** removes it from Recovery and stops marking the channel as
recovered; no file or link changes.

The first time, use **Try one video first**: it sends only the smallest
ready video, so you can see one go through TubeArchivist's import before
sending the rest.

A video is ready when it has a title and a date, is an `.mp4`, and passed
"Do these videos play?". The panel says what holds the others back.
TubeArchivist's import stops at the first file it cannot read, which is
why damaged videos are not offered, and it re-encodes anything that is not
an `.mp4`. **Take the copies back out** undoes step 1 for copies
TubeArchivist has not taken yet. Until step 3 nothing in the library
changes.

This needs TubeSorter's `import` folder to be TubeArchivist's
`cache/import` folder, enough room there for the copies, and an admin API
token for step 2. If YouTube turns TubeArchivist away as a bot, its import
stops part-way; start it again later.

Either way the downloads are not touched, and File health keeps checking
the videos TubeArchivist still manages. If the old folder is left behind
with only a poster or similar in it, **Maintenance → Tasks → Find leftover
folders** lists it and can remove it.

**If TubeSorter refuses, or the numbers look wrong.** Open **What
TubeSorter sees for this channel** at the top of the investigation. It reads
four things and shows where they disagree:

- the channel's download folder: how many video files are usable, how many
  are free for an investigation, and why the rest are not;
- TubeSorter's own records for the channel;
- what TubeArchivist lists for it right now;
- every library folder that has links to this channel's files, including
  links left behind that no record accounts for.

It also says how the last scan ended, because a scan that stops early
leaves TubeSorter's records as they were, and it counts old "broken link"
notes. **Maintenance → Tasks → Check for orphaned links** notes every link whose
file it cannot find. If the storage was only away for a while the files
come back, and the notes are now removed by the next finished scan; they
never keep a file out of an investigation. Nothing is
changed by reading. **Copy report** and **Save report** give you the whole
thing, with folder paths, sample file names and the last lines of the log,
to pass to whoever is helping you.

A recovered channel can also be labelled when it leaves YouTube: the marker
is added after the first, as in `Name [Recovered] [Deleted]`. See
[A channel is gone from YouTube](#a-channel-is-gone-from-youtube).

A named video's link is called `2025-06-17 - Title [videoID].mp4`; an unnamed
one keeps the bare `videoID.mp4`. You can name videos, and rename the channel,
before or after publishing. The original downloads stay where they are.

### Take names from a backup of your library

A backup of the library folders still says which video had which date and
title, long after TubeArchivist has forgotten the video. TubeSorter does not
open the backup. It reads the backup's **listing**: a text file with one line
per entry, as `tar -tv` prints it.

1. Make the listing on the server and put it in the `name-lists` folder of
   TubeSorter's data folder. The file name must end in `.txt`:

   ```bash
   tar -tvzf library-backup.tar.gz > /path/to/data/name-lists/library-backup.txt
   ```

   For an archive that is not compressed, `tar --seek -tvf` lists it without
   reading the videos inside.
2. Open **Recovery → Rebuild channels**. **Saved names** at the bottom lists
   the file; press **Import**. It says how many names it took and what it
   skipped.
3. The channel list now shows "N names on file" beside each channel. Open
   one: Step 1 offers the channel's name from the backup, and the **Names
   found** strip offers **Use all N names**.

Lines it understands: a link such as
`Channel/2025-03-12 - Title/video.mp4 -> …/UC…/videoID.mp4`, in the current
spaced style or the older underscored one, and a real file named
`Channel/2023-10-30 Title/Title [videoID].mp4`. A name is tied to the exact
video ID, so it can only land on that video.

Only text is read. No video is copied and nothing is renamed until you
accept a name. A name taken from a folder is a placeholder: a title from the
Wayback Machine, which has the original punctuation, replaces it, and a
title you typed is never replaced. Importing the same file again changes
nothing.

### Show each video's original picture

TubeArchivist keeps every video's YouTube thumbnail as a file named by the
video ID. If you have a backup of that folder (`videos/<letter>/<id>.jpg` in
TubeArchivist's cache), copy it into the `thumbnails` folder of TubeSorter's
data folder, keeping the same layout. A picture named `<id>.jpg` directly in
`thumbnails` works too.

An investigation then shows the picture beside each video. That is often
enough to recognise a video whose title is lost. When a video is sent back
to TubeArchivist, its original picture goes with it; a video without a saved
picture gets a frame taken from the video, as before.

### Ask YouTube for names it still has

A video TubeArchivist has forgotten may still be on YouTube, public or
unlisted. In an investigation, the **Names found** strip then shows **Ask
YouTube about N videos** for the videos that have no name yet, or only a
name read from a folder.

- It asks about one video at a time and sends only the video ID.
- A video YouTube still has gets its real title and upload date as a
  suggestion; **Use all N names** applies them.
- The strip then says what YouTube answered, for example "1 found, 12
  private, 49 removed". A private or removed video is remembered and not
  asked about again. A private video has no title anyone but its owner can
  read.
- If YouTube turns the server away as a bot, the run stops and says so.
  Nothing is marked as gone; try again later.

### Find lost names in the Wayback Machine

Inside a channel investigation there is a **Names found** strip under
the step numbers. The Internet Archive keeps old copies of YouTube pages, and
those copies still list video titles next to their IDs.

1. Press **Look in Wayback**. The lookup runs in the background and takes a few
   minutes, because Wayback is slow. You can leave the page.
2. On step 1, the names the channel had over the years appear as buttons.
   Click one to use it as the channel name.
3. On step 3, each video with a suggestion shows it with **Use this name**.
4. **Use all names** on the strip fills in every video that has no name yet.

Good to know:

- Names are suggestions. Nothing is renamed until you accept. A name you
  already typed is never overwritten.
- A date is filled in only when it is known to the day. Otherwise you see a
  hint such as "around June 2025".
- A channel page lists only its newest dozen videos, so the lookup reads
  copies from different years. Older videos may still have no name to find.
- If Wayback is offline the lookup says so. Press **Look again** later; it
  continues where it stopped and does not re-read what it already has.

### Repair a damaged video

There are two ways to repair a damaged MP4, and they fix different problems.
Both live inside a channel investigation, on **Step 3, Review**: find the
video under **Needs closer review** and choose **More → Repair this video**.
Neither touches your download until you say so. Each writes a separate copy
to TubeSorter's own data folder for you to compare first.

#### Cut out the damage

Use this when the video opens and plays but breaks up, freezes or stops in
places. That is what bit rot usually does: a few small stretches of the file
are destroyed and the rest is fine.

Press **Cut out the damage**. TubeSorter plays the video through stretch by
stretch, removes the stretches FFmpeg cannot decode, and joins what is left
without re-encoding it. It needs no other video.

- The copy is shorter. The panel shows how much was kept and lists every
  removed stretch with its time in the original video.
- A video can only be cut at certain frames, so each cut removes the few
  seconds around the damage, picture and sound together.
- The picture jumps where a piece is gone, the way a film does when frames
  have been cut out.
- What was cut is not recovered. If the video is still on YouTube, a
  [re-download](#a-video-will-not-play) gives you the whole thing back and
  is the better choice.
- Damage that still plays without FFmpeg noticing cannot be found this way.
  Watch the copy before you keep it.
- If nothing is damaged, or nothing would be left, it says so and makes no
  copy.

#### Rebuild with UNTRUNC

Use this when the file will not open at all or stops early. Such a file often
has all its video and sound but has lost the index that tells a player where
everything is. The bundled UNTRUNC tool can rebuild that index by borrowing
the structure of a healthy video recorded the same way, usually another video
from the same channel. It cannot bring back parts of the file that are really
gone.

Pick a **Healthy reference** from the list (clean videos from the same
channel) and press **Run UNTRUNC privately**.

#### Compare, then keep or discard

1. Compare the result with the original: play both, and read the duration,
   size and error counts side by side. Earlier attempts stay listed under
   **Repair attempt**, so you can try both methods and compare them.
2. If the copy is better, press **Prepare source replacement**, read the dry
   run, type the confirmation and press **Replace source with candidate**.
   TubeSorter first makes and verifies a permanent backup of the original,
   then swaps the repaired file in at the same path.
3. Changed your mind? Open **More → Repair history** on the video (**Repair
   history / restore** once it is published), press **Prepare Restore
   Original**, and confirm with **Restore verified original**. That puts the
   backed-up file back the same way.

Making and comparing a repaired copy only needs read access to the downloads.
**Replacing the source and restoring the original write to the downloads
folder**, so they need [write access](#write-access-to-the-downloads).

### Salvage a damaged file

**Recovery → Salvage a file** tries to get a playable copy out of a damaged
file. The original is never changed; the result is written as a separate
file.

1. Paste the file's path (or arrive here from **More → Salvage this file**)
   and press **Inspect file**.
2. Read the diagnosis. If TubeSorter finds another copy of the same video ID,
   compare and preview it first: a complete copy beats a salvaged one.
3. Choose **Remux packets** (keeps what is readable as it is) or **Recover
   media** (re-encodes what still plays).

Salvage keeps what can still be read. It cannot recreate missing video.
Neither mode removes damage: the broken stretches stay in the copy as glitches
or frozen pictures. To take them out, use
[Cut out the damage](#cut-out-the-damage).

### Clean up leftovers

**Recovery → Clean up** shows what else the scan found:

| View | What is in it |
|---|---|
| **Only copies** | Real files sitting in the library folders whose download is gone. **Rescue** stages the file for TubeArchivist to import again. |
| **Duplicates** | Real files in the library folders that still have their download. These can be deleted. |
| **Marked lost** | Downloads whose details could no longer be fetched from YouTube. **More → Force import** stages the file with the little that is known. |
| **By channel** | One indexed channel, to remove single videos. |

Deleting here is permanent; there is no recycle bin. Files in the downloads
can only be deleted while **Destruct mode** is switched on. Try any delete on
one unimportant video first.

## Maintenance

| Sub-tab | What it is for |
|---|---|
| **Tasks** | **Repair symlinks**, **Remove empty folders**, **Check links** (counts links whose file is gone; changes nothing), and **Find leftover folders** (old channel folders with no links or media left, only stray files such as posters; each can be removed after you confirm the list of files). |
| **Channel names** | Channels that were renamed on YouTube, or that share a name. A renamed channel keeps its folder until you press **Use new name**. |
| **Hidden channels** | Channels listed here are linked under `hidden/` instead of `target/`, to keep them out of a shared library. Takes effect on the next scan. |
| **Transcode** | Converts videos that are not H.264/AAC so they play everywhere. This **replaces the download in place** and cannot be undone. |
| **Activity log** | The full live log. |

## Alerts

Set `SOURCE_HEALTH_WEBHOOK_URL` to receive alerts outside the app. The
default format works with Discord, Slack and Gotify; set
`SOURCE_HEALTH_WEBHOOK_FORMAT=ntfy` for an ntfy topic. **Send test alert**
under **Health → Files → Re-download and alerts** checks the setup.

You are told about: a video that will not play, a storage problem, the
result of a re-download, a channel confirmed gone, a labelled channel that is
back, and a folder that was labelled automatically. Alerts never contain file
paths.

## Write access to the downloads

Most of TubeSorter only reads TubeArchivist's downloads. A few actions change
them, and those need the downloads folder to be writable from inside the
container.

| Needs write access to the downloads | Works with read-only downloads |
|---|---|
| **Replace source with candidate** and **Restore verified original** (after a damage cut or an UNTRUNC repair) | Scans and the organized library |
| **Transcode** (replaces the file in place) | Health checks, previews, online availability |
| Deleting a download in Recovery with **Destruct mode** on | Cutting out damage or running UNTRUNC, and comparing the result |
| | Salvage (output is written to TubeSorter's data folder) |
| | Rebuilding a channel, Wayback names, folder labels |
| | Re-download (TubeArchivist writes the new file, not TubeSorter) |

To allow the actions in the left column:

1. **Mount the downloads read-write.** In `docker-compose.yml` the line
   `- ${HOST_SOURCE_BASE}:/app/source` must not end in `:ro`. The supplied
   file is already read-write.
2. **Let TubeSorter's user write there.** The app runs as the user and group
   set by `PUID` and `PGID`. Replacing a file needs write permission on the
   channel folder that contains it, not only on the file. The simplest
   setup is to give `PUID`/`PGID` the same values TubeArchivist's files are
   owned by.
3. **Check it.** Open **Recovery**. If any folder is not writable, a
   **Filesystem permissions** notice at the top names it; **Check again**
   re-tests after you change something.

If you would rather keep the downloads read-only for safety, leave it that
way: everything in the right column keeps working, and the actions on the
left simply fail with a permission message instead of changing anything.

## What TubeSorter will and will not touch

| Action | Downloads (TubeArchivist's files) | Library folders (links) |
|---|---|---|
| Scan, check, inspect, preview, Wayback lookup | Never changed | Links created or repaired by a scan |
| Folder label, channel rename, video name | Never changed | Folder or link renamed |
| Rebuild a channel, salvage, cutting out damage, running UNTRUNC | Never changed | New links, or a separate salvaged or repaired file |
| Replace source with candidate (damage cut or UNTRUNC) | **Replaced**, after a verified permanent backup; restoring the original undoes it | Unchanged |
| Re-download | Replaced **by TubeArchivist**, with a verified copy kept until the new file checks out | Unchanged |
| Transcode | **Replaced in place**, no undo | Unchanged |
| Delete in Recovery | **Deleted** when Destruct mode is on | Deleted |

Before any large clean-up or an upgrade, back up the `data/` folder. It
holds the database with your settings, history and sign-in.
