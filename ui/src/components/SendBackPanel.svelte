<script lang="ts">
    /**
     * "Send back to TubeArchivist": copies checked videos of an investigation
     * into TubeArchivist's import folder with their title, date and a
     * thumbnail. TubeArchivist's own import then indexes them, and the next
     * scan moves them out of the investigation.
     */
    import { createEventDispatcher, onDestroy } from "svelte";

    export let caseId: string;
    /** Another job of this investigation is running. */
    export let busy = false;
    /** Changes when the investigation's videos changed, so the counts are re-read. */
    export let refreshKey: unknown = 0;

    const dispatch = createEventDispatcher<{ changed: void; running: boolean }>();
    const ROOT = "/api/recovery/channel-cases";
    const ACTIVE = new Set(["queued", "running", "cancelling"]);

    let status: Record<string, any> | null = null;
    let failure: string | null = null;
    let notice: string | null = null;
    let working = false;
    let confirming: "" | "send" | "one" | "withdraw" = "";
    let timer: ReturnType<typeof setTimeout> | null = null;
    let destroyed = false;
    let loadedFor = "";
    let wasRunning = false;
    // After "Run a scan now": keep re-reading until the videos have left.
    let scanWaits = 0;

    $: key = `${caseId}:${String(refreshKey)}`;
    $: if (caseId && key !== loadedFor) {
        loadedFor = key;
        void load();
    }
    $: job = status?.job && ACTIVE.has(String(status.job.status)) ? status.job : null;
    $: running = Boolean(job);
    $: if (running !== wasRunning) {
        wasRunning = running;
        dispatch("running", running);
    }
    $: ready = Number(status?.ready) || 0;
    $: prepared = Number(status?.prepared) || 0;
    $: waiting = Number(status?.prepared_still_in_folder) || 0;
    $: returned = Number(status?.returned) || 0;
    $: taken = Number(status?.prepared_taken) || 0;
    $: held = (Array.isArray(status?.held) ? status?.held : []) as Record<string, any>[];
    $: version = String(status?.tubearchivist_version || "");
    // Read against the 0.5.x source and used for real on 0.6.0.
    $: untestedVersion =
        Boolean(version) && !/^v?0\.[56]\./.test(version) && (ready > 0 || prepared > 0);
    $: importRunning = status?.tubearchivist_import_running === true;

    onDestroy(() => {
        destroyed = true;
        if (timer) clearTimeout(timer);
    });

    function size(bytes: unknown): string {
        const value = Number(bytes);
        if (!Number.isFinite(value)) return "unknown";
        if (value >= 1024 ** 3) return `${(value / 1024 ** 3).toFixed(1)} GB`;
        return `${Math.max(1, Math.round(value / 1024 ** 2))} MB`;
    }

    function videos(count: number): string {
        return `${count} ${count === 1 ? "video" : "videos"}`;
    }

    async function call(path: string, init?: RequestInit): Promise<any> {
        const response = await fetch(`${ROOT}/${encodeURIComponent(caseId)}${path}`, init);
        if (response.status === 401) {
            window.location.href = "/login";
            throw new Error("Your session expired.");
        }
        const body = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(body.error || `The server answered ${response.status}`);
        return body;
    }

    async function load() {
        try {
            status = await call("/send-back");
            failure = null;
            if (status?.job && ACTIVE.has(String(status.job.status))) schedule();
        } catch (value) {
            failure = value instanceof Error ? value.message : String(value);
        }
    }

    function schedule() {
        if (destroyed) return;
        if (timer) clearTimeout(timer);
        timer = setTimeout(() => void poll(), 1500);
    }

    async function poll() {
        if (destroyed || !status?.job) return;
        try {
            const data = await call(`/jobs/${encodeURIComponent(String(status.job.job_id))}`);
            const current = data?.job || data;
            if (ACTIVE.has(String(current.status))) {
                status = { ...status, job: current };
                schedule();
                return;
            }
            const done = Number(current.success_count) || 0;
            const failed = Number(current.fail_count) || 0;
            if (current.status === "failed") {
                failure = String(current.error || "Preparing stopped unexpectedly.");
            } else {
                notice =
                    `${videos(done)} placed in TubeArchivist's import folder` +
                    (failed ? `; ${videos(failed)} could not be prepared and stay as they were.` : ".");
            }
            await load();
            dispatch("changed");
        } catch (value) {
            failure = value instanceof Error ? value.message : String(value);
            schedule();
        }
    }

    async function send(limit: number | null = null) {
        working = true;
        failure = null;
        notice = null;
        confirming = "";
        try {
            const data = await call("/send-back", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify(limit ? { limit } : {}),
            });
            status = { ...(status || {}), job: data?.job || data };
            schedule();
        } catch (value) {
            failure = value instanceof Error ? value.message : String(value);
        } finally {
            working = false;
        }
    }

    async function withdraw() {
        working = true;
        failure = null;
        notice = null;
        confirming = "";
        try {
            const data = await call("/send-back/withdraw", { method: "POST" });
            const taken = Number(data?.already_taken) || 0;
            notice =
                `${videos(Number(data?.withdrawn) || 0)} taken back out of the import folder` +
                (taken ? `; TubeArchivist had already taken ${taken}.` : ".");
            await load();
            dispatch("changed");
        } catch (value) {
            failure = value instanceof Error ? value.message : String(value);
        } finally {
            working = false;
        }
    }

    async function runScan() {
        working = true;
        failure = null;
        try {
            const response = await fetch("/api/scan", { method: "POST" });
            if (!response.ok) throw new Error(`The server answered ${response.status}`);
            notice = "Scan started. On a large library it takes a few minutes; this panel updates when the videos have left.";
            scanWaits = 80;
            waitForScan();
        } catch (value) {
            failure = value instanceof Error ? value.message : String(value);
        } finally {
            working = false;
        }
    }

    function waitForScan() {
        if (destroyed || scanWaits <= 0) return;
        if (timer) clearTimeout(timer);
        timer = setTimeout(async () => {
            scanWaits -= 1;
            const before = returned;
            await load();
            if ((Number(status?.returned) || 0) > before) {
                scanWaits = 0;
                notice = `${videos((Number(status?.returned) || 0) - before)} left this investigation and are ordinary library videos again.`;
                dispatch("changed");
                return;
            }
            waitForScan();
        }, 8000);
    }

    async function startImport() {
        working = true;
        failure = null;
        notice = null;
        try {
            const data = await call("/send-back/import", { method: "POST" });
            notice = data?.already_running
                ? "TubeArchivist's import is already running."
                : "TubeArchivist's import has started. When it has finished, run a scan here or wait for the next one.";
            await load();
        } catch (value) {
            failure = value instanceof Error ? value.message : String(value);
        } finally {
            working = false;
        }
    }

    async function stop() {
        if (!job) return;
        try {
            await call(`/jobs/${encodeURIComponent(String(job.job_id))}/cancel`, { method: "POST" });
            schedule();
        } catch (value) {
            failure = value instanceof Error ? value.message : String(value);
        }
    }
</script>

<section class="send-back" aria-labelledby="send-back-heading">
    <header>
        <h4 id="send-back-heading">Send back to TubeArchivist</h4>
        <p>
            Puts a copy of each video in TubeArchivist's import folder with its title, date and a
            thumbnail, so TubeArchivist can index it again. If YouTube still has a video,
            TubeArchivist uses YouTube's details instead of these. The library is not touched
            until TubeArchivist has the video.
        </p>
    </header>

    {#if failure}
        <p class="send-back__failure" role="alert">{failure}</p>
    {/if}
    {#if notice}
        <p class="send-back__notice" role="status">{notice}</p>
    {/if}

    {#if status}
        <dl>
            <div><dt>Ready to send</dt><dd>{ready}</dd></div>
            <div><dt>Waiting for TubeArchivist</dt><dd>{prepared}</dd></div>
            <div><dt>Back in TubeArchivist</dt><dd>{returned}</dd></div>
        </dl>

        {#if held.length}
            <ul class="send-back__held">
                {#each held as entry}
                    <li><strong>{videos(Number(entry.videos) || 0)} not ready.</strong> {entry.message}</li>
                {/each}
            </ul>
        {/if}

        {#if untestedVersion}
            <p class="send-back__failure">
                Your TubeArchivist is {version}. This is known to work on 0.5.x and 0.6.x and is
                not tried on other versions. Use "Try one video first" and see that it imports.
            </p>
        {/if}

        {#if job}
            <div class="send-back__work" aria-live="polite">
                <i class="bi bi-arrow-repeat spin" aria-hidden="true"></i>
                <span>Copying {Number(job.current) || 0} of {Number(job.total) || 0}. Each copy is compared with the checked file. It keeps running if you leave.</span>
            </div>
            <progress max={Math.max(1, Number(job.total) || 0)} value={Number(job.current) || 0}></progress>
            <div class="send-back__actions">
                <button class="button" type="button" on:click={stop}>
                    <i class="bi bi-stop-circle" aria-hidden="true"></i> Stop copying
                </button>
            </div>
        {:else if confirming === "send"}
            <div class="send-back__confirm" role="alertdialog" aria-labelledby="send-back-confirm">
                <strong id="send-back-confirm">
                    Copy {videos(ready)} ({size(status.ready_bytes)}) into TubeArchivist's import folder?
                </strong>
                <span>
                    The folder has {size(status.free_bytes)} free. TubeArchivist puts each imported
                    file where the original is now, which is why only exact copies are sent.
                </span>
                <div class="send-back__actions">
                    <button class="button-primary" type="button" on:click={() => send()} disabled={working}>Yes, copy them</button>
                    <button class="button" type="button" on:click={() => (confirming = "")} disabled={working}>Not now</button>
                </div>
            </div>
        {:else if confirming === "one"}
            <div class="send-back__confirm" role="alertdialog" aria-labelledby="send-back-one">
                <strong id="send-back-one">Copy one video into TubeArchivist's import folder as a first try?</strong>
                <span>
                    The smallest ready video is sent. Start TubeArchivist's import, look at the
                    result there, then send the rest.
                </span>
                <div class="send-back__actions">
                    <button class="button-primary" type="button" on:click={() => send(1)} disabled={working}>Yes, send one</button>
                    <button class="button" type="button" on:click={() => (confirming = "")} disabled={working}>Not now</button>
                </div>
            </div>
        {:else if confirming === "withdraw"}
            <div class="send-back__confirm" role="alertdialog" aria-labelledby="send-back-withdraw">
                <strong id="send-back-withdraw">Take {videos(waiting)} back out of the import folder?</strong>
                <span>Only the copies TubeSorter put there are removed. The videos stay in this investigation.</span>
                <div class="send-back__actions">
                    <button class="button-primary" type="button" on:click={withdraw} disabled={working}>Yes, take them out</button>
                    <button class="button" type="button" on:click={() => (confirming = "")} disabled={working}>Not now</button>
                </div>
            </div>
        {:else}
            <div class="send-back__actions">
                <button class="button-primary" type="button" on:click={() => (confirming = "send")} disabled={busy || working || ready === 0}>
                    <i class="bi bi-box-arrow-up-right" aria-hidden="true"></i>
                    {ready > 0 ? `Prepare ${videos(ready)}` : "Nothing ready to send"}
                </button>
                {#if ready > 1}
                    <button class="button" type="button" on:click={() => (confirming = "one")} disabled={busy || working}>
                        Try one video first
                    </button>
                {/if}
                {#if waiting > 0}
                    <button class="button-primary" type="button" on:click={startImport} disabled={busy || working || importRunning}>
                        <i class="bi bi-play-circle" aria-hidden="true"></i>
                        {importRunning ? "TubeArchivist's import is running" : "Start TubeArchivist's import"}
                    </button>
                    <button class="button" type="button" on:click={() => (confirming = "withdraw")} disabled={busy || working || importRunning}>
                        Take the copies back out
                    </button>
                {/if}
                <button class="button-quiet" type="button" on:click={load} disabled={working}>
                    <i class="bi bi-arrow-repeat" aria-hidden="true"></i> Refresh
                </button>
            </div>
        {/if}

        {#if taken > 0 && !job}
            <div class="send-back__confirm">
                <strong>TubeArchivist has taken {videos(taken)}.</strong>
                <span>
                    One step is left: a scan. It moves them out of this investigation and links
                    them under TubeArchivist's own titles. Until then they are listed below as
                    "Taken by TubeArchivist" and cannot be renamed or checked here.
                </span>
                <div class="send-back__actions">
                    <button class="button-primary" type="button" on:click={runScan} disabled={working || scanWaits > 0}>
                        <i class="bi bi-arrow-repeat" class:spin={scanWaits > 0} aria-hidden="true"></i>
                        {scanWaits > 0 ? "Scan running…" : "Run a scan now"}
                    </button>
                </div>
            </div>
        {/if}

        {#if waiting > 0 && !job}
            <ol class="send-back__next">
                <li>Press <strong>Start TubeArchivist's import</strong>. It is the same as <strong>Settings → Actions → Manual media files import</strong> in TubeArchivist, which also shows its progress. It imports everything in the import folder, not only these videos.</li>
                <li>When it has finished, run a scan here or wait for the next one. Each video TubeArchivist took leaves this investigation and is linked under its own name; its old link is removed.</li>
            </ol>
            <p class="send-back__note">
                {waiting} of {prepared} still in the import folder. TubeArchivist asks YouTube about
                every video first. If YouTube turns it away as a bot, its import stops part-way;
                start it again later. Copies stay in the folder until it takes them.
            </p>
        {/if}
    {:else if !failure}
        <p class="send-back__note">Reading…</p>
    {/if}
</section>

<style>
    .send-back {
        display: grid;
        gap: 8px;
        width: min(920px, calc(100% - 20px));
        margin: 2px auto 10px;
        padding: 8px;
        border: 1px solid var(--line-soft);
        background: var(--page);
        font-size: 11px;
    }

    .send-back h4 { margin: 0 0 3px; font-size: 13px; }
    .send-back p { margin: 0; color: var(--text-soft); line-height: 1.4; }

    .send-back dl {
        display: grid;
        grid-template-columns: repeat(3, minmax(0, 1fr));
        margin: 0;
        border: 1px solid var(--line-soft);
    }

    .send-back dl div { min-width: 0; padding: 7px; border-right: 1px solid var(--line-soft); }
    .send-back dl div:last-child { border-right: 0; }
    .send-back dt { color: var(--text-muted); font-size: 9px; text-transform: uppercase; }
    .send-back dd { margin: 2px 0 0; font-size: 15px; font-weight: 700; }

    .send-back__held,
    .send-back__next { display: grid; gap: 4px; margin: 0; padding-left: 18px; color: var(--text-soft); line-height: 1.4; }

    .send-back__actions { display: flex; flex-wrap: wrap; gap: 6px; }
    .send-back__work { display: flex; align-items: center; gap: 8px; color: var(--text-soft); }
    .send-back progress { width: 100%; }

    .send-back__confirm {
        display: grid;
        gap: 6px;
        padding: 9px;
        border: 1px solid var(--warning);
        font-size: 12px;
    }

    .send-back__confirm span { color: var(--text-soft); font-size: 11px; }
    .send-back__failure { color: var(--danger) !important; }
    .send-back__notice { color: var(--success) !important; }
    .send-back__note { color: var(--text-muted) !important; font-size: 10px; }

    @media (max-width: 640px) {
        .send-back { width: calc(100% - 12px); }
        .send-back dl { grid-template-columns: minmax(0, 1fr); }
        .send-back dl div { border-right: 0; border-bottom: 1px solid var(--line-soft); }
        .send-back dl div:last-child { border-bottom: 0; }
        .send-back__actions :global(button) { min-height: 40px; }
    }
</style>
