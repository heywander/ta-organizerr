<script lang="ts">
    import { createEventDispatcher, onMount, onDestroy } from "svelte";
    import SavedNamesPanel from "./SavedNamesPanel.svelte";

    type SourceChannel = {
        source_channel_id: string;
        case_id: string | null;
        target_channel_name: string | null;
        target_component: string | null;
        tracked_videos: number;
        /** Suggested video names waiting for this channel, from any source. */
        names_on_file?: number;
        /** A name for the folder before it has an investigation. */
        known_name?: string | null;
    };

    const dispatch = createEventDispatcher<{ select: { channelId: string } }>();
    let channels: SourceChannel[] = [];
    let selectedId = "";
    let search = "";
    let loading = true;
    let error: string | null = null;
    let controller: AbortController | null = null;

    $: filteredChannels = channels.filter((channel) =>
        `${channel.source_channel_id} ${channel.target_channel_name || ""} ${channel.known_name || ""}`
            .toLowerCase().includes(search.trim().toLowerCase()),
    );
    $: selectedChannel = filteredChannels.find(
        (channel) => channel.source_channel_id === selectedId,
    );

    async function loadChannels() {
        controller?.abort();
        controller = new AbortController();
        loading = true;
        error = null;
        try {
            const response = await fetch("/api/recovery/channel-cases/source-channels", {
                signal: controller.signal,
            });
            if (response.status === 401) {
                window.location.href = "/login";
                return;
            }
            const body = await response.json();
            if (!response.ok) throw new Error(body.error || "Could not list download folders.");
            channels = body.channels;
            if (!channels.some((channel) => channel.source_channel_id === selectedId)) selectedId = "";
        } catch (value) {
            if (value instanceof Error && value.name === "AbortError") return;
            error = value instanceof Error ? value.message : String(value);
            channels = [];
        } finally {
            loading = false;
        }
    }

    onMount(() => { void loadChannels(); });
    onDestroy(() => controller?.abort());
</script>

<section class="source-channel-picker" aria-labelledby="rebuild-channels-title" aria-busy={loading}>
    <h2 id="rebuild-channels-title" class="sr-only">Choose a channel folder</h2>

    <div class="inventory-status">
        <span aria-live="polite">{loading ? "Reading channel folders…" : `${channels.length} channel folders found`}</span>
        <button type="button" on:click={loadChannels} disabled={loading}>Refresh folders</button>
    </div>

    {#if error}
        <p class="picker-error" role="alert">{error}</p>
    {/if}

    <label for="rebuild-channel-search">Filter by channel ID or saved name</label>
    <input id="rebuild-channel-search" type="search" bind:value={search} placeholder="UC… or a saved channel name" />

    <label for="rebuild-source-channel">Channel folder in downloads</label>
    <select id="rebuild-source-channel" bind:value={selectedId} disabled={loading || filteredChannels.length === 0}>
        <option value="">Choose a channel folder</option>
        {#each filteredChannels as channel (channel.source_channel_id)}
            <option value={channel.source_channel_id}>
                {channel.source_channel_id}{channel.target_component ? ` · ${channel.target_component}` : channel.known_name ? ` · ${channel.known_name}` : ""}{channel.names_on_file ? ` · ${channel.names_on_file} names on file` : ""}
            </option>
        {/each}
    </select>

    {#if !loading && !error && channels.length === 0}
        <p>No channel folders found. Check that your TubeArchivist downloads are mounted as the source directory. Channel folders must use the original UC… ID.</p>
    {:else if !loading && channels.length > 0 && filteredChannels.length === 0}
        <p>No folders match this filter.</p>
    {/if}

    {#if selectedChannel}
        <div class="selected-source">
            <code>{selectedChannel.source_channel_id}</code>
            {#if selectedChannel.case_id}
                <p>A saved investigation exists for {selectedChannel.target_component}. Continue it to review videos or repair published links.</p>
            {:else}
                <p>Next, enter the channel name or look it up on YouTube or Wayback. Inspect the files and review the link plan before publishing.</p>
            {/if}
            {#if selectedChannel.names_on_file}
                <p>{selectedChannel.names_on_file} video {selectedChannel.names_on_file === 1 ? "name is" : "names are"} on file for this channel. The investigation offers them; nothing is renamed until you accept them.</p>
            {/if}
            {#if selectedChannel.tracked_videos > 0}
                <p>{selectedChannel.tracked_videos} {selectedChannel.tracked_videos === 1 ? "video already has a library record" : "videos already have library records"}. Recovery discovers files without an existing library owner.</p>
            {/if}
        </div>
    {/if}

    <button class="rebuild-action" type="button" disabled={loading || !selectedChannel} on:click={() => selectedChannel && dispatch("select", { channelId: selectedChannel.source_channel_id })}>
        {selectedChannel?.case_id ? "Resume channel recovery" : "Name and rebuild channel"}
    </button>

    <SavedNamesPanel on:imported={loadChannels} />
</section>

<style>
    .source-channel-picker { display: grid; height: 100%; min-height: 0; align-content: start; gap: 12px; max-width: 760px; margin: 0 auto; overflow-y: auto; padding: 20px; color: var(--text); font-size: 13px; }
    h3 { margin: 0 0 10px; font-size: 18px; }
    p { margin: 0; line-height: 1.6; }
    label { font-weight: 700; }
    input, select, button { box-sizing: border-box; min-height: 38px; padding: 8px; color: var(--text); background: var(--surface); border: 1px solid var(--line); font: inherit; }
    input, select { width: 100%; min-width: 0; }
    input:focus-visible, select:focus-visible, button:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
    button { cursor: pointer; }
    button:disabled { cursor: not-allowed; opacity: .5; }
    .inventory-status { display: flex; align-items: center; flex-wrap: wrap; justify-content: space-between; gap: 10px; }
    .selected-source { display: grid; gap: 8px; padding: 12px; border: 1px solid var(--line); }
    code { overflow-wrap: anywhere; }
    .rebuild-action { color: var(--page-deep); background: var(--accent); font-weight: 700; }
    .layout-help { color: var(--text-muted); }
    .picker-error { color: var(--danger, #f4a69d); }
    @media (max-width: 640px) { .source-channel-picker { padding: 12px; } }
</style>
