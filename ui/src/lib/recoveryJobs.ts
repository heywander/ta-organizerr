export type RecoveryJob = {
    job_id: string;
    case_id: string;
    kind: string;
    status: string;
    current: number;
    total: number;
    success_count: number;
    fail_count: number;
    error?: string | null;
    created_at?: string | null;
    started_at?: string | null;
    completed_at?: string | null;
    queue_position?: number | null;
    queue_length?: number | null;
};

export type RecoveryJobCase = {
    case_id: string;
    source_channel_id: string;
    target_channel_name: string;
    target_component: string;
    case_status: string;
    updated_at?: string | null;
    counts: Record<string, number>;
    job: RecoveryJob | null;
    attention: string;
};

export type FinishedRecoveryJob = {
    job_id: string;
    case_id: string;
    kind: string;
    status: string;
    completed_at: string;
    target_channel_name: string;
};

export type RecoveryJobOverview = {
    cases: RecoveryJobCase[];
    running_count: number;
    queued_count: number;
    finished: FinishedRecoveryJob[];
};

export const RECOVERY_JOBS_ENDPOINT = "/api/recovery/channel-cases/jobs";
export const RECOVERY_JOBS_SEEN_EVENT = "tubesorter:recovery-jobs-seen";
const SEEN_KEY = "tubesorter.recoveryJobs.seen";
const MAX_SEEN = 500;

export async function fetchRecoveryJobOverview(): Promise<RecoveryJobOverview> {
    const response = await fetch(RECOVERY_JOBS_ENDPOINT);
    const body = await response.json().catch(() => ({}));
    if (response.status === 401) {
        throw new Error("Your session expired.");
    }
    if (!response.ok) {
        throw new Error(body.error || `Request failed with status ${response.status}`);
    }
    return {
        cases: Array.isArray(body.cases) ? body.cases : [],
        running_count: Number(body.running_count) || 0,
        queued_count: Number(body.queued_count) || 0,
        finished: Array.isArray(body.finished) ? body.finished : [],
    };
}

// Which finished jobs this browser has already shown the administrator. It
// only drives the "new result" badge, so losing it is harmless.
export function seenJobIds(): Set<string> {
    try {
        const raw = JSON.parse(window.localStorage.getItem(SEEN_KEY) || "[]");
        return new Set(Array.isArray(raw) ? raw.filter((id) => typeof id === "string") : []);
    } catch {
        return new Set();
    }
}

export function unseenFinished(overview: RecoveryJobOverview): FinishedRecoveryJob[] {
    const seen = seenJobIds();
    return overview.finished.filter((job) => !seen.has(job.job_id));
}

export function markFinishedSeen(overview: RecoveryJobOverview): void {
    try {
        const seen = seenJobIds();
        let changed = false;
        for (const job of overview.finished) {
            if (!seen.has(job.job_id)) {
                seen.add(job.job_id);
                changed = true;
            }
        }
        if (!changed) return;
        window.localStorage.setItem(
            SEEN_KEY,
            JSON.stringify(Array.from(seen).slice(-MAX_SEEN)),
        );
        window.dispatchEvent(new CustomEvent(RECOVERY_JOBS_SEEN_EVENT));
    } catch {
        // Private browsing or disabled storage: the badge simply stays.
    }
}

export function jobKindLabel(kind: string): string {
    return kind === "organize" ? "Publishing links" : "Inspecting videos";
}

export function attentionLabel(entry: RecoveryJobCase): string {
    const job = entry.job;
    switch (entry.attention) {
        case "running":
            return job?.status === "cancelling" ? "Cancelling" : jobKindLabel(job?.kind || "");
        case "queued":
            return job?.queue_position
                ? `Queued · ${job.queue_position} of ${job.queue_length ?? job.queue_position}`
                : "Queued";
        case "needs_restart":
            return job?.status === "failed" ? "Stopped with an error" : "Interrupted by a restart";
        case "ready_for_review":
            return "Ready for review";
        case "needs_inspection":
            return "Not inspected yet";
        case "published":
            return "Published";
        default:
            return "Idle";
    }
}
