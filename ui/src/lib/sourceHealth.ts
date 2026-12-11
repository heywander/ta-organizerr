export type SourceRedownload = {
    id: string;
    video_id: string;
    status: string;
    active: boolean;
    trigger: string;
    actor?: string | null;
    availability_state?: string | null;
    ta_message?: string | null;
    error?: string | null;
    has_backup: boolean;
    created_at?: string | null;
    requested_at?: string | null;
    completed_at?: string | null;
};

export type SourceHealthVideo = {
    video_id: string;
    title: string;
    channel?: string | null;
    channel_dir?: string | null;
    source_rel_path: string;
    size_bytes?: number | null;
    state: string;
    state_reason?: string | null;
    state_changed_at?: string | null;
    confirmed: boolean;
    dismissed: boolean;
    quick_status?: string | null;
    quick_detail?: string | null;
    quick_checked_at?: string | null;
    deep_status?: string | null;
    deep_checked_at?: string | null;
    deep_pending: boolean;
    channel_check: boolean;
    /** The video's channel is marked, or was last seen, as gone from YouTube. */
    channel_gone: boolean;
    findings: string[];
    redownload: SourceRedownload | null;
    backup_redownload_id?: string | null;
    can_redownload: boolean;
};

export type SourceHealthOverview = {
    enabled: boolean;
    attention: number;
    bad: number;
    suspect: number;
    warning: number;
    redownloading: number;
    needs_review: number;
    tracked: number;
    deep_checked: number;
    deep_running_video?: string | null;
    channel_check_queued: number;
    /** Channels confirmed gone from YouTube that still await a label decision. */
    channels_gone: number;
    /** Labelled channels that answer again. */
    channels_back: number;
    storage_problem: { message: string; since?: string } | null;
    sweep: {
        running: boolean;
        current: number;
        total: number;
        channel?: string | null;
        last_sweep_at?: string | null;
    };
};

export type SourceHealthSettings = {
    enabled: boolean;
    auto_redownload: boolean;
    auto_daily_limit: number;
    redownload_supported: boolean;
    redownload_blocked_reason?: string | null;
    tubearchivist_version?: string | null;
    webhook_configured: boolean;
    webhook_format: string;
    quick_interval_hours: number;
    deep_per_hour: number;
    worker_running: boolean;
};

export type SourceHealthList = {
    videos: SourceHealthVideo[];
    total: number;
    page: number;
    per_page: number;
    filter: string;
    channel?: string | null;
};

export type SourceHealthChannel = {
    channel_id: string;
    name: string;
    tracked: number;
    deep_checked: number;
    check_queued: number;
    bad: number;
    suspect: number;
    warning: number;
    size_bytes: number;
};

export type SourceHealthChannelCheck = {
    channel: SourceHealthChannel;
    queued: number;
    quick_check_started: boolean;
};

export const SOURCE_HEALTH_CHANGED_EVENT = "tubesorter:source-health-changed";

const BASE = "/api/source-health";

export async function sourceHealthRequest<T>(
    path: string,
    init?: RequestInit,
): Promise<T> {
    const response = await fetch(`${BASE}${path}`, init);
    const body = await response.json().catch(() => ({}));
    if (response.status === 401) {
        window.location.href = "/login";
        throw new Error("Your session expired.");
    }
    if (!response.ok) {
        throw new Error(body.error || `Request failed with status ${response.status}`);
    }
    return body as T;
}

export function postSourceHealth<T>(path: string, payload?: unknown): Promise<T> {
    return sourceHealthRequest<T>(path, {
        method: "POST",
        headers: payload === undefined ? undefined : { "Content-Type": "application/json" },
        body: payload === undefined ? undefined : JSON.stringify(payload),
    });
}

export function announceSourceHealthChange(): void {
    window.dispatchEvent(new Event(SOURCE_HEALTH_CHANGED_EVENT));
}

export function stateLabel(state: string): string {
    switch (state) {
        case "bad":
            return "Will not play";
        case "suspect":
            return "Suspect";
        case "warning":
            return "Minor warnings";
        case "ok":
            return "Healthy";
        default:
            return "Not checked yet";
    }
}

export function redownloadLabel(status: string): string {
    switch (status) {
        case "queued":
            return "Waiting to start";
        case "probing":
            return "Checking it is still online";
        case "backing_up":
            return "Copying the damaged file aside";
        case "requesting":
            return "Asking TubeArchivist";
        case "downloading":
            return "TubeArchivist is downloading";
        case "verifying":
            return "Checking the new file";
        case "completed":
            return "Replaced and verified";
        case "failed":
            return "Re-download failed";
        case "unavailable":
            return "No longer online";
        case "blocked":
            return "Could not start";
        case "cancelled":
            return "Withdrawn";
        case "needs_review":
            return "Replaced, needs a look";
        default:
            return status;
    }
}

export function formatWhen(value?: string | null): string {
    if (!value) return "never";
    const parsed = new Date(value.includes("T") ? value : `${value.replace(" ", "T")}Z`);
    if (Number.isNaN(parsed.getTime())) return value;
    return parsed.toLocaleString(undefined, {
        dateStyle: "medium",
        timeStyle: "short",
    });
}

export function formatBytes(value?: number | null): string {
    if (value == null) return "";
    const units = ["B", "KB", "MB", "GB", "TB"];
    let amount = value;
    let unit = 0;
    while (amount >= 1024 && unit < units.length - 1) {
        amount /= 1024;
        unit += 1;
    }
    return `${amount >= 10 || unit === 0 ? Math.round(amount) : amount.toFixed(1)} ${units[unit]}`;
}
