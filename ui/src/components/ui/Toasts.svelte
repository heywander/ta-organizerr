<script lang="ts">
    import { dismissToast, toasts } from "../../lib/notify";
</script>

<div class="toasts" aria-live="polite" aria-relevant="additions">
    {#each $toasts as toast (toast.id)}
        <div
            class="toast"
            data-tone={toast.tone}
            role={toast.tone === "error" ? "alert" : "status"}
        >
            <span class="toast__message">
                {toast.message}
                {#if toast.link}
                    <a href={toast.link.href}>{toast.link.label}</a>
                {/if}
            </span>
            <button
                type="button"
                class="toast__close"
                aria-label="Dismiss message"
                on:click={() => dismissToast(toast.id)}
            >
                <i class="bi bi-x-lg" aria-hidden="true"></i>
            </button>
        </div>
    {/each}
</div>

<style>
    .toasts {
        position: fixed;
        right: max(12px, env(safe-area-inset-right));
        bottom: calc(max(12px, env(safe-area-inset-bottom)) + var(--bottom-bar, 0px));
        z-index: 200;
        display: grid;
        width: min(380px, calc(100vw - 24px));
        gap: 6px;
        pointer-events: none;
    }

    .toast {
        display: flex;
        align-items: flex-start;
        gap: 8px;
        padding: 9px 8px 9px 11px;
        border: 1px solid var(--line);
        border-left: 3px solid var(--accent);
        background: var(--surface-raised);
        box-shadow: 0 4px 14px rgb(0 0 0 / 35%);
        color: var(--text);
        font-size: 12px;
        line-height: 1.45;
        pointer-events: auto;
    }

    .toast[data-tone="success"] { border-left-color: var(--success); }
    .toast[data-tone="warning"] { border-left-color: var(--warning); }
    .toast[data-tone="error"] { border-left-color: var(--danger); }

    .toast__message {
        min-width: 0;
        flex: 1;
        overflow-wrap: anywhere;
        white-space: pre-line;
    }

    .toast__message a {
        margin-left: 4px;
        color: var(--accent-strong);
    }

    .toast__close {
        display: grid;
        width: 24px;
        height: 24px;
        flex: 0 0 auto;
        padding: 0;
        place-items: center;
        border: 0;
        background: transparent;
        color: var(--text-muted);
        cursor: pointer;
        font-size: 11px;
    }

    .toast__close:hover { color: var(--text); }

    @media (max-width: 760px) {
        .toast__close { width: 40px; height: 40px; }
    }
</style>
