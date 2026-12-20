<script lang="ts">
    /**
     * "Saved names": listings of library folders (what `tar -tv` prints for a
     * backup) that say which video ID had which date and title. Files put in
     * the data folder are listed here and imported on request. Only text is
     * read; the names become suggestions inside an investigation.
     */
    import { createEventDispatcher, onMount } from "svelte";
    import HelpNote from "./ui/HelpNote.svelte";

    const dispatch = createEventDispatcher<{ imported: void }>();

    type Result = Record<string, any>;
    let overview: Record<string, any> | null = null;
    let failure: string | null = null;
    let notice: string | null = null;
    let busyFile = "";

    $: files = (Array.isArray(overview?.files) ? overview?.files : []) as Record<string, any>[];

    function size(bytes: unknown): string {
        const value = Number(bytes) || 0;
        if (value >= 1024 * 1024) return `${(value / 1024 / 1024).toFixed(1)} MB`;
        return `${Math.max(1, Math.round(value / 1024))} KB`;
    }

    function skippedText(result: Result): string {
        const reasons: Record<string, string> = {
            folder: "folders",
            not_a_video: "other files",
            no_video_id: "without a video ID",
            no_name: "without a date and title",
            not_in_downloads: "not in your downloads",
            not_understood: "not understood",
            blank: "empty lines",
        };
        return Object.entries((result.skipped ?? {}) as Record<string, number>)
            .map(([key, total]) => `${total} ${reasons[key] || key}`)
            .join(", ");
    }

    function summary(result: Result): string {
        const fresh = Number(result.names_new) || 0;
        const updated = Number(result.names_updated) || 0;
        const same = Number(result.names_unchanged) || 0;
        const kept = Number(result.better_name_kept) || 0;
        return [
            `${fresh} new`,
            updated ? `${updated} improved` : "",
            same ? `${same} already known` : "",
            kept ? `${kept} left alone because a better name exists` : "",
        ].filter(Boolean).join(", ");
    }

    async function call(path = "", init?: RequestInit): Promise<any> {
        const response = await fetch(`/api/recovery/saved-names${path}`, init);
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
            overview = await call();
            failure = null;
        } catch (value) {
            failure = value instanceof Error ? value.message : String(value);
        }
    }

    async function importFile(name: string) {
        busyFile = name;
        failure = null;
        notice = null;
        try {
            const result = await call("/import", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ file: name }),
            });
            notice = `${name}: ${summary(result)} names, from ${result.lines} lines.`;
            await load();
            dispatch("imported");
        } catch (value) {
            failure = value instanceof Error ? value.message : String(value);
        } finally {
            busyFile = "";
        }
    }

    onMount(load);
</script>

<section class="saved-names" aria-labelledby="saved-names-heading">
    <header>
        <h3 id="saved-names-heading">Saved names</h3>
        {#if overview}
            <span>{overview.names} names on file for {overview.channels} {overview.channels === 1 ? "channel" : "channels"}</span>
        {/if}
    </header>

    <HelpNote id="recovery.saved-names">
        <p>
            A backup of your library folders still knows which video had which date and title,
            long after TubeArchivist has forgotten the video. TubeSorter reads that from the
            backup's listing, a text file with one line per entry, as <code>tar -tv</code> prints it.
        </p>
        <p>
            Put the listing in <code>{overview?.folder ?? "the name-lists folder of the data directory"}</code>
            and import it here. Only text is read: no video is copied and nothing is renamed.
            The names then appear as suggestions when you open a channel.
        </p>
    </HelpNote>

    {#if failure}
        <p class="saved-names__failure" role="alert">{failure}</p>
    {/if}
    {#if notice}
        <p class="saved-names__notice" role="status">{notice}</p>
    {/if}

    {#if overview && files.length === 0}
        <p class="saved-names__empty">No listing files in the folder yet.</p>
    {/if}

    {#each files as file (file.name)}
        <article>
            <div>
                <strong>{file.name}</strong>
                <span>
                    {size(file.size_bytes)}
                    {#if file.imported}
                        · imported: {summary(file.imported.result)}{skippedText(file.imported.result) ? `; skipped ${skippedText(file.imported.result)}` : ""}
                    {:else if file.usable}
                        · not imported yet
                    {:else}
                        · not a listing TubeSorter can read (the name must end in .txt, .list, .log or .jsonl)
                    {/if}
                </span>
            </div>
            {#if file.usable}
                <button class="button" type="button" on:click={() => importFile(file.name)} disabled={Boolean(busyFile)}>
                    {busyFile === file.name ? "Importing…" : file.imported ? "Import again" : "Import"}
                </button>
            {/if}
        </article>
    {/each}
</section>

<style>
    .saved-names { display: grid; gap: 8px; margin-top: 8px; padding: 12px; border: 1px solid var(--line-soft); background: var(--page-deep); font-size: 12px; }
    .saved-names header { display: flex; flex-wrap: wrap; align-items: baseline; gap: 4px 12px; }
    .saved-names h3 { margin: 0; font-size: 14px; }
    .saved-names header span { color: var(--text-muted); }
    .saved-names p { margin: 0; line-height: 1.5; }
    .saved-names article { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px; padding: 8px; background: var(--surface); }
    .saved-names article div { display: grid; min-width: 0; flex: 1 1 220px; gap: 2px; }
    .saved-names article strong { overflow-wrap: anywhere; }
    .saved-names article span { color: var(--text-muted); overflow-wrap: anywhere; }
    .saved-names__failure { color: var(--danger); }
    .saved-names__notice { color: var(--success); }
    .saved-names__empty { color: var(--text-muted); }
    @media (max-width: 640px) {
        .saved-names article :global(.button) { min-height: 40px; }
    }
</style>
