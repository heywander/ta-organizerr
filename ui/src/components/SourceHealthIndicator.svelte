<script lang="ts">
    import { onDestroy, onMount } from "svelte";
    import {
        SOURCE_HEALTH_CHANGED_EVENT,
        type SourceHealthOverview,
    } from "../lib/sourceHealth";

    const ACTIVE_POLL_MS = 10000;
    const IDLE_POLL_MS = 60000;

    let overview: SourceHealthOverview | null = null;
    let timer: ReturnType<typeof setTimeout> | null = null;
    let destroyed = false;

    async function load() {
        if (document.visibilityState === "hidden") {
            schedule();
            return;
        }
        try {
            // Plain fetch: a badge must never redirect the page on a 401.
            const response = await fetch("/api/source-health/overview");
            if (response.ok) overview = await response.json();
        } catch {
            // Offline or mid-restart: keep showing the last known state.
        } finally {
            schedule();
        }
    }

    function schedule() {
        if (destroyed) return;
        if (timer) clearTimeout(timer);
        const active = overview && overview.redownloading > 0;
        timer = setTimeout(load, active ? ACTIVE_POLL_MS : IDLE_POLL_MS);
    }

    function handleVisibility() {
        if (document.visibilityState === "visible") void load();
    }

    function refresh() {
        void load();
    }

    $: bad = overview?.bad ?? 0;
    $: review = overview?.needs_review ?? 0;
    $: redownloading = overview?.redownloading ?? 0;
    $: storage = Boolean(overview?.storage_problem);
    $: channelsGone = overview?.channels_gone ?? 0;
    $: channelsBack = overview?.channels_back ?? 0;
    $: fileItems = bad + review + redownloading > 0 || storage;
    $: visible = fileItems || channelsGone + channelsBack > 0;
    $: label = [
        storage ? "storage problem" : "",
        bad > 0 ? `${bad} will not play` : "",
        review > 0 ? `${review} to review` : "",
        redownloading > 0 ? `${redownloading} re-downloading` : "",
        channelsGone > 0 ? `${channelsGone} ${channelsGone === 1 ? "channel" : "channels"} gone` : "",
        channelsBack > 0 ? `${channelsBack} ${channelsBack === 1 ? "channel" : "channels"} back` : "",
    ]
        .filter(Boolean)
        .join(" · ");
    $: calm = !storage && bad + review + channelsGone + channelsBack === 0;
    // With nothing wrong on the file side, go straight to the channels.
    $: target = fileItems ? "/health" : "/health/availability";

    onMount(() => {
        void load();
        document.addEventListener("visibilitychange", handleVisibility);
        window.addEventListener(SOURCE_HEALTH_CHANGED_EVENT, refresh);
    });

    onDestroy(() => {
        destroyed = true;
        if (timer) clearTimeout(timer);
        if (typeof document !== "undefined") {
            document.removeEventListener("visibilitychange", handleVisibility);
            window.removeEventListener(SOURCE_HEALTH_CHANGED_EVENT, refresh);
        }
    });
</script>

{#if visible}
    <a
        class="health-indicator"
        class:health-indicator--calm={calm}
        href={target}
        aria-label={`Health: ${label}. Open the Health page.`}
        title={`Health: ${label}.`}
    >
        {#if calm}
            <i class="bi bi-arrow-repeat spin" aria-hidden="true"></i>
        {:else}
            <i class="bi bi-heart-pulse" aria-hidden="true"></i>
        {/if}
        <span>{label}</span>
    </a>
{/if}

<style>
    .health-indicator { display: inline-flex; flex: 0 0 auto; align-items: center; gap: 6px; min-height: 28px; padding: 3px 8px; border: 1px solid var(--danger); color: var(--text); background: var(--surface-raised, var(--surface)); font-size: 11px; font-weight: 600; text-decoration: none; white-space: nowrap; }
    .health-indicator:hover { background: var(--surface-hover, var(--surface)); }
    .health-indicator:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
    .health-indicator i { color: var(--danger); }
    .health-indicator--calm { border-color: var(--accent); }
    .health-indicator--calm i { color: var(--accent); }
    .spin { display: inline-block; animation: health-indicator-spin 1.4s linear infinite; }
    @keyframes health-indicator-spin { to { transform: rotate(360deg); } }
    @media (prefers-reduced-motion: reduce) { .spin { animation: none; } }
    @media (max-width: 600px) {
        .health-indicator { min-height: 36px; }
    }
</style>
