<script lang="ts">
    import { onDestroy, onMount } from "svelte";
    import {
        announceSourceHealthChange,
        formatBytes,
        formatWhen,
        postSourceHealth,
        redownloadLabel,
        sourceHealthRequest,
        stateLabel,
        type SourceHealthChannel,
        type SourceHealthChannelCheck,
        type SourceHealthList,
        type SourceHealthOverview,
        type SourceHealthSettings,
        type SourceHealthVideo,
    } from "../lib/sourceHealth";

    const ACTIVE_POLL_MS = 5000;
    const CHANNEL_CHECK_POLL_MS = 15000;
    const IDLE_POLL_MS = 30000;
    const PER_PAGE = 50;
    const FILTERS: { id: string; label: string }[] = [
        { id: "attention", label: "Needs attention" },
        { id: "bad", label: "Will not play" },
        { id: "suspect", label: "Suspect" },
        { id: "warning", label: "Minor warnings" },
        { id: "redownloads", label: "Re-downloads" },
        { id: "dismissed", label: "Dismissed" },
        { id: "all", label: "All tracked" },
    ];

    let overview: SourceHealthOverview | null = null;
    let settings: SourceHealthSettings | null = null;
    let list: SourceHealthList | null = null;
    let channels: SourceHealthChannel[] = [];
    let channel = "";
    let filter = "attention";
    let page = 1;
    let loading = true;
    let error: string | null = null;
    let notice: string | null = null;
    let busy = new Set<string>();
    let savingSettings = false;
    let testingWebhook = false;
    let startingSweep = false;
    let timer: ReturnType<typeof setTimeout> | null = null;
    let destroyed = false;

    function message(caught: unknown): string {
        return caught instanceof Error ? caught.message : String(caught);
    }

    async function loadData(showSpinner = false) {
        if (showSpinner) loading = true;
        try {
            const channelQuery = channel ? `&channel=${encodeURIComponent(channel)}` : "";
            const [nextOverview, nextList, nextChannels] = await Promise.all([
                sourceHealthRequest<SourceHealthOverview>("/overview"),
                sourceHealthRequest<SourceHealthList>(
                    `/videos?filter=${encodeURIComponent(filter)}&page=${page}&per_page=${PER_PAGE}${channelQuery}`,
                ),
                sourceHealthRequest<{ channels: SourceHealthChannel[] }>("/channels"),
            ]);
            overview = nextOverview;
            list = nextList;
            channels = nextChannels.channels;
            if (channel && !channels.some((item) => item.channel_id === channel)) {
                // The channel's files are gone; fall back to the whole library.
                channel = "";
                page = 1;
                void loadData();
            }
            if (showSpinner) error = null;
        } catch (caught) {
            if (showSpinner) error = message(caught);
        } finally {
            loading = false;
        }
    }

    async function loadSettings() {
        try {
            settings = await sourceHealthRequest<SourceHealthSettings>("/settings");
        } catch (caught) {
            error = message(caught);
        }
    }

    async function poll() {
        if (document.visibilityState !== "hidden") await loadData();
        schedule();
    }

    function schedule() {
        if (destroyed) return;
        if (timer) clearTimeout(timer);
        const active =
            overview && (overview.sweep.running || overview.redownloading > 0);
        // A channel check decodes whole files, so its progress moves slowly.
        const checking = overview && overview.channel_check_queued > 0;
        timer = setTimeout(
            poll,
            active ? ACTIVE_POLL_MS : checking ? CHANNEL_CHECK_POLL_MS : IDLE_POLL_MS,
        );
    }

    async function refresh() {
        await Promise.all([loadData(true), loadSettings()]);
        schedule();
    }

    function chooseFilter(next: string) {
        if (next === filter) return;
        filter = next;
        page = 1;
        void loadData(true);
    }

    function chooseChannel() {
        // The select is bound to `channel`; this runs after it changed.
        page = 1;
        void loadData(true);
    }

    function checkChannel(target: SourceHealthChannel) {
        if (
            !confirm(
                `Check all ${target.tracked} videos in "${target.name}" now?\n\n` +
                    "Every file gets a quick check straight away. Each one is then fully " +
                    "decoded, one at a time, ahead of the routine background pass. A large " +
                    "channel can take many hours. No file is changed.",
            )
        )
            return;
        void act(`channel:${target.channel_id}`, async () => {
            const result = await postSourceHealth<SourceHealthChannelCheck>(
                `/channels/${encodeURIComponent(target.channel_id)}/check`,
            );
            const queued = `${result.queued} ${result.queued === 1 ? "video" : "videos"} queued for a full check in "${target.name}".`;
            return result.quick_check_started
                ? queued
                : `${queued} The quick check was skipped because another check is already running.`;
        });
    }

    function stopChannelCheck(target: SourceHealthChannel) {
        void act(`channel:${target.channel_id}`, async () => {
            const result = await postSourceHealth<{ withdrawn: number }>(
                `/channels/${encodeURIComponent(target.channel_id)}/cancel-check`,
            );
            return `Stopped. ${result.withdrawn} queued full ${result.withdrawn === 1 ? "check was" : "checks were"} withdrawn. Results so far are kept.`;
        });
    }

    function goToPage(next: number) {
        page = next;
        void loadData(true);
    }

    async function act(key: string, run: () => Promise<string | void>) {
        if (busy.has(key)) return;
        busy = new Set(busy).add(key);
        error = null;
        notice = null;
        try {
            const result = await run();
            if (result) notice = result;
            await loadData();
            announceSourceHealthChange();
            schedule();
        } catch (caught) {
            error = message(caught);
        } finally {
            const next = new Set(busy);
            next.delete(key);
            busy = next;
        }
    }

    function redownload(video: SourceHealthVideo) {
        if (
            !confirm(
                `Ask TubeArchivist to download this video again?\n\n${video.title}\n\n` +
                    "TubeSorter first checks the video is still online and keeps a copy of the " +
                    "damaged file. TubeArchivist then replaces the file. The copy is deleted " +
                    "only after the new file passes a full check.",
            )
        )
            return;
        void act(`redownload:${video.video_id}`, async () => {
            await postSourceHealth(`/videos/${encodeURIComponent(video.video_id)}/redownload`);
            return `${video.title} is queued for re-download.`;
        });
    }

    function recheck(video: SourceHealthVideo) {
        void act(`recheck:${video.video_id}`, async () => {
            await postSourceHealth(`/videos/${encodeURIComponent(video.video_id)}/recheck`);
            return `${video.title} will get a full check shortly.`;
        });
    }

    function setDismissed(video: SourceHealthVideo, dismissed: boolean) {
        void act(`dismiss:${video.video_id}`, async () => {
            await postSourceHealth(`/videos/${encodeURIComponent(video.video_id)}/dismiss`, {
                dismissed,
            });
        });
    }

    function withdraw(video: SourceHealthVideo) {
        const id = video.redownload?.id;
        if (!id) return;
        void act(`attempt:${id}`, async () => {
            await postSourceHealth(`/redownloads/${encodeURIComponent(id)}/cancel`);
            return "The re-download was withdrawn before anything was sent.";
        });
    }

    function accept(video: SourceHealthVideo) {
        const id = video.redownload?.id;
        if (!id) return;
        if (
            !confirm(
                `Keep the new file for "${video.title}"?\n\n${video.redownload?.error ?? ""}\n\n` +
                    "The kept copy of the old damaged file will be deleted. This cannot be undone.",
            )
        )
            return;
        void act(`attempt:${id}`, async () => {
            await postSourceHealth(`/redownloads/${encodeURIComponent(id)}/accept`);
            return "The new file was accepted and the old copy deleted.";
        });
    }

    function deleteBackup(video: SourceHealthVideo) {
        const id = video.backup_redownload_id;
        if (!id) return;
        if (
            !confirm(
                `Delete the kept copy of the damaged file for "${video.title}"?\n\n` +
                    "This cannot be undone. The file in the source folder is not changed.",
            )
        )
            return;
        void act(`backup:${id}`, async () => {
            await postSourceHealth(`/redownloads/${encodeURIComponent(id)}/delete-backup`);
            return "The kept copy was deleted.";
        });
    }

    async function toggleAuto(event: Event) {
        const input = event.currentTarget as HTMLInputElement;
        const wanted = input.checked;
        if (
            wanted &&
            !confirm(
                "Turn on automatic re-download?\n\n" +
                    "TubeSorter will ask TubeArchivist to replace videos whose damage was " +
                    `confirmed twice, up to ${settings?.auto_daily_limit ?? 0} a day, and only ` +
                    "while they are still online. A copy of each damaged file is kept until its " +
                    "replacement passes a full check.",
            )
        ) {
            input.checked = false;
            return;
        }
        savingSettings = true;
        error = null;
        notice = null;
        try {
            settings = await sourceHealthRequest<SourceHealthSettings>("/settings", {
                method: "PUT",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ auto_redownload: wanted }),
            });
            notice = wanted
                ? "Automatic re-download is on."
                : "Automatic re-download is off.";
            // Confirmed-bad videos are queued on the worker's next pass.
            if (timer) clearTimeout(timer);
            timer = setTimeout(poll, ACTIVE_POLL_MS * 3);
        } catch (caught) {
            input.checked = !wanted;
            error = message(caught);
        } finally {
            savingSettings = false;
        }
    }

    async function testWebhook() {
        testingWebhook = true;
        error = null;
        notice = null;
        try {
            await postSourceHealth("/webhook/test");
            notice = "Test alert delivered.";
        } catch (caught) {
            error = message(caught);
        } finally {
            testingWebhook = false;
        }
    }

    async function startSweep() {
        startingSweep = true;
        error = null;
        notice = null;
        try {
            await postSourceHealth("/sweep");
            notice = "Checking every source file now.";
            await loadData();
            schedule();
        } catch (caught) {
            error = message(caught);
        } finally {
            startingSweep = false;
        }
    }

    function handleVisibility() {
        if (document.visibilityState === "visible") void poll();
    }

    $: videos = list?.videos ?? [];
    $: total = list?.total ?? 0;
    $: pageCount = Math.max(1, Math.ceil(total / PER_PAGE));
    $: sweep = overview?.sweep;
    $: selectedChannel = channels.find((item) => item.channel_id === channel) ?? null;
    $: sweepChannelName = sweep?.channel
        ? (channels.find((item) => item.channel_id === sweep?.channel)?.name ?? "one channel")
        : null;
    $: sweepLabel = sweep?.running
        ? sweep.total > 0
            ? `Checking ${sweepChannelName ?? "files"} · ${sweep.current} of ${sweep.total}`
            : sweepChannelName
              ? `Listing files in ${sweepChannelName}`
              : "Listing source files"
        : `Last full check ${formatWhen(sweep?.last_sweep_at)}`;

    onMount(() => {
        void refresh();
        document.addEventListener("visibilitychange", handleVisibility);
    });

    onDestroy(() => {
        destroyed = true;
        if (timer) clearTimeout(timer);
        if (typeof document !== "undefined") {
            document.removeEventListener("visibilitychange", handleVisibility);
        }
    });
</script>

<div class="health-page">
    <header class="page-heading">
        <div>
            <h1><i class="bi bi-heart-pulse"></i> Source health</h1>
            <p>
                Finds downloads that no longer play and can ask TubeArchivist to fetch them again.
                Checking never changes a file.
            </p>
        </div>
        <span class="page-heading__status" aria-live="polite">
            <i
                class={sweep?.running ? "bi bi-arrow-repeat spin" : "bi bi-clock-history"}
                aria-hidden="true"
            ></i>
            {sweepLabel}
        </span>
    </header>

    {#if overview?.storage_problem}
        <div class="notice notice--error health-banner" role="alert">
            <strong><i class="bi bi-hdd-network" aria-hidden="true"></i> Source storage problem</strong>
            <span>{overview.storage_problem.message}</span>
            <span>
                No video was marked as damaged. Since {formatWhen(overview.storage_problem.since)}.
            </span>
        </div>
    {/if}
    {#if settings && !settings.enabled}
        <div class="notice notice--error" role="status">
            Source health is turned off (SOURCE_HEALTH_ENABLED=false). Nothing is being checked
            and re-downloads will not run.
        </div>
    {:else if settings && !settings.worker_running}
        <div class="notice notice--error" role="status">
            The health worker is not running in this process, so checks and re-downloads are
            paused. Restart TubeSorter if this does not clear.
        </div>
    {/if}
    {#if error}
        <div class="notice notice--error" role="alert">{error}</div>
    {/if}
    {#if notice}
        <div class="notice" role="status">{notice}</div>
    {/if}

    <section class="panel" aria-labelledby="health-summary-title">
        <div class="panel-header">
            <div>
                <h2 class="section-title" id="health-summary-title">
                    <i class="bi bi-clipboard2-pulse" aria-hidden="true"></i>
                    Library
                </h2>
                <p class="section-description">
                    Every file gets a quick structure check. A full decode works through the
                    library slowly in the background.
                </p>
            </div>
            <div class="health-actions">
                <button
                    class="button"
                    type="button"
                    on:click={startSweep}
                    disabled={startingSweep || sweep?.running}
                >
                    <i class="bi bi-search" aria-hidden="true"></i>
                    {sweep?.running ? "Checking…" : "Check all now"}
                </button>
                <button class="button" type="button" on:click={refresh} disabled={loading}>
                    <i class="bi bi-arrow-clockwise" aria-hidden="true"></i>
                    Refresh
                </button>
            </div>
        </div>
        <dl class="health-stats">
            <div class:health-stats__alert={(overview?.bad ?? 0) > 0}>
                <dt>Will not play</dt>
                <dd>{overview?.bad ?? "–"}</dd>
            </div>
            <div>
                <dt>Suspect</dt>
                <dd>{overview?.suspect ?? "–"}</dd>
            </div>
            <div>
                <dt>Minor warnings</dt>
                <dd>{overview?.warning ?? "–"}</dd>
            </div>
            <div>
                <dt>Re-downloading</dt>
                <dd>{overview?.redownloading ?? "–"}</dd>
            </div>
            <div class:health-stats__alert={(overview?.needs_review ?? 0) > 0}>
                <dt>To review</dt>
                <dd>{overview?.needs_review ?? "–"}</dd>
            </div>
            <div>
                <dt>Files tracked</dt>
                <dd>{overview?.tracked ?? "–"}</dd>
            </div>
            <div>
                <dt>Fully decoded</dt>
                <dd>
                    {overview ? `${overview.deep_checked} of ${overview.tracked}` : "–"}
                </dd>
            </div>
            {#if (overview?.channel_check_queued ?? 0) > 0}
                <div>
                    <dt>Channel checks left</dt>
                    <dd>{overview?.channel_check_queued}</dd>
                </div>
            {/if}
        </dl>
    </section>

    <section class="panel" aria-labelledby="health-settings-title">
        <div class="panel-header">
            <div>
                <h2 class="section-title" id="health-settings-title">
                    <i class="bi bi-sliders" aria-hidden="true"></i>
                    Re-download and alerts
                </h2>
                <p class="section-description">
                    {#if settings?.tubearchivist_version}
                        TubeArchivist {settings.tubearchivist_version}.
                    {/if}
                    {#if settings && !settings.redownload_supported}
                        Re-download is not available: {settings.redownload_blocked_reason}
                    {:else if settings}
                        Re-download is available.
                    {/if}
                </p>
            </div>
        </div>
        <div class="health-settings">
            <label class="health-switch">
                <input
                    type="checkbox"
                    checked={settings?.auto_redownload ?? false}
                    disabled={!settings ||
                        savingSettings ||
                        (!settings.redownload_supported && !settings.auto_redownload)}
                    on:change={toggleAuto}
                />
                <span>
                    <strong>Re-download damaged videos automatically</strong>
                    <small>
                        Only videos whose damage was confirmed twice and that are still online,
                        at most {settings?.auto_daily_limit ?? "–"} a day. Off, each video waits
                        for you to press Re-download.
                    </small>
                </span>
            </label>
            <div class="health-webhook">
                <span>
                    <strong>Alert webhook</strong>
                    <small>
                        {#if settings?.webhook_configured}
                            Configured ({settings.webhook_format} format). New damaged videos and
                            re-download results are sent there.
                        {:else}
                            Not configured. Set SOURCE_HEALTH_WEBHOOK_URL to get alerts outside
                            this page.
                        {/if}
                    </small>
                </span>
                <button
                    class="button"
                    type="button"
                    on:click={testWebhook}
                    disabled={!settings?.webhook_configured || testingWebhook}
                >
                    <i class="bi bi-send" aria-hidden="true"></i>
                    {testingWebhook ? "Sending…" : "Send test alert"}
                </button>
            </div>
        </div>
    </section>

    <section class="panel" aria-labelledby="health-videos-title">
        <div class="panel-header">
            <div>
                <h2 class="section-title" id="health-videos-title">
                    <i class="bi bi-film" aria-hidden="true"></i>
                    Videos
                </h2>
                <p class="section-description">{total} in this view.</p>
            </div>
        </div>
        <div class="health-filters" role="tablist" aria-label="Filter videos">
            {#each FILTERS as option (option.id)}
                <button
                    type="button"
                    role="tab"
                    aria-selected={filter === option.id}
                    class:active={filter === option.id}
                    on:click={() => chooseFilter(option.id)}
                >
                    {option.label}
                </button>
            {/each}
        </div>

        <div class="health-channel">
            <label for="health-channel-select">Channel</label>
            <select id="health-channel-select" bind:value={channel} on:change={chooseChannel}>
                <option value="">All channels</option>
                {#each channels as item (item.channel_id)}
                    <option value={item.channel_id}>
                        {item.name} ({item.tracked}){item.bad > 0 ? ` · ${item.bad} will not play` : ""}
                    </option>
                {/each}
            </select>
            {#if selectedChannel}
                <span class="health-channel__facts" aria-live="polite">
                    {selectedChannel.tracked}
                    {selectedChannel.tracked === 1 ? "file" : "files"} ·
                    {formatBytes(selectedChannel.size_bytes)} ·
                    {selectedChannel.deep_checked} fully decoded
                    {#if selectedChannel.bad > 0}· {selectedChannel.bad} will not play{/if}
                    {#if selectedChannel.suspect > 0}· {selectedChannel.suspect} suspect{/if}
                    {#if selectedChannel.check_queued > 0}
                        ·
                        <i class="bi bi-arrow-repeat spin" aria-hidden="true"></i>
                        <strong>{selectedChannel.check_queued} full checks left</strong>
                    {/if}
                </span>
                {#if selectedChannel.check_queued > 0}
                    <button
                        class="button"
                        type="button"
                        on:click={() => selectedChannel && stopChannelCheck(selectedChannel)}
                        disabled={busy.has(`channel:${selectedChannel.channel_id}`)}
                    >
                        <i class="bi bi-stop-circle" aria-hidden="true"></i>
                        Stop channel check
                    </button>
                {:else}
                    <button
                        class="button-primary"
                        type="button"
                        on:click={() => selectedChannel && checkChannel(selectedChannel)}
                        disabled={busy.has(`channel:${selectedChannel.channel_id}`) ||
                            (settings ? !settings.enabled : false)}
                    >
                        <i class="bi bi-search" aria-hidden="true"></i>
                        Check this channel
                    </button>
                {/if}
            {:else}
                <span class="health-channel__facts">
                    Pick a channel to list its videos and check all of them now.
                </span>
            {/if}
        </div>

        <div class="health-list" aria-busy={loading}>
            {#if loading && videos.length === 0}
                <div class="health-empty">Loading…</div>
            {:else if videos.length === 0}
                <div class="health-empty">
                    {#if filter === "attention"}
                        {selectedChannel
                            ? "Nothing in this channel needs attention. Choose All tracked to see every video."
                            : "Nothing needs attention."}
                        {#if (overview?.tracked ?? 0) === 0}
                            No source files have been checked yet.
                        {/if}
                    {:else}
                        No videos in this view.
                    {/if}
                </div>
            {:else}
                {#each videos as video (video.video_id)}
                    {@const attempt = video.redownload}
                    <article
                        class="health-row"
                        class:health-row--bad={video.state === "bad"}
                        class:health-row--suspect={video.state === "suspect"}
                    >
                        <div class="health-row__main">
                            <strong>{video.title}</strong>
                            <span class="health-row__channel">
                                {video.channel || video.channel_dir || "Unknown channel"}
                            </span>
                            <code>{video.video_id}</code>
                            <div class="health-row__tags">
                                <span
                                    class="tag"
                                    class:tag--bad={video.state === "bad"}
                                    class:tag--warn={video.state === "suspect" ||
                                        video.state === "warning"}
                                >
                                    {stateLabel(video.state)}
                                </span>
                                {#if video.state === "bad" && video.confirmed}
                                    <span class="tag">Confirmed twice</span>
                                {/if}
                                {#if video.deep_pending}
                                    <span class="tag">
                                        {video.state === "bad"
                                            ? "Confirming check queued"
                                            : "Full check queued"}
                                    </span>
                                {/if}
                                {#if video.dismissed}<span class="tag">Dismissed</span>{/if}
                            </div>
                        </div>

                        <dl class="health-row__facts">
                            {#if video.state_reason}
                                <div>
                                    <dt>Finding</dt>
                                    <dd>{video.state_reason}</dd>
                                </div>
                            {/if}
                            {#if video.findings.length > 1}
                                <div>
                                    <dt>Also</dt>
                                    <dd>{video.findings.slice(1, 4).join(" ")}</dd>
                                </div>
                            {/if}
                            <div>
                                <dt>File</dt>
                                <dd>
                                    <code>{video.source_rel_path}</code>
                                    {formatBytes(video.size_bytes)}
                                </dd>
                            </div>
                            <div>
                                <dt>Checked</dt>
                                <dd>
                                    Quick {formatWhen(video.quick_checked_at)} · Full
                                    {formatWhen(video.deep_checked_at)}
                                </dd>
                            </div>
                            {#if attempt}
                                <div
                                    class="health-row__attempt"
                                    class:health-row__attempt--active={attempt.active}
                                >
                                    <dt>Re-download</dt>
                                    <dd>
                                        {#if attempt.active}
                                            <i class="bi bi-arrow-repeat spin" aria-hidden="true"></i>
                                        {/if}
                                        <strong>{redownloadLabel(attempt.status)}</strong>
                                        {attempt.trigger === "auto" ? "(automatic)" : ""}
                                        · {formatWhen(attempt.completed_at || attempt.created_at)}
                                        {#if attempt.error && attempt.status !== "completed"}
                                            <span class="health-row__error">{attempt.error}</span>
                                        {/if}
                                    </dd>
                                </div>
                            {/if}
                            {#if video.backup_redownload_id && !attempt?.active}
                                <div>
                                    <dt>Kept copy</dt>
                                    <dd>A copy of the damaged file is still being kept.</dd>
                                </div>
                            {/if}
                        </dl>

                        <div class="health-row__actions">
                            {#if video.can_redownload}
                                <button
                                    class="button-primary"
                                    type="button"
                                    on:click={() => redownload(video)}
                                    disabled={busy.has(`redownload:${video.video_id}`)}
                                >
                                    <i class="bi bi-cloud-download" aria-hidden="true"></i>
                                    Re-download
                                </button>
                            {/if}
                            {#if attempt?.status === "queued"}
                                <button
                                    class="button"
                                    type="button"
                                    on:click={() => withdraw(video)}
                                    disabled={busy.has(`attempt:${attempt.id}`)}
                                >
                                    Withdraw
                                </button>
                            {/if}
                            {#if attempt?.status === "needs_review"}
                                <button
                                    class="button"
                                    type="button"
                                    on:click={() => accept(video)}
                                    disabled={busy.has(`attempt:${attempt.id}`)}
                                >
                                    <i class="bi bi-check2" aria-hidden="true"></i>
                                    Keep new file
                                </button>
                            {/if}
                            {#if video.backup_redownload_id && !attempt?.active && attempt?.status !== "needs_review"}
                                <button
                                    class="button-danger"
                                    type="button"
                                    on:click={() => deleteBackup(video)}
                                    disabled={busy.has(`backup:${video.backup_redownload_id}`)}
                                >
                                    <i class="bi bi-trash" aria-hidden="true"></i>
                                    Delete kept copy
                                </button>
                            {/if}
                            {#if !attempt?.active}
                                <button
                                    class="button"
                                    type="button"
                                    on:click={() => recheck(video)}
                                    disabled={busy.has(`recheck:${video.video_id}`)}
                                >
                                    <i class="bi bi-search" aria-hidden="true"></i>
                                    Check again
                                </button>
                            {/if}
                            <button
                                class="button-quiet"
                                type="button"
                                on:click={() => setDismissed(video, !video.dismissed)}
                                disabled={busy.has(`dismiss:${video.video_id}`)}
                            >
                                {video.dismissed ? "Restore" : "Dismiss"}
                            </button>
                        </div>
                    </article>
                {/each}
            {/if}
        </div>

        {#if pageCount > 1}
            <div class="health-pager">
                <button
                    class="button"
                    type="button"
                    on:click={() => goToPage(page - 1)}
                    disabled={page <= 1 || loading}
                >
                    Previous
                </button>
                <span>Page {page} of {pageCount}</span>
                <button
                    class="button"
                    type="button"
                    on:click={() => goToPage(page + 1)}
                    disabled={page >= pageCount || loading}
                >
                    Next
                </button>
            </div>
        {/if}
    </section>
</div>

<style>
    .health-page { display: grid; gap: 12px; }
    .page-heading { display: flex; min-height: 58px; align-items: center; justify-content: space-between; gap: 16px; padding: 10px 12px; border: 1px solid var(--line-soft); background: var(--surface); }
    .page-heading h1 { display: flex; align-items: center; gap: 8px; margin: 0; color: var(--text); font-size: 15px; font-weight: 700; }
    .page-heading p { margin: 3px 0 0; color: var(--text-muted); font-size: 11px; }
    .page-heading__status { display: inline-flex; align-items: center; gap: 7px; color: var(--text-muted); font-size: 11px; white-space: nowrap; }
    .health-banner { display: grid; gap: 3px; }
    .health-banner strong { display: flex; align-items: center; gap: 7px; }
    .health-actions { display: flex; flex-wrap: wrap; gap: 6px; }

    .health-stats { display: grid; grid-template-columns: repeat(auto-fit, minmax(120px, 1fr)); gap: 1px; margin: 0; background: var(--line-soft); }
    .health-stats div { display: grid; gap: 2px; padding: 9px 10px; background: var(--surface); }
    .health-stats dt { color: var(--text-muted); font-size: 9px; font-weight: 700; letter-spacing: .04em; text-transform: uppercase; }
    .health-stats dd { margin: 0; color: var(--text); font-size: 16px; font-weight: 700; }
    .health-stats__alert dd { color: var(--danger); }

    .health-settings { display: grid; gap: 1px; background: var(--line-soft); }
    .health-switch, .health-webhook { display: flex; align-items: center; gap: 12px; padding: 10px; background: var(--surface); }
    .health-switch { cursor: pointer; }
    .health-switch input { width: 18px; height: 18px; flex: 0 0 auto; accent-color: var(--accent); }
    .health-webhook { justify-content: space-between; }
    .health-switch span, .health-webhook span { display: grid; gap: 2px; min-width: 0; }
    .health-settings strong { color: var(--text); font-size: 12px; }
    .health-settings small { color: var(--text-muted); font-size: 11px; line-height: 1.45; }

    .health-filters { display: flex; flex-wrap: wrap; gap: 4px; padding: 8px 10px; border-bottom: 1px solid var(--line-soft); }
    .health-filters button { min-height: 28px; padding: 3px 9px; border: 1px solid var(--line-soft); border-radius: 0; background: transparent; color: var(--text-soft); font: inherit; font-size: 11px; font-weight: 600; cursor: pointer; }
    .health-filters button:hover { background: var(--surface-hover); }
    .health-filters button.active { border-color: var(--accent); background: var(--surface-selected); color: var(--text); }
    .health-filters button:focus-visible { outline: 2px solid var(--accent); outline-offset: 1px; }

    .health-channel { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; padding: 8px 10px; border-bottom: 1px solid var(--line-soft); }
    .health-channel label { color: var(--text-muted); font-size: 9px; font-weight: 700; letter-spacing: .04em; text-transform: uppercase; }
    .health-channel select { flex: 0 1 320px; min-width: 0; max-width: 100%; }
    .health-channel__facts { flex: 1 1 220px; min-width: 0; color: var(--text-soft); font-size: 11px; line-height: 1.45; }
    .health-channel__facts strong { color: var(--accent-strong); }

    .health-list { display: grid; }
    .health-empty { padding: 26px 10px; color: var(--text-muted); font-size: 12px; text-align: center; }
    .health-row { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1.6fr) auto; align-items: start; gap: 12px; padding: 10px; border-bottom: 1px solid var(--line-soft); border-left: 3px solid transparent; background: var(--surface); }
    .health-row:last-child { border-bottom: 0; }
    .health-row--bad { border-left-color: var(--danger); }
    .health-row--suspect { border-left-color: var(--warning); }
    .health-row__main { display: grid; gap: 2px; min-width: 0; }
    .health-row__main strong { color: var(--text); font-size: 12px; overflow-wrap: anywhere; }
    .health-row__channel { color: var(--text-soft); font-size: 11px; overflow-wrap: anywhere; }
    .health-row code { color: var(--text-muted); font-size: 10px; overflow-wrap: anywhere; }
    .health-row__tags { display: flex; flex-wrap: wrap; gap: 4px; margin-top: 3px; }
    .tag { padding: 1px 5px; border: 1px solid var(--line); color: var(--text-soft); font-size: 9px; font-weight: 700; letter-spacing: .03em; text-transform: uppercase; }
    .tag--warn { border-color: var(--warning); color: var(--warning); }
    .tag--bad { border-color: var(--danger); color: #f1d3cc; }
    .health-row__facts { display: grid; gap: 4px; margin: 0; min-width: 0; }
    .health-row__facts div { display: grid; grid-template-columns: 92px minmax(0, 1fr); gap: 6px; }
    .health-row__facts dt { color: var(--text-muted); font-size: 9px; font-weight: 700; letter-spacing: .04em; text-transform: uppercase; }
    .health-row__facts dd { margin: 0; color: var(--text-soft); font-size: 11px; line-height: 1.45; overflow-wrap: anywhere; }
    .health-row__attempt--active dd strong { color: var(--accent-strong); }
    .health-row__error { display: block; color: #f0d4ce; }
    .health-row__actions { display: flex; flex-direction: column; align-items: stretch; gap: 5px; min-width: 150px; }
    .health-pager { display: flex; align-items: center; justify-content: center; gap: 12px; padding: 8px 10px; border-top: 1px solid var(--line-soft); color: var(--text-muted); font-size: 11px; }
    button:disabled { cursor: not-allowed; opacity: .55; }
    .spin { display: inline-block; animation: health-spin 1.4s linear infinite; }
    @keyframes health-spin { to { transform: rotate(360deg); } }
    @media (prefers-reduced-motion: reduce) { .spin { animation: none; } }

    @media (max-width: 900px) {
        .health-row { grid-template-columns: minmax(0, 1fr); }
        .health-row__actions { flex-direction: row; flex-wrap: wrap; min-width: 0; }
    }
    @media (max-width: 560px) {
        .page-heading { align-items: stretch; flex-direction: column; gap: 8px; }
        .page-heading__status { white-space: normal; }
        .health-webhook { align-items: stretch; flex-direction: column; }
        .health-row__facts div { grid-template-columns: minmax(0, 1fr); gap: 1px; }
        .health-page :global(button) { min-height: 44px; }
        .health-row__actions :global(button) { flex: 1 1 auto; }
        .health-filters button { min-height: 44px; }
        .health-channel select { flex-basis: 100%; min-height: 44px; }
    }
</style>
