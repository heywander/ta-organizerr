<script lang="ts">
    import { onMount } from "svelte";
    import { rememberOpen, rememberedOpen } from "../../lib/uiState";

    /** Names the note so its open or closed state can be remembered. */
    export let id: string;
    export let label = "How this works";

    let open = false;
    let ready = false;

    onMount(() => {
        open = rememberedOpen(`help.${id}`, false);
        ready = true;
    });

    function handleToggle(event: Event) {
        open = (event.currentTarget as HTMLDetailsElement).open;
        if (ready) rememberOpen(`help.${id}`, open);
    }
</script>

<details class="help-note" {open} on:toggle={handleToggle}>
    <summary>
        <i class="bi bi-question-circle" aria-hidden="true"></i>
        {label}
    </summary>
    <div class="help-note__body">
        <slot />
    </div>
</details>

<style>
    .help-note {
        color: var(--text-soft);
        font-size: 11px;
    }

    .help-note > summary {
        display: inline-flex;
        min-height: 24px;
        align-items: center;
        gap: 6px;
        color: var(--text-muted);
        cursor: pointer;
        font-weight: 600;
        list-style: none;
        user-select: none;
    }

    .help-note > summary::-webkit-details-marker { display: none; }

    .help-note > summary::after {
        content: "▸";
        font-size: 10px;
    }

    .help-note[open] > summary::after { content: "▾"; }

    .help-note > summary:hover { color: var(--text); }

    .help-note__body {
        display: grid;
        max-width: 78ch;
        gap: 6px;
        margin-top: 4px;
        padding: 8px 10px;
        border-left: 2px solid var(--line);
        background: var(--page-deep);
        line-height: 1.5;
    }

    .help-note__body :global(p),
    .help-note__body :global(ul) {
        margin: 0;
    }

    .help-note__body :global(ul) {
        padding-left: 18px;
    }

    @media (max-width: 760px) {
        .help-note { font-size: 12px; }
        .help-note > summary { min-height: 40px; }
    }
</style>
