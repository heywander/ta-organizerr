<script lang="ts">
    import HelpNote from "./HelpNote.svelte";

    export let title: string;
    export let icon = "";
    /** One line saying what the page is for. Longer text goes in the help slot. */
    export let summary = "";
    /** Names the help note so its open or closed state can be remembered. */
    export let helpId = "";
</script>

<header class="page-header">
    <div class="page-header__row">
        <div class="page-header__title">
            <h1>
                {#if icon}<i class={`bi ${icon}`} aria-hidden="true"></i>{/if}
                {title}
            </h1>
            {#if summary}<p>{summary}</p>{/if}
        </div>
        {#if $$slots.status}
            <div class="page-header__status"><slot name="status" /></div>
        {/if}
        {#if $$slots.actions}
            <div class="page-header__actions"><slot name="actions" /></div>
        {/if}
    </div>
    {#if $$slots.help}
        <HelpNote id={helpId || title}><slot name="help" /></HelpNote>
    {/if}
</header>

<style>
    .page-header {
        display: grid;
        gap: 4px;
        padding: 10px 12px;
        border: 1px solid var(--line-soft);
        background: var(--surface);
    }

    .page-header__row {
        display: flex;
        min-height: 36px;
        flex-wrap: wrap;
        align-items: center;
        gap: 8px 16px;
    }

    .page-header__title {
        min-width: 0;
        flex: 1 1 260px;
    }

    h1 {
        display: flex;
        align-items: center;
        gap: 8px;
        margin: 0;
        color: var(--text);
        font-size: 15px;
        font-weight: 700;
    }

    p {
        margin: 3px 0 0;
        color: var(--text-muted);
        font-size: 11px;
    }

    .page-header__status {
        display: inline-flex;
        align-items: center;
        gap: 7px;
        color: var(--text-muted);
        font-size: 11px;
    }

    .page-header__actions {
        display: flex;
        flex-wrap: wrap;
        align-items: center;
        gap: 6px;
    }

    @media (max-width: 560px) {
        .page-header__actions {
            width: 100%;
        }

        .page-header__actions :global(.button),
        .page-header__actions :global(.button-primary) {
            flex: 1 1 auto;
        }
    }
</style>
