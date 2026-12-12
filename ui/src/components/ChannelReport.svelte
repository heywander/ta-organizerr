<script lang="ts">
    /**
     * "What TubeSorter sees" for one channel: the download folder, TubeSorter's
     * records, TubeArchivist and the library folders, side by side. Read-only.
     * The whole report can be copied or saved to hand to whoever is helping.
     */
    import { tick } from "svelte";

    export let channelId: string;
    /** Opened by the parent when the workflow has just refused something. */
    export let open = false;

    type Report = Record<string, any>;

    let report: Report | null = null;
    let loading = false;
    let failure: string | null = null;
    let copied = false;
    let showText = false;
    let textArea: HTMLTextAreaElement | undefined;
    let downloadUrl = "";
    let loadedFor = "";

    $: if (channelId !== loadedFor) {
        report = null;
        failure = null;
        showText = false;
        loadedFor = channelId;
    }
    // A refusal opens the panel; read straight away so the reason is on screen.
    $: if (open && !report && !loading && !failure) void load();

    $: reportText = report ? JSON.stringify(report, null, 2) : "";
    $: {
        if (downloadUrl) URL.revokeObjectURL(downloadUrl);
        downloadUrl = reportText
            ? URL.createObjectURL(new Blob([reportText], { type: "application/json" }))
            : "";
    }

    $: source = (report?.source ?? {}) as Report;
    $: records = (report?.records ?? {}) as Report;
    $: archivist = (report?.tubearchivist ?? {}) as Report;
    $: library = (Array.isArray(report?.library) ? report?.library : []) as Report[];
    $: skipped = Object.values((source.skipped ?? {}) as Record<string, number>).reduce(
        (total, value) => total + (Number(value) || 0),
        0,
    );

    function videos(total: unknown): string {
        const count = Number(total) || 0;
        return `${count} ${count === 1 ? "video" : "videos"}`;
    }

    function countList(value: unknown): string {
        const entries = Object.entries((value ?? {}) as Record<string, number>);
        return entries.length ? entries.map(([name, total]) => `${total} ${name}`).join(", ") : "none";
    }

    async function load() {
        loading = true;
        failure = null;
        copied = false;
        showText = false;
        try {
            const response = await fetch(
                `/api/recovery/channel-cases/source-channels/${encodeURIComponent(channelId)}/report`,
            );
            if (response.status === 401) {
                window.location.href = "/login";
                return;
            }
            const body = await response.json().catch(() => ({}));
            if (!response.ok) throw new Error(body.error || `The server answered ${response.status}`);
            report = body;
        } catch (value) {
            failure = value instanceof Error ? value.message : String(value);
        } finally {
            loading = false;
        }
    }

    async function copy() {
        copied = false;
        showText = false;
        try {
            await navigator.clipboard.writeText(reportText);
            copied = true;
            return;
        } catch {
            // Pages served over plain HTTP, as a server on a home network
            // usually is, get no clipboard. Fall through to the older ways.
        }
        const area = document.createElement("textarea");
        area.value = reportText;
        area.setAttribute("readonly", "");
        area.style.position = "fixed";
        area.style.opacity = "0";
        document.body.appendChild(area);
        area.select();
        let done = false;
        try {
            done = document.execCommand("copy");
        } catch {
            done = false;
        }
        area.remove();
        if (done) {
            copied = true;
            return;
        }
        // Last resort: put the text on screen, selected, to copy by hand.
        showText = true;
        await tick();
        textArea?.focus();
        textArea?.select();
    }
</script>

<details class="channel-report" bind:open>
    <summary>
        <i class="bi bi-binoculars" aria-hidden="true"></i>
        What TubeSorter sees for this channel
    </summary>
    <div class="channel-report__body">
        {#if !report}
            <p>
                Reads this channel's download folder, TubeSorter's records, TubeArchivist and the
                library folders, and shows where they disagree. Nothing is changed.
            </p>
        {/if}

        {#if failure}
            <p class="channel-report__failure" role="alert">{failure}</p>
        {/if}

        {#if report}
            <ul class="channel-report__summary">
                {#each report.summary ?? [] as line}
                    <li>{line}</li>
                {/each}
            </ul>

            <dl>
                <div>
                    <dt>Download folder</dt>
                    <dd>{source.usable ?? 0} usable</dd>
                    <small>{source.free ?? 0} free · already recorded: {countList(source.in_records)}{skipped ? ` · ${skipped} unusable` : ""}</small>
                </div>
                <div>
                    <dt>TubeSorter's records</dt>
                    <dd>{videos(records.videos)}</dd>
                    <small>{countList(records.by_status)}</small>
                </div>
                <div>
                    <dt>TubeArchivist</dt>
                    {#if archivist.state === "ok"}
                        <dd>{videos(archivist.videos_of_this_channel)}</dd>
                        <small>knows {archivist.source_files_known ?? 0} of the files here · channel record {archivist.channel_record?.state ?? "unknown"}</small>
                    {:else}
                        <dd>no answer</dd>
                        <small>{archivist.error ?? "TubeArchivist could not be reached"}</small>
                    {/if}
                </div>
            </dl>

            {#each library as folder}
                <div class="channel-report__folder">
                    <strong>{folder.root === "hidden" ? "Hidden folder" : "Library folder"} <code>{folder.name}</code>{folder.exists ? "" : " (missing)"}</strong>
                    <span>
                        {folder.links_to_this_channel} links to this channel ·
                        {folder.links_with_a_name} with a date and title ·
                        {folder.links_left_over} not in the records ·
                        {folder.links_whose_file_is_gone + folder.links_pointing_at_an_old_path} broken
                    </span>
                </div>
            {/each}
        {/if}

        <div class="channel-report__actions">
            <button class="button" type="button" on:click={load} disabled={loading}>
                <i class="bi bi-arrow-repeat" class:spin={loading} aria-hidden="true"></i>
                {loading ? "Reading…" : report ? "Read again" : "Read this channel"}
            </button>
            {#if report}
                <button class="button" type="button" on:click={copy}>
                    <i class="bi bi-clipboard" aria-hidden="true"></i>
                    {copied ? "Copied" : "Copy report"}
                </button>
                <a class="button channel-report__save" href={downloadUrl} download={`tubesorter-channel-${channelId}.json`}>
                    <i class="bi bi-download" aria-hidden="true"></i>
                    Save report
                </a>
            {/if}
        </div>
        {#if showText}
            <label class="channel-report__text">
                Copying is blocked here. The report is selected below: copy it with your
                keyboard or the phone's Copy button.
                <textarea bind:this={textArea} readonly rows="8" value={reportText}></textarea>
            </label>
        {/if}
        {#if loading}
            <p class="channel-report__note" aria-live="polite">
                Asking TubeArchivist for its full list and walking the library folders. On a large
                library this takes a minute.
            </p>
        {:else if report}
            <p class="channel-report__note">
                The full report also lists folder paths, sample file names and the last lines of
                the log. It leaves this page only if you copy or save it.
            </p>
        {/if}
    </div>
</details>

<style>
    .channel-report {
        margin: 0 10px;
        border: 1px solid var(--line-soft);
        background: var(--page-deep);
        font-size: 11px;
    }

    .channel-report > summary {
        display: flex;
        min-height: 32px;
        align-items: center;
        gap: 7px;
        padding: 0 9px;
        color: var(--text-muted);
        cursor: pointer;
        font-weight: 600;
        user-select: none;
    }

    .channel-report > summary:hover { color: var(--text); }

    .channel-report__body {
        display: grid;
        gap: 9px;
        padding: 2px 9px 10px;
    }

    .channel-report__body p { margin: 0; color: var(--text-soft); }

    .channel-report__summary {
        display: grid;
        gap: 4px;
        margin: 0;
        padding-left: 16px;
        color: var(--text);
        font-size: 12px;
        line-height: 1.4;
    }

    .channel-report dl {
        display: grid;
        grid-template-columns: repeat(3, minmax(0, 1fr));
        margin: 0;
        border: 1px solid var(--line-soft);
    }

    .channel-report dl div {
        min-width: 0;
        padding: 7px;
        border-right: 1px solid var(--line-soft);
    }

    .channel-report dl div:last-child { border-right: 0; }
    .channel-report dt { color: var(--text-muted); font-size: 9px; text-transform: uppercase; }
    .channel-report dd { margin: 2px 0; font-size: 15px; font-weight: 700; }
    .channel-report small { display: block; color: var(--text-muted); overflow-wrap: anywhere; }

    .channel-report__folder {
        display: grid;
        gap: 2px;
        padding: 6px 7px;
        background: var(--surface);
    }

    .channel-report__folder code { overflow-wrap: anywhere; }
    .channel-report__folder span { color: var(--text-muted); }

    .channel-report__actions {
        display: flex;
        flex-wrap: wrap;
        gap: 6px;
    }

    /* The app's web view has nowhere to save a file to; copying still works. */
    :global(.in-app) .channel-report__save { display: none; }

    .channel-report__text { display: grid; gap: 5px; color: var(--text-soft); }

    .channel-report__text textarea {
        width: 100%;
        font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
        font-size: 10px;
    }

    .channel-report__failure { color: var(--danger) !important; }
    .channel-report__note { color: var(--text-muted) !important; font-size: 10px; }

    @media (max-width: 640px) {
        .channel-report dl { grid-template-columns: minmax(0, 1fr); }
        .channel-report dl div { border-right: 0; border-bottom: 1px solid var(--line-soft); }
        .channel-report dl div:last-child { border-bottom: 0; }
        .channel-report__actions .button { min-height: 40px; }
    }
</style>
