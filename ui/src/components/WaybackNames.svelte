<script lang="ts">
    import { createEventDispatcher, onDestroy, onMount } from "svelte";
    import { notify } from "../lib/notify";
    import HelpNote from "./ui/HelpNote.svelte";

    // Names from the Wayback Machine for one channel: start the lookup, show
    // its progress, and hand what it found to the investigation around it.

    export let channelId: string;
    /** Set once the investigation exists; needed to accept names for videos. */
    export let caseId = "";
    /** Changes when a video is named, so the count of ready names is re-read. */
    export let refreshKey: unknown = null;
    /** Offer the channel names found (only useful while the name can be typed). */
    export let offerChannelNames = false;
    export let disabled = false;

    type Suggestion = {
        video_id: string;
        title: string;
        published: string | null;
        published_hint: string | null;
        published_precision: string | null;
        source_url: string | null;
        kind: string | null;
        source_label?: string | null;
    };
    type Lookup = {
        status: string;
        active: boolean;
        phase: string | null;
        current: number;
        total: number;
        message: string | null;
        error: string | null;
        completed_at: string | null;
        ready_for_case: number;
        channel_names: { name: string; first_seen: string; last_seen: string; source_url: string | null }[];
        videos: Record<string, Suggestion>;
    };

    const dispatch = createEventDispatcher<{
        suggestions: Record<string, Suggestion>;
        channelname: string;
        applied: { applied: number };
    }>();

    // What YouTube has been asked about this investigation's unnamed videos.
    type YouTubeState = {
        to_ask: number;
        answers: Record<string, number>;
        job: Record<string, any> | null;
        last_run: { status: string; error: string | null } | null;
    };
    const JOB_ACTIVE = new Set(["queued", "running", "cancelling"]);
    let youtube: YouTubeState | null = null;
    let youtubeTimer: ReturnType<typeof setTimeout> | null = null;
    let youtubeFor = "";

    let lookup: Lookup | null = null;
    let busy = false;
    let applying = false;
    let timer: ReturnType<typeof setTimeout> | null = null;
    let destroyed = false;

    async function request(path: string, init?: RequestInit): Promise<any> {
        const response = await fetch(`/api/recovery/wayback${path}`, init);
        const body = await response.json().catch(() => ({}));
        if (response.status === 401) {
            window.location.href = "/login";
            throw new Error("Your session expired.");
        }
        if (!response.ok) throw new Error(body.error || `Request failed with status ${response.status}`);
        return body;
    }

    function accept(next: Lookup) {
        lookup = next;
        dispatch("suggestions", next.videos || {});
        if (timer) clearTimeout(timer);
        if (next.active && !destroyed) timer = setTimeout(load, 4000);
    }

    async function load() {
        try {
            accept(
                await request(
                    `/channels/${encodeURIComponent(channelId)}` +
                        (caseId ? `?case=${encodeURIComponent(caseId)}` : ""),
                ),
            );
        } catch {
            // Keep what is shown; the next action reports a real problem.
        }
    }

    async function caseRequest(path: string, init?: RequestInit): Promise<any> {
        const response = await fetch(
            `/api/recovery/channel-cases/${encodeURIComponent(caseId)}${path}`,
            init,
        );
        const body = await response.json().catch(() => ({}));
        if (response.status === 401) {
            window.location.href = "/login";
            throw new Error("Your session expired.");
        }
        if (!response.ok) throw new Error(body.error || `Request failed with status ${response.status}`);
        return body;
    }

    async function loadYouTube() {
        if (!caseId || destroyed) return;
        try {
            const wasRunning = youtubeRunning;
            youtube = await caseRequest("/youtube-names");
            if (youtubeTimer) clearTimeout(youtubeTimer);
            if (youtube?.job && JOB_ACTIVE.has(String(youtube.job.status))) {
                youtubeTimer = setTimeout(loadYouTube, 2500);
            } else if (wasRunning) {
                // The run just ended: show what it found.
                if (youtube?.last_run?.status === "failed" && youtube.last_run.error) {
                    notify(youtube.last_run.error, { tone: "warning" });
                }
                await load();
            }
        } catch {
            // The strip keeps what it shows; pressing the button reports a real problem.
        }
    }

    async function askYouTube() {
        busy = true;
        try {
            await caseRequest("/youtube-names", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({}),
            });
            await loadYouTube();
        } catch (error) {
            notify(error instanceof Error ? error.message : String(error), { tone: "error" });
        } finally {
            busy = false;
        }
    }

    async function stopYouTube() {
        if (!youtube?.job) return;
        try {
            await caseRequest(`/jobs/${encodeURIComponent(String(youtube.job.job_id))}/cancel`, { method: "POST" });
            await loadYouTube();
        } catch (error) {
            notify(error instanceof Error ? error.message : String(error), { tone: "error" });
        }
    }

    async function start() {
        busy = true;
        try {
            accept(await request(`/channels/${encodeURIComponent(channelId)}/lookup`, { method: "POST" }));
        } catch (error) {
            notify(error instanceof Error ? error.message : String(error), { tone: "error" });
        } finally {
            busy = false;
        }
    }

    async function stop() {
        busy = true;
        try {
            accept(await request(`/channels/${encodeURIComponent(channelId)}/cancel`, { method: "POST" }));
        } catch (error) {
            notify(error instanceof Error ? error.message : String(error), { tone: "error" });
        } finally {
            busy = false;
        }
    }

    async function useAll() {
        if (!caseId || applying || ready === 0) return;
        if (
            !confirm(
                `Use the name found for ${ready} ${ready === 1 ? "video" : "videos"}?\n\n` +
                    "Videos without a name are filled in, and names that were only read from " +
                    "an old library folder are replaced. A name you typed is kept. Links that " +
                    "are already published are renamed to match. Original downloads are not changed, and " +
                    "any name can be edited afterwards.",
            )
        )
            return;
        applying = true;
        try {
            const result = await request(`/cases/${encodeURIComponent(caseId)}/apply`, {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({}),
            });
            const failed = Array.isArray(result.failed) ? result.failed.length : 0;
            notify(
                `${result.applied} ${result.applied === 1 ? "name" : "names"} applied` +
                    (failed ? `, ${failed} could not be applied: ${result.failed[0].error}` : "."),
                { tone: failed ? "warning" : "success" },
            );
            dispatch("applied", { applied: result.applied });
            await load();
        } catch (error) {
            notify(error instanceof Error ? error.message : String(error), { tone: "error" });
        } finally {
            applying = false;
        }
    }

    $: found = lookup ? Object.keys(lookup.videos || {}).length : 0;
    // Names that did not come from the Wayback Machine: a saved folder listing
    // or TubeArchivist's own backup, and YouTube itself.
    $: kinds = Object.values(lookup?.videos || {}).map((entry) => String(entry.kind || ""));
    $: savedCount = kinds.filter((kind) => kind.startsWith("snapshot") || kind === "tubearchivist").length;
    $: youtubeCount = kinds.filter((kind) => kind === "youtube").length;
    $: otherSources = [
        savedCount ? `${savedCount} from your saved lists` : "",
        youtubeCount ? `${youtubeCount} from YouTube` : "",
    ].filter(Boolean).join(", ");
    $: ready = caseId ? (lookup?.ready_for_case ?? 0) : 0;
    // A name saved on one video, or a new investigation, changes the count.
    let seenKey = "";
    $: if (lookup && `${caseId}|${String(refreshKey)}` !== seenKey) {
        seenKey = `${caseId}|${String(refreshKey)}`;
        void load();
        void loadYouTube();
    }
    $: youtubeRunning = Boolean(youtube?.job && JOB_ACTIVE.has(String(youtube.job.status)));
    $: if (caseId && caseId !== youtubeFor) {
        youtubeFor = caseId;
        void loadYouTube();
    }
    $: youtubeAnswers = [
        youtube?.answers?.found ? `${youtube.answers.found} found` : "",
        youtube?.answers?.private ? `${youtube.answers.private} private` : "",
        youtube?.answers?.gone ? `${youtube.answers.gone} removed` : "",
        youtube?.answers?.restricted ? `${youtube.answers.restricted} need a sign-in` : "",
        youtube?.answers?.error ? `${youtube.answers.error} not answered` : "",
    ].filter(Boolean).join(", ");
    $: names = lookup?.channel_names ?? [];
    $: progress =
        lookup?.active && lookup.total > 0 ? `${lookup.current} of ${lookup.total}` : "";

    onMount(load);
    onDestroy(() => {
        destroyed = true;
        if (timer) clearTimeout(timer);
        if (youtubeTimer) clearTimeout(youtubeTimer);
    });
</script>

<section class="wayback" aria-label="Names found">
    <div class="wayback__row">
        <span class="wayback__title">
            <i class="bi bi-clock-history" aria-hidden="true"></i>
            Names found
        </span>
        <span class="wayback__status" aria-live="polite">
            {#if !lookup}
                Loading…
            {:else if lookup.active}
                <i class="bi bi-arrow-repeat spin" aria-hidden="true"></i>
                {lookup.message || "Looking"}{progress ? ` · ${progress}` : ""}
            {:else if lookup.status === "never"}
                Wayback not looked up yet.
            {:else if lookup.status === "failed"}
                <span class="wayback__error">{lookup.error || "The lookup failed."}</span>
            {:else}
                {lookup.message || `${found} video names found.`}
            {/if}
            {#if lookup && otherSources}
                <span class="wayback__other">{otherSources}.</span>
            {/if}
            {#if youtubeRunning && youtube?.job}
                <span class="wayback__other">
                    <i class="bi bi-arrow-repeat spin" aria-hidden="true"></i>
                    Asking YouTube · {Number(youtube.job.current) || 0} of {Number(youtube.job.total) || 0}
                </span>
            {:else if youtubeAnswers}
                <span class="wayback__other">YouTube: {youtubeAnswers}.</span>
            {/if}
        </span>
        <span class="wayback__actions">
            {#if lookup?.active}
                <button type="button" on:click={stop} disabled={busy}>Stop</button>
            {:else}
                <button type="button" on:click={start} disabled={busy || disabled || !lookup}>
                    <i class="bi bi-search" aria-hidden="true"></i>
                    {lookup && lookup.status !== "never" ? "Look in Wayback again" : "Look in Wayback"}
                </button>
            {/if}
            {#if youtubeRunning}
                <button type="button" on:click={stopYouTube}>Stop asking YouTube</button>
            {:else if caseId && youtube && youtube.to_ask > 0}
                <button type="button" on:click={askYouTube} disabled={busy || disabled} title="Asks YouTube for the real title and date of videos that have no name yet">
                    <i class="bi bi-youtube" aria-hidden="true"></i>
                    Ask YouTube about {youtube.to_ask} {youtube.to_ask === 1 ? "video" : "videos"}
                </button>
            {/if}
            {#if caseId && ready > 0}
                <button type="button" class="wayback__primary" on:click={useAll} disabled={applying || disabled}>
                    <i class="bi bi-check2-all" aria-hidden="true"></i>
                    {applying ? "Applying…" : ready === 1 ? "Use the 1 name found" : `Use all ${ready} names`}
                </button>
            {/if}
        </span>
    </div>

    {#if offerChannelNames && names.length > 0}
        <div class="wayback__names">
            <span>This channel was called</span>
            {#each names as item (item.name)}
                <button
                    type="button"
                    title="Use this as the channel name"
                    on:click={() => dispatch("channelname", item.name)}
                    {disabled}
                >
                    {item.name}
                    <small>{item.first_seen === item.last_seen ? item.first_seen : `${item.first_seen}–${item.last_seen}`}</small>
                </button>
            {/each}
        </div>
    {/if}

    <HelpNote id="recovery.wayback">
        <p>
            Names can come from four places: YouTube itself when it still has the video, a
            saved listing of your library folders (imported under Recovery, Rebuild channels,
            Saved names), the Wayback Machine, and typing. When two sources name the same
            video, the more exact one is offered.
        </p>
        <p>
            "Ask YouTube" sends only the video ID, one video at a time. A video that is
            private or removed is remembered and not asked about again. If YouTube turns the
            server away as a bot, the run stops and nothing is marked as gone.
        </p>
        <p>
            The Internet Archive keeps old copies of YouTube pages. A lookup reads a few copies
            of this channel's page for video titles, then looks for an archived page of each
            video that still has no name. It runs in the background and can take several
            minutes; Wayback is slow and sometimes offline, in which case try again later.
        </p>
        <p>
            What it finds are suggestions. Nothing is renamed until you press "Use this name"
            on a video or "Use all names" here. A date is only filled in when it is known to
            the day; rougher ages are shown as a hint.
        </p>
        <p>
            Only the channel ID, its @name and video IDs are sent to the Internet Archive.
            A name is matched by the exact video ID, so it can only land on that video.
            A channel page lists just its newest videos, so copies from different years
            are read; looking again continues with copies not read yet.
        </p>
    </HelpNote>
</section>

<style>
    .wayback { display: grid; gap: 6px; padding: 7px 9px; border-bottom: 1px solid var(--rule-dim, var(--line-soft)); background: var(--surface); font-size: 11px; }
    .wayback__row { display: flex; flex-wrap: wrap; align-items: center; gap: 6px 12px; }
    .wayback__title { display: inline-flex; align-items: center; gap: 6px; color: var(--text); font-weight: 700; }
    .wayback__title i { color: var(--accent); }
    .wayback__other { margin-left: 6px; color: var(--text); }
    .wayback__status { min-width: 0; flex: 1 1 220px; color: var(--muted, var(--text-muted)); overflow-wrap: anywhere; }
    .wayback__error { color: var(--danger-text, #f0d4ce); }
    .wayback__actions { display: flex; flex-wrap: wrap; gap: 6px; }
    .wayback button { display: inline-flex; min-height: 28px; align-items: center; gap: 6px; padding: 3px 9px; border: 1px solid var(--rule, var(--line)); border-radius: 0; background: var(--row, var(--surface-raised)); color: var(--text); cursor: pointer; font: inherit; font-size: 11px; font-weight: 600; }
    .wayback button:hover:not(:disabled) { background: var(--row-hover, var(--surface-hover)); }
    .wayback button:disabled { cursor: not-allowed; opacity: .55; }
    .wayback .wayback__primary { border-color: var(--accent-strong, var(--accent)); background: var(--accent); color: var(--page-deep, #2b3329); }
    .wayback .wayback__primary:hover:not(:disabled) { background: var(--accent-strong, var(--accent)); }
    .wayback__names { display: flex; flex-wrap: wrap; align-items: center; gap: 5px; color: var(--muted, var(--text-muted)); }
    .wayback__names small { color: var(--muted, var(--text-muted)); font-weight: 400; }
    @media (max-width: 640px) {
        .wayback button { min-height: 44px; }
    }
</style>
