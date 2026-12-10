<script lang="ts">
    import { createEventDispatcher, onDestroy, onMount } from "svelte";
    import {
        attentionLabel,
        fetchRecoveryJobOverview,
        markFinishedSeen,
        seenJobIds,
        type RecoveryJobCase,
        type RecoveryJobOverview,
    } from "../lib/recoveryJobs";

    const dispatch = createEventDispatcher<{
        open: { channelId: string };
        counts: { running: number; queued: number };
    }>();

    const ACTIVE_POLL_MS = 2500;
    const IDLE_POLL_MS = 15000;

    let overview: RecoveryJobOverview | null = null;
    let loading = true;
    let error: string | null = null;
    let busy = new Set<string>();
    let newlyFinished = new Set<string>();
    let timer: ReturnType<typeof setTimeout> | null = null;
    let destroyed = false;

    async function load() {
        try {
            const next = await fetchRecoveryJobOverview();
            if (destroyed) return;
            if (overview === null) {
                // Highlight what finished since the administrator last looked,
                // then record it as seen so the top-bar badge clears.
                const seen = seenJobIds();
                newlyFinished = new Set(
                    next.finished.filter((job) => !seen.has(job.job_id)).map((job) => job.job_id),
                );
            }
            overview = next;
            markFinishedSeen(next);
            dispatch("counts", { running: next.running_count, queued: next.queued_count });
            error = null;
        } catch (caught) {
            error = caught instanceof Error ? caught.message : String(caught);
        } finally {
            loading = false;
            schedule();
        }
    }

    function schedule() {
        if (destroyed) return;
        if (timer) clearTimeout(timer);
        const active = overview && overview.running_count + overview.queued_count > 0;
        timer = setTimeout(load, active ? ACTIVE_POLL_MS : IDLE_POLL_MS);
    }

    async function act(entry: RecoveryJobCase, path: string, body?: Record<string, unknown>) {
        const job = entry.job;
        if (!job || busy.has(job.job_id)) return;
        busy = new Set(busy).add(job.job_id);
        error = null;
        try {
            const response = await fetch(
                `/api/recovery/channel-cases/${encodeURIComponent(entry.case_id)}/jobs/${encodeURIComponent(job.job_id)}/${path}`,
                {
                    method: "POST",
                    headers: body ? { "Content-Type": "application/json" } : undefined,
                    body: body ? JSON.stringify(body) : undefined,
                },
            );
            const data = await response.json().catch(() => ({}));
            if (!response.ok) {
                throw new Error(data.error || `Request failed with status ${response.status}`);
            }
        } catch (caught) {
            error = caught instanceof Error ? caught.message : String(caught);
        } finally {
            const next = new Set(busy);
            next.delete(job.job_id);
            busy = next;
            await load();
        }
    }

    function cancel(entry: RecoveryJobCase) {
        const name = entry.target_channel_name;
        const message =
            entry.job?.status === "queued"
                ? `Remove ${name} from the queue? Nothing has been inspected yet, and it can be queued again later.`
                : `Stop the running job for ${name}? Finished inspection results are kept.`;
        if (confirm(message)) void act(entry, "cancel");
    }

    function percent(entry: RecoveryJobCase): number {
        const job = entry.job;
        if (!job || !job.total) return 0;
        return Math.max(0, Math.min(100, Math.round((job.current / job.total) * 100)));
    }

    function when(value?: string | null): string {
        if (!value) return "";
        const date = new Date(value);
        if (Number.isNaN(date.getTime())) return "";
        return date.toLocaleString(undefined, {
            month: "short", day: "numeric", hour: "2-digit", minute: "2-digit",
        });
    }

    function isActive(entry: RecoveryJobCase): boolean {
        return entry.attention === "running" || entry.attention === "queued";
    }

    $: cases = overview?.cases ?? [];
    $: active = cases.filter(isActive);
    $: others = cases.filter((entry) => !isActive(entry));
    $: queueLength = overview?.queued_count ?? 0;

    onMount(load);
    onDestroy(() => {
        destroyed = true;
        if (timer) clearTimeout(timer);
    });
</script>

<div class="recovery-jobs">
    <header class="recovery-jobs__header">
        <div>
            <h3>Recovery jobs</h3>
            <p>
                Inspections keep running on the server after you close this window.
                One channel is inspected at a time; the rest wait in order.
            </p>
        </div>
        <div class="recovery-jobs__totals" aria-live="polite">
            <span><strong>{overview?.running_count ?? 0}</strong> running</span>
            <span><strong>{queueLength}</strong> queued</span>
        </div>
    </header>

    {#if error}
        <div class="recovery-jobs__error" role="alert">{error}</div>
    {/if}

    {#if loading && !overview}
        <div class="recovery-jobs__empty">Loading jobs…</div>
    {:else if cases.length === 0}
        <div class="recovery-jobs__empty">
            <i class="bi bi-inbox" aria-hidden="true"></i>
            <strong>No channel investigations yet</strong>
            <span>Start one from Rebuild channels or Unindexed. It will appear here.</span>
        </div>
    {:else}
        {#if active.length > 0}
            <h4 class="recovery-jobs__group">Running and queued</h4>
            <ul class="recovery-jobs__list">
                {#each active as entry (entry.case_id)}
                    <li class="job-row" class:job-row--running={entry.attention === "running"}>
                        <div class="job-row__identity">
                            <strong>{entry.target_channel_name}</strong>
                            <code>{entry.source_channel_id}</code>
                        </div>
                        <div class="job-row__state">
                            <span class="job-badge" data-state={entry.attention}>
                                {#if entry.attention === "running"}<i class="bi bi-arrow-repeat spin" aria-hidden="true"></i>{/if}
                                {attentionLabel(entry)}
                            </span>
                            {#if entry.attention === "running" && entry.job}
                                <progress max={Math.max(1, entry.job.total)} value={entry.job.current}>{percent(entry)}%</progress>
                                <small>{entry.job.current} of {entry.job.total} · {percent(entry)}%</small>
                            {:else}
                                <small>{entry.counts.total} {entry.counts.total === 1 ? "video" : "videos"} waiting to be inspected</small>
                            {/if}
                        </div>
                        <div class="job-row__actions">
                            {#if entry.attention === "queued" && entry.job}
                                <button type="button" title="Run this channel next" aria-label={`Run ${entry.target_channel_name} next`} on:click={() => act(entry, "move", { direction: "top" })} disabled={busy.has(entry.job.job_id) || entry.job.queue_position === 1}><i class="bi bi-chevron-double-up" aria-hidden="true"></i></button>
                                <button type="button" title="Move up" aria-label={`Move ${entry.target_channel_name} up`} on:click={() => act(entry, "move", { direction: "up" })} disabled={busy.has(entry.job.job_id) || entry.job.queue_position === 1}><i class="bi bi-chevron-up" aria-hidden="true"></i></button>
                                <button type="button" title="Move down" aria-label={`Move ${entry.target_channel_name} down`} on:click={() => act(entry, "move", { direction: "down" })} disabled={busy.has(entry.job.job_id) || entry.job.queue_position === queueLength}><i class="bi bi-chevron-down" aria-hidden="true"></i></button>
                            {/if}
                            {#if entry.job}
                                <button type="button" on:click={() => cancel(entry)} disabled={busy.has(entry.job.job_id) || entry.job.status === "cancelling"}>
                                    <i class="bi bi-stop-circle" aria-hidden="true"></i>
                                    {entry.attention === "queued" ? "Remove" : "Stop"}
                                </button>
                            {/if}
                            <button class="job-row__open" type="button" on:click={() => dispatch("open", { channelId: entry.source_channel_id })}>
                                <i class="bi bi-box-arrow-in-right" aria-hidden="true"></i>
                                Open
                            </button>
                        </div>
                    </li>
                {/each}
            </ul>
        {/if}

        {#if others.length > 0}
            <h4 class="recovery-jobs__group">Investigations</h4>
            <ul class="recovery-jobs__list">
                {#each others as entry (entry.case_id)}
                    <li class="job-row" class:job-row--new={entry.job && newlyFinished.has(entry.job.job_id)} class:job-row--problem={entry.attention === "needs_restart"}>
                        <div class="job-row__identity">
                            <strong>{entry.target_channel_name}</strong>
                            <code>{entry.source_channel_id}</code>
                        </div>
                        <div class="job-row__state">
                            <span class="job-badge" data-state={entry.attention}>
                                {attentionLabel(entry)}
                                {#if entry.job && newlyFinished.has(entry.job.job_id)}<em>New</em>{/if}
                            </span>
                            <small>
                                {[
                                    `${entry.counts.organized} published`,
                                    `${entry.counts.remaining} remaining`,
                                    entry.counts.review > 0 ? `${entry.counts.review} need review` : "",
                                    entry.job?.completed_at ? `last job ${entry.job.status} ${when(entry.job.completed_at)}` : "",
                                ].filter(Boolean).join(" · ")}
                            </small>
                            {#if entry.attention === "needs_restart" && entry.job?.error}
                                <small class="job-row__error">{entry.job.error}</small>
                            {/if}
                        </div>
                        <div class="job-row__actions">
                            <button class="job-row__open" type="button" on:click={() => dispatch("open", { channelId: entry.source_channel_id })}>
                                <i class="bi bi-box-arrow-in-right" aria-hidden="true"></i>
                                {entry.attention === "needs_restart" ? "Open to restart" : "Open"}
                            </button>
                        </div>
                    </li>
                {/each}
            </ul>
        {/if}
    {/if}
</div>

<style>
    .recovery-jobs { display: grid; gap: 8px; padding: 10px; }
    .recovery-jobs__header { display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; padding: 10px; border: 1px solid var(--rule-dim, var(--line-soft)); background: var(--surface); }
    .recovery-jobs__header h3 { margin: 0; color: var(--text); font-size: 13px; }
    .recovery-jobs__header p { margin: 3px 0 0; color: var(--muted, var(--text-muted)); font-size: 11px; line-height: 1.45; }
    .recovery-jobs__totals { display: flex; flex: 0 0 auto; gap: 12px; color: var(--muted, var(--text-muted)); font-size: 11px; white-space: nowrap; }
    .recovery-jobs__totals strong { color: var(--text); font-size: 13px; }
    .recovery-jobs__error { padding: 8px 10px; border: 1px solid var(--danger-rule, #8b5a4e); color: var(--danger-text, #f0d7cf); font-size: 11px; }
    .recovery-jobs__empty { display: grid; justify-items: center; gap: 4px; padding: 34px 10px; color: var(--muted, var(--text-muted)); font-size: 11px; text-align: center; }
    .recovery-jobs__empty i { color: var(--accent); font-size: 20px; }
    .recovery-jobs__empty strong { color: var(--text); font-size: 12px; }
    .recovery-jobs__group { margin: 6px 0 0; color: var(--muted, var(--text-muted)); font-size: 9px; font-weight: 700; letter-spacing: .06em; text-transform: uppercase; }
    .recovery-jobs__list { display: grid; gap: 6px; margin: 0; padding: 0; list-style: none; }
    .job-row { display: grid; grid-template-columns: minmax(0, 1.1fr) minmax(0, 1.4fr) auto; align-items: center; gap: 10px; padding: 8px 10px; border: 1px solid var(--rule-dim, var(--line-soft)); background: var(--row, var(--surface-raised)); }
    .job-row--running { border-color: var(--accent); }
    .job-row--new { border-color: var(--success); }
    .job-row--problem { border-color: var(--warning); }
    .job-row__identity { display: grid; gap: 2px; min-width: 0; }
    .job-row__identity strong { color: var(--text); font-size: 12px; overflow-wrap: anywhere; }
    .job-row__identity code { color: var(--muted, var(--text-muted)); font-size: 9px; overflow-wrap: anywhere; }
    .job-row__state { display: grid; gap: 3px; min-width: 0; }
    .job-row__state small { color: var(--muted, var(--text-muted)); font-size: 10px; }
    .job-row__state .job-row__error { color: var(--warning); overflow-wrap: anywhere; }
    .job-row__state progress { width: 100%; height: 6px; }
    .job-badge { display: inline-flex; align-items: center; gap: 5px; justify-self: start; padding: 2px 6px; border: 1px solid var(--rule, var(--line)); color: var(--text-secondary, var(--text-soft)); font-size: 10px; font-weight: 700; }
    .job-badge[data-state="running"] { border-color: var(--accent); color: var(--accent); }
    .job-badge[data-state="needs_restart"] { border-color: var(--warning); color: var(--warning); }
    .job-badge[data-state="ready_for_review"],
    .job-badge[data-state="published"] { border-color: var(--success); color: var(--success); }
    .job-badge em { padding: 0 4px; background: var(--success); color: var(--page-deep, #2b3329); font-size: 8px; font-style: normal; text-transform: uppercase; }
    .job-row__actions { display: flex; flex-wrap: wrap; justify-content: flex-end; gap: 4px; }
    .job-row__actions button { display: inline-flex; align-items: center; gap: 5px; min-height: 28px; padding: 3px 8px; color: var(--text); background: var(--surface); border: 1px solid var(--rule, var(--line)); border-radius: 0; font: inherit; font-size: 10px; cursor: pointer; }
    .job-row__actions button:disabled { cursor: not-allowed; opacity: .45; }
    .job-row__actions .job-row__open { border-color: var(--accent); font-weight: 700; }
    .spin { display: inline-block; animation: recovery-jobs-spin 1.4s linear infinite; }
    @keyframes recovery-jobs-spin { to { transform: rotate(360deg); } }
    @media (prefers-reduced-motion: reduce) { .spin { animation: none; } }

    @media (max-width: 760px) {
        .recovery-jobs__header { flex-direction: column; }
        .job-row { grid-template-columns: minmax(0, 1fr); }
        .job-row__actions { justify-content: stretch; }
        .job-row__actions button { min-height: 44px; flex: 1 1 auto; justify-content: center; font-size: 12px; }
    }
</style>
