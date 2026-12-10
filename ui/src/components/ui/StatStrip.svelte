<script lang="ts">
    import { createEventDispatcher } from "svelte";

    type Stat = {
        id: string;
        label: string;
        value: string | number;
        tone?: "" | "danger" | "warning" | "success";
        title?: string;
    };

    export let items: Stat[] = [];
    /** When true each tile is a button and `selected` marks the chosen one. */
    export let selectable = false;
    export let selected: string | null = null;
    export let label = "Summary";

    const dispatch = createEventDispatcher<{ select: string }>();
</script>

{#if selectable}
    <div class="stat-strip" role="group" aria-label={label}>
        {#each items as item (item.id)}
            <button
                type="button"
                class="stat"
                data-tone={item.tone || undefined}
                aria-pressed={selected === item.id}
                title={item.title}
                on:click={() => dispatch("select", item.id)}
            >
                <span class="stat__label">{item.label}</span>
                <span class="stat__value">{item.value}</span>
            </button>
        {/each}
    </div>
{:else}
    <dl class="stat-strip" aria-label={label}>
        {#each items as item (item.id)}
            <div class="stat" data-tone={item.tone || undefined} title={item.title}>
                <dt class="stat__label">{item.label}</dt>
                <dd class="stat__value">{item.value}</dd>
            </div>
        {/each}
    </dl>
{/if}

<style>
    .stat-strip {
        display: grid;
        grid-template-columns: repeat(auto-fit, minmax(112px, 1fr));
        gap: 1px;
        margin: 0;
        border: 1px solid var(--line-soft);
        background: var(--line-soft);
    }

    .stat {
        display: grid;
        gap: 2px;
        min-width: 0;
        margin: 0;
        padding: 8px 10px;
        border: 0;
        border-bottom: 2px solid transparent;
        border-radius: 0;
        background: var(--surface);
        color: inherit;
        font: inherit;
        text-align: left;
    }

    button.stat { cursor: pointer; }
    button.stat:hover { background: var(--surface-hover); }

    button.stat[aria-pressed="true"] {
        border-bottom-color: var(--accent);
        background: var(--surface-selected);
    }

    .stat__label {
        overflow: hidden;
        color: var(--text-muted);
        font-size: 9px;
        font-weight: 700;
        letter-spacing: 0.04em;
        text-overflow: ellipsis;
        text-transform: uppercase;
        white-space: nowrap;
    }

    .stat__value {
        margin: 0;
        color: var(--text);
        font-size: 16px;
        font-weight: 700;
        overflow-wrap: anywhere;
    }

    .stat[data-tone="danger"] .stat__value { color: var(--danger); }
    .stat[data-tone="warning"] .stat__value { color: var(--warning); }
    .stat[data-tone="success"] .stat__value { color: var(--success); }

    @media (max-width: 760px) {
        .stat-strip { grid-template-columns: repeat(auto-fit, minmax(96px, 1fr)); }
        button.stat { min-height: 52px; }
        .stat__label { white-space: normal; }
    }
</style>
