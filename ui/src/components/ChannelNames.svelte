<script lang="ts">
    import { onMount } from "svelte";

    type ChannelIdentity = {
        channel_id: string;
        display_name: string;
        provenance: string;
        designation: string;
        folder: string | null;
        folder_name: string | null;
        renamed: boolean;
        can_apply_name: boolean;
        apply_blocked_reason: string | null;
        disambiguated: boolean;
        shares_name: boolean;
        hidden: boolean;
        previous_names: string[];
    };

    let channels: ChannelIdentity[] = [];
    let policy = "pin";
    let loading = true;
    let error: string | null = null;
    let notice: string | null = null;
    let applying = new Set<string>();
    let showAll = false;
    let filter = "";

    async function readResponse(res: Response): Promise<any> {
        const body = await res.json().catch(() => ({}));
        if (res.status === 401) {
            window.location.href = "/login";
            throw new Error("Your session expired.");
        }
        if (!res.ok) {
            throw new Error(body.error || `Request failed with status ${res.status}`);
        }
        return body;
    }

    async function load() {
        loading = true;
        error = null;
        try {
            const data = await readResponse(await fetch("/api/channels/identities"));
            channels = Array.isArray(data.channels) ? data.channels : [];
            policy = data.rename_policy || "pin";
        } catch (caught) {
            error = caught instanceof Error ? caught.message : String(caught);
        } finally {
            loading = false;
        }
    }

    async function applyName(channel: ChannelIdentity) {
        if (applying.has(channel.channel_id)) return;
        if (
            !confirm(
                `Move this channel to its new name?\n\n${channel.folder}\n→ ${channel.display_name}\n\nThe next scan re-links its videos under the new folder and removes the old links. Downloads are not changed. Media servers will see it as a new folder.`,
            )
        )
            return;
        applying = new Set(applying).add(channel.channel_id);
        error = null;
        notice = null;
        try {
            const result = await readResponse(
                await fetch(
                    `/api/channels/identities/${encodeURIComponent(channel.channel_id)}/apply-name`,
                    { method: "POST" },
                ),
            );
            notice = `${channel.display_name} will be stored as "${result.component}" after the next scan. Run a scan to apply it now.`;
            await load();
        } catch (caught) {
            error = caught instanceof Error ? caught.message : String(caught);
        } finally {
            const next = new Set(applying);
            next.delete(channel.channel_id);
            applying = next;
        }
    }

    $: attention = channels.filter((channel) => channel.renamed || channel.shares_name);
    $: renamedCount = channels.filter((channel) => channel.renamed).length;
    $: sharedCount = channels.filter((channel) => channel.shares_name).length;
    $: needle = filter.trim().toLowerCase();
    $: visible = (showAll ? channels : attention).filter(
        (channel) =>
            !needle ||
            channel.display_name.toLowerCase().includes(needle) ||
            channel.channel_id.toLowerCase().includes(needle) ||
            (channel.folder || "").toLowerCase().includes(needle) ||
            channel.previous_names.some((name) => name.toLowerCase().includes(needle)),
    );

    onMount(load);
</script>

<section class="panel channel-names" aria-labelledby="channel-names-title">
    <div class="panel-header">
        <div>
            <h2 class="section-title" id="channel-names-title">
                <i class="bi bi-person-vcard" aria-hidden="true"></i>
                Channel names
            </h2>
            <p class="section-description">
                Every channel folder belongs to one channel ID. Channels that share a name
                get separate folders, and a renamed channel
                {policy === "follow"
                    ? "is re-linked under its new name automatically."
                    : "keeps its folder until you apply the new name."}
            </p>
        </div>
        <button class="button" type="button" on:click={load} disabled={loading}>
            <i class="bi bi-arrow-clockwise" aria-hidden="true"></i>
            {loading ? "Loading…" : "Refresh"}
        </button>
    </div>

    <div class="channel-names__summary">
        <span><strong>{renamedCount}</strong> renamed upstream</span>
        <span><strong>{sharedCount}</strong> sharing a name</span>
        <span><strong>{channels.length}</strong> channel IDs known</span>
        <label class="channel-names__toggle">
            <input type="checkbox" bind:checked={showAll} />
            Show every channel
        </label>
        <input
            class="channel-names__filter"
            type="search"
            bind:value={filter}
            placeholder="Filter by name, folder, or ID"
            aria-label="Filter channels"
        />
    </div>

    {#if error}
        <div class="notice notice--error" role="alert">{error}</div>
    {/if}
    {#if notice}
        <div class="notice" role="status">{notice}</div>
    {/if}

    <div class="channel-names__list" aria-busy={loading}>
        {#if loading && channels.length === 0}
            <div class="channel-names__empty">Loading channels…</div>
        {:else if visible.length === 0}
            <div class="channel-names__empty">
                {#if channels.length === 0}
                    No channels are known yet. Run a scan first.
                {:else if showAll || needle}
                    No channels match.
                {:else}
                    No renamed or same-named channels. Nothing needs attention.
                {/if}
            </div>
        {:else}
            {#each visible as channel (channel.channel_id)}
                <article class="channel-row" class:channel-row--renamed={channel.renamed}>
                    <div class="channel-row__main">
                        <strong>{channel.display_name}</strong>
                        <code>{channel.channel_id}</code>
                        <div class="channel-row__tags">
                            {#if channel.renamed}<span class="tag tag--warn">Renamed upstream</span>{/if}
                            {#if channel.shares_name}<span class="tag">Shares its name</span>{/if}
                            {#if channel.hidden}<span class="tag">Hidden</span>{/if}
                            {#if channel.provenance === "recovered"}<span class="tag">Recovered</span>{/if}
                            {#if channel.designation && channel.designation !== "none"}<span class="tag">{channel.designation}</span>{/if}
                        </div>
                    </div>
                    <dl class="channel-row__facts">
                        <div>
                            <dt>Folder</dt>
                            <dd><code>{channel.folder || "Assigned on the next scan"}</code></dd>
                        </div>
                        {#if channel.renamed}
                            <div>
                                <dt>Folder was named for</dt>
                                <dd>{channel.folder_name}</dd>
                            </div>
                        {/if}
                        {#if channel.previous_names.length > 0}
                            <div>
                                <dt>Earlier names</dt>
                                <dd>{channel.previous_names.join(", ")}</dd>
                            </div>
                        {/if}
                    </dl>
                    {#if channel.renamed}
                        <div class="channel-row__action">
                            {#if channel.can_apply_name}
                                <button
                                    class="button-primary"
                                    type="button"
                                    on:click={() => applyName(channel)}
                                    disabled={applying.has(channel.channel_id)}
                                >
                                    <i class="bi bi-arrow-right-circle" aria-hidden="true"></i>
                                    {applying.has(channel.channel_id) ? "Applying…" : "Use new name"}
                                </button>
                            {:else}
                                <span class="channel-row__blocked">
                                    <i class="bi bi-shield-lock" aria-hidden="true"></i>
                                    {channel.apply_blocked_reason || "The folder name is fixed."}
                                </span>
                            {/if}
                        </div>
                    {/if}
                </article>
            {/each}
        {/if}
    </div>
</section>

<style>
    .channel-names__summary { display: flex; flex-wrap: wrap; align-items: center; gap: 10px 16px; padding: 8px 10px; border-bottom: 1px solid var(--line-soft); color: var(--text-muted); font-size: 11px; }
    .channel-names__summary strong { color: var(--text); }
    .channel-names__toggle { display: inline-flex; align-items: center; gap: 6px; cursor: pointer; }
    .channel-names__filter { flex: 1 1 180px; min-width: 0; min-height: 30px; padding: 4px 8px; border: 1px solid var(--line); border-radius: 0; background: var(--page-deep); color: var(--text); font: inherit; font-size: 11px; }
    .channel-names :global(.notice) { margin: 8px 10px 0; }
    .channel-names__list { display: grid; max-height: 420px; overflow-y: auto; }
    .channel-names__empty { padding: 22px 10px; color: var(--text-muted); font-size: 11px; text-align: center; }
    .channel-row { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1.4fr) auto; align-items: center; gap: 10px; padding: 8px 10px; border-bottom: 1px solid var(--line-soft); background: var(--surface); }
    .channel-row:last-child { border-bottom: 0; }
    .channel-row--renamed { border-left: 3px solid var(--warning); }
    .channel-row__main { display: grid; gap: 2px; min-width: 0; }
    .channel-row__main strong { color: var(--text); font-size: 12px; overflow-wrap: anywhere; }
    .channel-row code { color: var(--text-muted); font-size: 10px; overflow-wrap: anywhere; }
    .channel-row__tags { display: flex; flex-wrap: wrap; gap: 4px; margin-top: 2px; }
    .tag { padding: 1px 5px; border: 1px solid var(--line); color: var(--text-soft); font-size: 9px; font-weight: 700; text-transform: uppercase; letter-spacing: .03em; }
    .tag--warn { border-color: var(--warning); color: var(--warning); }
    .channel-row__facts { display: grid; gap: 3px; margin: 0; min-width: 0; }
    .channel-row__facts div { display: grid; grid-template-columns: 118px minmax(0, 1fr); gap: 6px; }
    .channel-row__facts dt { color: var(--text-muted); font-size: 9px; font-weight: 700; text-transform: uppercase; letter-spacing: .04em; }
    .channel-row__facts dd { margin: 0; color: var(--text-soft); font-size: 11px; overflow-wrap: anywhere; }
    .channel-row__facts dd code { color: var(--text-soft); font-size: 11px; }
    .channel-row__blocked { display: inline-flex; align-items: center; gap: 5px; color: var(--text-muted); font-size: 10px; }

    @media (max-width: 760px) {
        .channel-row { grid-template-columns: minmax(0, 1fr); }
        .channel-row__facts div { grid-template-columns: minmax(0, 1fr); gap: 1px; }
        .channel-row__action :global(button) { width: 100%; min-height: 44px; }
        .channel-names__filter { min-height: 44px; font-size: 16px; flex-basis: 100%; }
        .channel-names__list { max-height: none; }
    }
</style>
