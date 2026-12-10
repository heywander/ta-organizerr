<script lang="ts">
    import { onMount } from "svelte";
    import { rememberOpen, rememberedOpen } from "../../lib/uiState";

    /** A panel that folds down to its title. */
    export let title: string;
    export let icon = "";
    /** Short text beside the title, useful while the panel is closed. */
    export let note = "";
    /** Names the panel so its state is remembered; leave empty to not remember. */
    export let id = "";
    export let open = false;

    let ready = false;

    onMount(() => {
        if (id) open = rememberedOpen(`panel.${id}`, open);
        ready = true;
    });

    function handleToggle(event: Event) {
        open = (event.currentTarget as HTMLDetailsElement).open;
        if (ready && id) rememberOpen(`panel.${id}`, open);
    }
</script>

<details class="panel collapsible" {open} on:toggle={handleToggle}>
    <summary class="panel-header">
        <span class="section-title">
            {#if icon}<i class={`bi ${icon}`} aria-hidden="true"></i>{/if}
            {title}
        </span>
        {#if note}<span class="collapsible__note">{note}</span>{/if}
        <i class="bi bi-chevron-down collapsible__chevron" aria-hidden="true"></i>
    </summary>
    {#if open}
        <div class="collapsible__body">
            <slot />
        </div>
    {/if}
</details>

<style>
    .collapsible > summary {
        cursor: pointer;
        list-style: none;
        user-select: none;
    }

    .collapsible > summary::-webkit-details-marker { display: none; }

    .collapsible:not([open]) > summary { border-bottom: 0; }

    .collapsible > summary:hover { background: var(--surface-hover); }

    .collapsible__note {
        min-width: 0;
        flex: 1;
        overflow: hidden;
        color: var(--text-muted);
        font-size: 11px;
        text-align: right;
        text-overflow: ellipsis;
        white-space: nowrap;
    }

    .collapsible__chevron {
        flex: 0 0 auto;
        color: var(--text-muted);
        font-size: 11px;
        transition: transform 120ms ease;
    }

    .collapsible[open] .collapsible__chevron { transform: rotate(180deg); }

    @media (max-width: 760px) {
        .collapsible > summary { min-height: 44px; }
    }
</style>
