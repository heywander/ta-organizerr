<script lang="ts">
    import { onDestroy, onMount } from "svelte";
    import {
        fetchRecoveryJobOverview,
        RECOVERY_JOBS_SEEN_EVENT,
        unseenFinished,
        type RecoveryJobOverview,
    } from "../lib/recoveryJobs";

    const ACTIVE_POLL_MS = 8000;
    const IDLE_POLL_MS = 45000;

    let overview: RecoveryJobOverview | null = null;
    let unseen = 0;
    let unseenProblems = 0;
    let timer: ReturnType<typeof setTimeout> | null = null;
    let destroyed = false;

    function recount() {
        if (!overview) return;
        const fresh = unseenFinished(overview);
        unseen = fresh.length;
        unseenProblems = fresh.filter((job) =>
            ["failed", "interrupted", "partial"].includes(job.status),
        ).length;
    }

    async function load() {
        if (document.visibilityState === "hidden") {
            schedule();
            return;
        }
        try {
            overview = await fetchRecoveryJobOverview();
            recount();
        } catch {
            // A failed poll (offline, expired session) just leaves the last state.
        } finally {
            schedule();
        }
    }

    function schedule() {
        if (destroyed) return;
        if (timer) clearTimeout(timer);
        const active = overview && overview.running_count + overview.queued_count > 0;
        timer = setTimeout(load, active ? ACTIVE_POLL_MS : IDLE_POLL_MS);
    }

    function handleVisibility() {
        if (document.visibilityState === "visible") void load();
    }

    $: running = overview?.running_count ?? 0;
    $: queued = overview?.queued_count ?? 0;
    $: visible = running + queued + unseen > 0;
    $: label = [
        running > 0 ? `${running} running` : "",
        queued > 0 ? `${queued} queued` : "",
        unseen > 0 ? `${unseen} finished` : "",
    ]
        .filter(Boolean)
        .join(" · ");
    $: description =
        unseenProblems > 0
            ? `Recovery jobs: ${label}. ${unseenProblems} stopped early.`
            : `Recovery jobs: ${label}.`;

    onMount(() => {
        void load();
        document.addEventListener("visibilitychange", handleVisibility);
        window.addEventListener(RECOVERY_JOBS_SEEN_EVENT, recount);
    });

    onDestroy(() => {
        destroyed = true;
        if (timer) clearTimeout(timer);
        if (typeof document !== "undefined") {
            document.removeEventListener("visibilitychange", handleVisibility);
            window.removeEventListener(RECOVERY_JOBS_SEEN_EVENT, recount);
        }
    });
</script>

{#if visible}
    <a
        class="jobs-indicator"
        class:jobs-indicator--done={unseen > 0 && running + queued === 0}
        class:jobs-indicator--problem={unseenProblems > 0}
        href="/recovery?tab=jobs"
        aria-label={`${description} Open recovery jobs.`}
        title={description}
    >
        {#if running > 0}
            <i class="bi bi-arrow-repeat spin" aria-hidden="true"></i>
        {:else if queued > 0}
            <i class="bi bi-hourglass-split" aria-hidden="true"></i>
        {:else}
            <i class="bi bi-check2-circle" aria-hidden="true"></i>
        {/if}
        <span>{label}</span>
    </a>
{/if}

<style>
    .jobs-indicator { display: inline-flex; flex: 0 0 auto; align-items: center; gap: 6px; min-height: 28px; padding: 3px 8px; border: 1px solid var(--accent); color: var(--text); background: var(--surface-raised, var(--surface)); font-size: 11px; font-weight: 600; text-decoration: none; white-space: nowrap; }
    .jobs-indicator:hover { background: var(--surface-hover, var(--surface)); }
    .jobs-indicator:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
    .jobs-indicator i { color: var(--accent); }
    .jobs-indicator--done { border-color: var(--success); }
    .jobs-indicator--done i { color: var(--success); }
    .jobs-indicator--problem { border-color: var(--warning); }
    .jobs-indicator--problem i { color: var(--warning); }
    .spin { display: inline-block; animation: jobs-indicator-spin 1.4s linear infinite; }
    @keyframes jobs-indicator-spin { to { transform: rotate(360deg); } }
    @media (prefers-reduced-motion: reduce) { .spin { animation: none; } }
    @media (max-width: 600px) {
        .jobs-indicator { min-height: 36px; }
    }
</style>
