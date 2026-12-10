<script lang="ts">
    import { onMount, onDestroy } from "svelte";
    import LogViewer from "./LogViewer.svelte";
    import VideoTable from "./VideoTable.svelte";
    import { notify } from "../lib/notify";
    import Collapsible from "./ui/Collapsible.svelte";
    import PageHeader from "./ui/PageHeader.svelte";
    import StatStrip from "./ui/StatStrip.svelte";

    let stats = {
        total_videos: 0,
        verified_links: 0,
        missing_count: 0,
    };

    let videos: any[] = [];
    let loading = true;
    let error: string | null = null;
    let requestInFlight = false;
    let refreshQueued = false;
    let destroyed = false;

    let interval: ReturnType<typeof setInterval>;

    async function fetchData() {
        if (requestInFlight) {
            refreshQueued = true;
            return;
        }
        requestInFlight = true;
        try {
            const res = await fetch("/api/status");
            if (res.status === 401) {
                window.location.href = "/login";
                return;
            }
            if (!res.ok) throw new Error("Failed to fetch status");
            const data = await res.json();

            stats = {
                total_videos: data.total_videos,
                verified_links: data.verified_links,
                missing_count: data.missing_count,
            };
            videos = data.videos || [];
            loading = false;
            error = null;
        } catch (e: any) {
            console.error("Fetch error", e);
            error = e.toString();
            loading = false;
        } finally {
            requestInFlight = false;
            if (refreshQueued && !destroyed) {
                refreshQueued = false;
                void fetchData();
            }
        }
    }

    let scanning = false;

    async function triggerScan() {
        if (!confirm("Start a full library scan?")) return;
        scanning = true;
        try {
            const res = await fetch("/api/scan", { method: "POST" });
            const body = await res.json().catch(() => ({}));
            if (!res.ok) {
                throw new Error(
                    body.error || body.message || `Request failed with status ${res.status}`,
                );
            }
            notify(
                body.status === "running"
                    ? "A full scan is already running."
                    : "Full scan started in the background.",
                { link: { href: "/maintenance/log", label: "Open the activity log" } },
            );
            setTimeout(fetchData, 2000);
        } catch (caught) {
            notify("Scan request failed: " + (caught instanceof Error ? caught.message : caught), {
                tone: "error",
            });
        } finally {
            scanning = false;
        }
    }

    onMount(() => {
        fetchData();
        interval = setInterval(fetchData, 10000);
    });

    onDestroy(() => {
        destroyed = true;
        clearInterval(interval);
    });

    $: tiles = [
        { id: "total", label: "Total videos", value: loading ? "–" : stats.total_videos },
        { id: "linked", label: "Linked and verified", value: loading ? "–" : stats.verified_links },
        {
            id: "missing",
            label: "Missing or error",
            value: loading ? "–" : stats.missing_count,
            tone: stats.missing_count > 0 ? ("danger" as const) : ("" as const),
        },
    ];
</script>

<div class="library-page">
    <PageHeader
        title="Library"
        icon="bi-grid-1x2-fill"
        summary="Every video TubeSorter has organized, and whether its link is in place."
        helpId="library"
    >
        <svelte:fragment slot="actions">
            <button class="button-primary" type="button" on:click={triggerScan} disabled={scanning}>
                <i
                    class={`bi ${scanning ? "bi-arrow-repeat spin" : "bi-arrow-clockwise"}`}
                    aria-hidden="true"
                ></i>
                {scanning ? "Submitting…" : "Run full scan"}
            </button>
        </svelte:fragment>
        <svelte:fragment slot="help">
            <p>
                A full scan reads TubeArchivist's video list and makes one link per video in the
                library folders. It also runs on its own every scan interval.
            </p>
            <p>
                Broken or stray links are listed under Health › Links. Files TubeArchivist does
                not know about are under Recovery.
            </p>
        </svelte:fragment>
    </PageHeader>

    {#if error}
        <div class="notice notice--error" role="alert">
            Status refresh failed: {error}
        </div>
    {/if}

    <StatStrip items={tiles} label="Library totals" />

    <VideoTable {videos} {loading} />

    <Collapsible id="library.activity" title="Activity" icon="bi-terminal" note="What the last scan did">
        <LogViewer bare />
        <p class="library-log-link">
            <a href="/maintenance/log">Open the full activity log</a>
        </p>
    </Collapsible>
</div>

<style>
    .library-page {
        display: grid;
        gap: 12px;
    }

    .library-log-link {
        margin: 0;
        padding: 6px 10px;
        border-top: 1px solid var(--line-soft);
        font-size: 11px;
    }

    .library-log-link a {
        color: var(--accent-strong);
    }
</style>
