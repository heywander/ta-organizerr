<script lang="ts">
    import { onMount, onDestroy, tick } from "svelte";
    import RecoveredChannelWorkflow from "./RecoveredChannelWorkflow.svelte";
    import SourceChannelPicker from "./SourceChannelPicker.svelte";
    import RecoveryJobs from "./RecoveryJobs.svelte";
    import MediaPreview from "./ui/MediaPreview.svelte";
    import PageHeader from "./ui/PageHeader.svelte";
    import RowMenu from "./ui/RowMenu.svelte";
    import { notify } from "../lib/notify";
    import { fetchRecoveryJobOverview } from "../lib/recoveryJobs";
    import { subnavControl } from "../lib/subnav";
    import {
        normalizeRecoveredChannelInvestigation,
        type RecoveredChannelInvestigation,
    } from "../lib/recoveredChannel";
    type RecoveryTab =
        | "unindexed"
        | "rebuild"
        | "jobs"
        | "rescue"
        | "redundant"
        | "lost"
        | "channels";

    const recoveryTabs: RecoveryTab[] = [
        "unindexed",
        "rebuild",
        "jobs",
        "rescue",
        "redundant",
        "lost",
        "channels",
    ];

    type RecoveryItem = {
        path: string;
        requires_destruct?: boolean;
        [key: string]: any;
    };

    const UNKNOWN_SOURCE_CHANNEL = "__unknown_source_channel__";
    const MOBILE_QUERY = "(max-width: 640px)";
    const MOBILE_BATCH_SIZE = 60;
    const MAX_DELETE_BATCH = 500;

    // Tabs that work on channel investigations rather than on a file scan.
    const investigationTabs: RecoveryTab[] = ["rebuild", "jobs"];

    // The sub-tab row under the top bar has one "Clean up" entry for the four
    // views that tidy up after a scan; a switch inside it picks between them.
    const cleanupTabs: RecoveryTab[] = ["rescue", "redundant", "lost", "channels"];
    const cleanupLabels: Record<string, { label: string; about: string }> = {
        rescue: {
            label: "Only copies",
            about: "Real files in the library folders whose TubeArchivist download is gone.",
        },
        redundant: {
            label: "Duplicates",
            about: "Real files in the library folders that TubeArchivist still has a download for.",
        },
        lost: {
            label: "Marked lost",
            about: "Downloads for videos you marked as lost media.",
        },
        channels: {
            label: "By channel",
            about: "Browse one indexed channel and remove individual videos.",
        },
    };

    const tabHeadings: Record<string, { title: string; summary: string }> = {
        unindexed: {
            title: "Unindexed files",
            summary: "Downloaded files that TubeArchivist does not know about.",
        },
        rebuild: {
            title: "Rebuild channels",
            summary: "Give a channel folder left in the downloads a name and publish links to its videos.",
        },
        jobs: {
            title: "Recovery jobs",
            summary: "Channel inspections that are running, waiting or finished.",
        },
        cleanup: {
            title: "Clean up",
            summary: "Leftover files found by the scan.",
        },
    };

    function tabFromLocation(): { tab: RecoveryTab; caseId: string } {
        if (typeof window === "undefined") return { tab: "unindexed", caseId: "" };
        const params = new URLSearchParams(window.location.search);
        const requested = params.get("tab") || "";
        const view = params.get("view") || "";
        let tab: RecoveryTab = "unindexed";
        if (requested === "cleanup") {
            tab = cleanupTabs.includes(view as RecoveryTab)
                ? (view as RecoveryTab)
                : "rescue";
        } else if (recoveryTabs.includes(requested as RecoveryTab)) {
            tab = requested as RecoveryTab;
        }
        const caseId = params.get("case") || "";
        return { tab, caseId: /^[A-Za-z0-9_-]{1,64}$/.test(caseId) ? caseId : "" };
    }

    const startingPoint = tabFromLocation();
    let activeTab: RecoveryTab = startingPoint.tab;
    let activeJobCount = 0;
    let scanning = false;
    let status = "idle";
    let results: Record<string, RecoveryItem[]> = emptyResults();
    let pollInterval: ReturnType<typeof setInterval> | undefined;
    let pollRequestInFlight = false;
    let operationError: string | null = null;

    // State for Destruct Mode & Multi-selection
    let destructMode = false;
    let selectedPaths = new Set<string>();

    // Channel specific state
    let channels: string[] = [];
    let selectedChannel = "";
    let channelVideos: RecoveryItem[] = [];
    let loadingChannels = false;
    let searchingVideos = false;
    let channelRequestSequence = 0;
    let channelAbortController: AbortController | null = null;
    let selectedUnindexedChannel = "";
    let recoveredChannelWorkflowId = startingPoint.caseId;
    let recoveredChannelWorkflowDirty = false;
    let recoveredInventoryRefreshRequested = false;
    let savedRecoveredCases: RecoveredChannelInvestigation[] = [];
    let loadingSavedRecoveredCases = false;
    let savedRecoveredCasesError: string | null = null;
    let investigateChannelButton: HTMLButtonElement | null = null;
    let unindexedChannelSelect: HTMLSelectElement | null = null;
    let mobileView =
        typeof window !== "undefined" && window.matchMedia(MOBILE_QUERY).matches;
    let mobileVisibleCount = MOBILE_BATCH_SIZE;
    let mobileMediaQuery: MediaQueryList | null = null;

    // The file being watched or listened to, if any.
    let previewItem: RecoveryItem | null = null;
    let previewMode: "video" | "audio" = "video";

    // Permissions state
    let permissions: any = null;
    let loadingPermissions = false;
    let readOnlyPermissions: [string, any][] = [];

    function emptyResults(): Record<string, RecoveryItem[]> {
        return { unindexed: [], rescue: [], redundant: [], lost: [] };
    }

    function messageFrom(error: unknown): string {
        return error instanceof Error ? error.message : String(error);
    }

    async function readResponse(res: Response): Promise<any> {
        const body = await res.json().catch(() => ({}));
        if (!res.ok) {
            throw new Error(
                body.error ||
                    body.message ||
                    `Request failed with status ${res.status}`,
            );
        }
        return body;
    }

    function recordError(context: string, error: unknown) {
        operationError = `${context}: ${messageFrom(error)}`;
    }

    function canDeleteItem(item: RecoveryItem): boolean {
        // Fail closed if an older/malformed response omits the capability flag.
        return Boolean(itemPath(item)) &&
            (destructMode || item.requires_destruct === false);
    }

    function itemPath(item: RecoveryItem | null): string | null {
        return typeof item?.path === "string" && item.path.trim()
            ? item.path
            : null;
    }

    function basename(path: string): string {
        const parts = path.replace(/\\/g, "/").split("/");
        return parts[parts.length - 1] || path;
    }

    function previewName(item: RecoveryItem): string {
        const path = itemPath(item);
        return item.title || item.filename || (path ? basename(path) : "Untitled media");
    }

    function sourceChannelId(item: RecoveryItem): string | null {
        return typeof item.source_channel_id === "string" &&
            item.source_channel_id.trim()
            ? item.source_channel_id.trim()
            : null;
    }

    function summarizeUnindexedChannels(items: RecoveryItem[]) {
        const counts = new Map<string, number>();
        let unknownCount = 0;
        for (const item of items) {
            const channelId = sourceChannelId(item);
            if (channelId) {
                counts.set(channelId, (counts.get(channelId) || 0) + 1);
            } else {
                unknownCount += 1;
            }
        }
        return {
            channels: Array.from(counts, ([id, count]) => ({ id, count })).sort(
                (left, right) => left.id.localeCompare(right.id),
            ),
            unknownCount,
        };
    }

    function savedCaseForChannel(
        channelId: string,
    ): RecoveredChannelInvestigation | null {
        return (
            savedRecoveredCases.find(
                (item) => item.source_channel_id === channelId,
            ) || null
        );
    }

    async function fetchSavedRecoveredCases() {
        if (loadingSavedRecoveredCases) return;
        loadingSavedRecoveredCases = true;
        savedRecoveredCasesError = null;
        try {
            const data = await readResponse(
                await fetch("/api/recovery/channel-cases"),
            );
            const rawCases = Array.isArray(data?.cases) ? data.cases : [];
            const byChannel = new Map<string, RecoveredChannelInvestigation>();
            for (const raw of rawCases) {
                const normalized = normalizeRecoveredChannelInvestigation({
                    case: raw,
                });
                if (
                    normalized.id &&
                    normalized.source_channel_id &&
                    !byChannel.has(normalized.source_channel_id)
                ) {
                    byChannel.set(normalized.source_channel_id, normalized);
                }
            }
            savedRecoveredCases = Array.from(byChannel.values());
        } catch (error) {
            savedRecoveredCasesError = messageFrom(error);
        } finally {
            loadingSavedRecoveredCases = false;
        }
    }

    function resetMobileBatch() {
        mobileVisibleCount = MOBILE_BATCH_SIZE;
    }

    function loadMoreRecoveryItems() {
        mobileVisibleCount += MOBILE_BATCH_SIZE;
    }

    function handleMobileViewChange(event: MediaQueryListEvent) {
        mobileView = event.matches;
        resetMobileBatch();
        selectedPaths = new Set();
    }

    function closePreview() {
        previewItem = null;
    }

    // Leaving the page with unsaved expected-duration edits asks first.
    function handleBeforeUnload(event: BeforeUnloadEvent) {
        if (recoveredChannelWorkflowId && recoveredChannelWorkflowDirty) {
            event.preventDefault();
            event.returnValue = "";
        }
    }

    function openPreview(item: RecoveryItem, mode: "video" | "audio" = "video") {
        if (!itemPath(item)) {
            recordError("Preview unavailable", "This item has no readable media path");
            return;
        }
        previewMode = mode;
        previewItem = item;
    }

    // Rows with more than two actions show one and keep the rest in a menu.
    function rowMenuItems(item: RecoveryItem, tab: RecoveryTab, _destruct = destructMode) {
        const hasPath = Boolean(itemPath(item));
        if (tab === "unindexed") {
            return [
                {
                    id: "preview",
                    label: "Preview",
                    icon: "bi-play-circle",
                    disabled: !hasPath,
                    title: hasPath ? "Watch or listen" : "No media path is available",
                },
                ...(hasPath
                    ? [
                          {
                              id: "salvage",
                              label: "Salvage this file",
                              icon: "bi-life-preserver",
                              href: `/recovery/salvage?path=${encodeURIComponent(item.path)}`,
                              title: "Inspect without modifying the source",
                          },
                      ]
                    : []),
            ];
        }
        if (tab === "lost") {
            return [
                { id: "force", label: "Force import", icon: "bi-lightning-fill", disabled: !hasPath },
                {
                    id: "delete",
                    label: "Delete",
                    icon: "bi-trash",
                    danger: true,
                    disabled: !canDeleteItem(item),
                    title: canDeleteItem(item) ? undefined : "Enable Destruct mode to delete this source file",
                },
            ];
        }
        return [];
    }

    function runRowMenu(item: RecoveryItem, action: string) {
        if (action === "preview") openPreview(item);
        else if (action === "force") void forceFile(item.path);
        else if (action === "delete") void deleteFile(item);
    }

    function previewChips(item: RecoveryItem): string[] {
        const chips = [
            cleanupLabels[activeTab]?.label ??
                (activeTab === "unindexed" ? "Unindexed" : "Recovered channel"),
        ];
        if (item.video_id) chips.push(`ID ${item.video_id}`);
        const sourceChannel = activeTab === "unindexed" ? sourceChannelId(item) : null;
        if (sourceChannel) chips.push(sourceChannel);
        else if (item.channel) chips.push(item.channel);
        else if (activeTab === "channels" && selectedChannel) chips.push(selectedChannel);
        return chips;
    }

    async function checkPermissions() {
        loadingPermissions = true;
        try {
            const res = await fetch("/api/system/check-permissions");
            permissions = await readResponse(res);
        } catch (e) {
            console.error("Failed to check permissions", e);
            recordError("Permission check failed", e);
        } finally {
            loadingPermissions = false;
        }
    }

    async function startScan() {
        scanning = true;
        status = "starting";
        results = emptyResults();
        selectedPaths = new Set();
        resetMobileBatch();
        operationError = null;
        try {
            const res = await fetch("/api/recovery/scan", {
                method: "POST",
            });
            const data = await readResponse(res);
            status = data.status || "scanning";
            pollResults();
        } catch (e) {
            recordError("Scan start failed", e);
            scanning = false;
            status = "error";
        }
    }

    function pollResults() {
        if (pollInterval) clearInterval(pollInterval);
        pollInterval = setInterval(async () => {
            if (pollRequestInFlight) return;
            pollRequestInFlight = true;
            try {
                const res = await fetch("/api/recovery/poll");
                const data = await readResponse(res);
                status = data.status;
                if (data.status === "done") {
                    const next = data.results || {};
                    results = {
                        unindexed: next.unindexed || [],
                        rescue: next.rescue || [],
                        redundant: next.redundant || [],
                        lost: next.lost || [],
                    };
                    selectedPaths = new Set();
                    resetMobileBatch();
                    scanning = false;
                    if (pollInterval) clearInterval(pollInterval);
                    pollInterval = undefined;
                } else if (data.status === "error") {
                    scanning = false;
                    if (pollInterval) clearInterval(pollInterval);
                    pollInterval = undefined;
                    notify("Scan error: " + data.results, { tone: "error" });
                }
            } catch (e) {
                console.error(e);
                recordError("Scan polling failed", e);
                scanning = false;
                status = "error";
                if (pollInterval) clearInterval(pollInterval);
                pollInterval = undefined;
            } finally {
                pollRequestInFlight = false;
            }
        }, 2000);
    }

    async function fetchChannels() {
        loadingChannels = true;
        try {
            const res = await fetch("/api/channels");
            const data = await readResponse(res);
            if (!Array.isArray(data)) {
                throw new Error("Channel response was not a list");
            }
            channels = data;
        } catch (e) {
            console.error("Failed to fetch channels", e);
            recordError("Failed to fetch channels", e);
        } finally {
            loadingChannels = false;
        }
    }

    async function fetchChannelVideos(channel: string) {
        const requestSequence = ++channelRequestSequence;
        channelAbortController?.abort();
        channelAbortController = null;
        selectedChannel = channel;
        channelVideos = [];
        selectedPaths = new Set();
        resetMobileBatch();
        if (!channel) {
            searchingVideos = false;
            return;
        }

        searchingVideos = true;
        operationError = null;
        const controller = new AbortController();
        channelAbortController = controller;
        try {
            const res = await fetch(
                `/api/channels/videos?channel=${encodeURIComponent(channel)}`,
                { signal: controller.signal },
            );
            const data = await readResponse(res);
            if (!Array.isArray(data)) {
                throw new Error("Channel video response was not a list");
            }
            if (requestSequence === channelRequestSequence) {
                channelVideos = data;
                selectedPaths = new Set();
            }
        } catch (e) {
            if ((e as Error)?.name === "AbortError") return;
            console.error("Failed to fetch channel videos", e);
            if (requestSequence === channelRequestSequence) {
                channelVideos = [];
                recordError("Failed to fetch channel videos", e);
            }
        } finally {
            if (requestSequence === channelRequestSequence) {
                searchingVideos = false;
                channelAbortController = null;
            }
        }
    }

    onDestroy(() => {
        if (pollInterval) clearInterval(pollInterval);
        channelRequestSequence += 1;
        channelAbortController?.abort();
        mobileMediaQuery?.removeEventListener(
            "change",
            handleMobileViewChange,
        );
        subnavControl.set(null);
    });

    async function runRecoveryAction(
        endpoint: string,
        path: string,
        action: "Recover" | "Rescue" | "Force import",
    ) {
        if (!confirm(`${action} this file?`)) return;
        operationError = null;
        try {
            const res = await fetch(endpoint, {
                method: "POST",
                body: JSON.stringify({ filepath: path }),
                headers: { "Content-Type": "application/json" },
            });
            const data = await readResponse(res);
            if (data.success === false) {
                throw new Error(data.message || `${action} failed`);
            }
            notify(data.message || `${action} completed.`, { tone: "success" });
            if (activeTab === "channels") {
                await fetchChannelVideos(selectedChannel);
            } else {
                await startScan();
            }
        } catch (e) {
            recordError(`${action} failed`, e);
        }
    }

    function recoverFile(path: string) {
        return runRecoveryAction("/api/recovery/start", path, "Recover");
    }

    function rescueFile(path: string) {
        return runRecoveryAction("/api/recovery/start", path, "Rescue");
    }

    function forceFile(path: string) {
        return runRecoveryAction("/api/recovery/force", path, "Force import");
    }

    async function deleteFile(item: RecoveryItem) {
        if (!canDeleteItem(item)) {
            notify("Enable Destruct Mode to delete this source archive file.", { tone: "warning" });
            return;
        }

        let msg = "Delete file? This cannot be undone.";
        if (destructMode) {
            msg = "Destruct mode will permanently delete both the organized entry and its source archive file. Continue?";
        }

        if (!confirm(msg)) return;
        if (destructMode && !confirm("This cannot be undone. Permanently delete the source file now?")) return;

        operationError = null;
        try {
            const res = await fetch("/api/recovery/delete-batch", {
                method: "POST",
                body: JSON.stringify({
                    filepaths: [item.path],
                    destruct_mode: destructMode,
                }),
                headers: { "Content-Type": "application/json" },
            });
            const d = await readResponse(res);
            if (d.success_count > 0) {
                notify("Deleted.", { tone: "success" });
                if (activeTab === "channels") {
                    await fetchChannelVideos(selectedChannel);
                } else {
                    await startScan();
                }
            } else {
                const err = d.errors?.[0] || "Unknown error";
                notify(`Error deleting file: ${err}`, { tone: "error" });
            }
        } catch (e) {
            recordError("Delete failed", e);
        }
    }

    async function deleteSelected() {
        const selectedItems = selectionScopeItems.filter(
            (item) => selectedPaths.has(item.path) && canDeleteItem(item),
        );
        const paths = selectedItems.map((item) => item.path);
        if (paths.length === 0) {
            selectedPaths = new Set();
            return;
        }
        if (paths.length > MAX_DELETE_BATCH) {
            notify(
                `Select no more than ${MAX_DELETE_BATCH} items for one batch. Nothing was deleted.`,
                { tone: "warning" },
            );
            return;
        }

        // Never submit stale selections that are no longer in the visible dataset.
        selectedPaths = new Set(paths);
        let msg = `Delete ${paths.length} selected items?`;
        if (destructMode) {
            msg = `Destruct mode will permanently delete ${paths.length} organized entries and their source archive files. Continue?`;
        }

        if (!confirm(msg)) return;
        if (destructMode && !confirm("This cannot be undone. Permanently delete the selected source files now?")) return;

        operationError = null;
        try {
            const res = await fetch("/api/recovery/delete-batch", {
                method: "POST",
                body: JSON.stringify({
                    filepaths: paths,
                    destruct_mode: destructMode,
                }),
                headers: { "Content-Type": "application/json" },
            });
            const d = await readResponse(res);

            if (d.fail_count > 0) {
                const firstErr = d.errors?.[0] || "Check backend logs.";
                notify(
                    `Batch partially failed.\nDeleted: ${d.success_count}\nFailed: ${d.fail_count}\nFirst error: ${firstErr}`,
                    { tone: "warning" },
                );
            } else {
                notify(`Batch complete. Deleted ${d.success_count} items.`, { tone: "success" });
            }

            selectedPaths = new Set();
            if (activeTab === "channels") {
                await fetchChannelVideos(selectedChannel);
            } else {
                await startScan();
            }
        } catch (e) {
            recordError("Batch delete failed", e);
        }
    }

    function toggleSelect(item: RecoveryItem) {
        if (!canDeleteItem(item)) return;
        const next = new Set(selectedPaths);
        if (next.has(item.path)) {
            next.delete(item.path);
        } else {
            if (next.size >= MAX_DELETE_BATCH) {
                notify(
                    `A recovery batch can contain at most ${MAX_DELETE_BATCH} items. Deselect one before adding another.`,
                    { tone: "warning" },
                );
                return;
            }
            next.add(item.path);
        }
        selectedPaths = next;
    }

    function toggleAll() {
        if (
            selectableItems.length > 0 &&
            selectableItems.every((item) => selectedPaths.has(item.path))
        ) {
            selectedPaths = new Set();
        } else {
            selectedPaths = new Set(selectableItems.map((item) => item.path));
        }
    }

    function handleDestructModeChange(event: Event) {
        destructMode = (event.currentTarget as HTMLInputElement).checked;
        selectedPaths = new Set();
    }

    function handleUnindexedChannelFilter(event: Event) {
        selectedUnindexedChannel = (
            event.currentTarget as HTMLSelectElement
        ).value;
        selectedPaths = new Set();
        resetMobileBatch();
    }

    function openRecoveredChannelWorkflow() {
        const savedCase = savedCaseForChannel(selectedUnindexedChannel);
        if (
            !selectedUnindexedChannel ||
            selectedUnindexedChannel === UNKNOWN_SOURCE_CHANNEL ||
            (visibleItems.length === 0 && !savedCase)
        )
            return;
        beginRecoveredChannelWorkflow(selectedUnindexedChannel);
    }

    function beginRecoveredChannelWorkflow(channelId: string) {
        destructMode = false;
        selectedPaths = new Set();
        recoveredChannelWorkflowDirty = false;
        recoveredInventoryRefreshRequested = false;
        recoveredChannelWorkflowId = channelId;
    }

    function handleRecoveredChannelExit(
        event: CustomEvent<{ changed: boolean }>,
    ) {
        recoveredChannelWorkflowId = "";
        recoveredChannelWorkflowDirty = false;
        selectedPaths = new Set();
        void fetchSavedRecoveredCases();
        if (!investigationTabs.includes(activeTab) && event.detail.changed && !recoveredInventoryRefreshRequested)
            void startScan();
        void tick().then(() => {
            if (activeTab === "jobs") return;
            if (activeTab === "rebuild")
                document.getElementById("rebuild-source-channel")?.focus();
            else if (investigateChannelButton && !investigateChannelButton.disabled)
                investigateChannelButton.focus();
            else unindexedChannelSelect?.focus();
        });
    }

    function handleRecoveredChannelOrganized() {
        recoveredInventoryRefreshRequested = true;
        void fetchSavedRecoveredCases();
        if (!investigationTabs.includes(activeTab)) void startScan();
    }

    function handleRecoveredChannelDirty(
        event: CustomEvent<{ dirty: boolean }>,
    ) {
        recoveredChannelWorkflowDirty = event.detail.dirty;
    }

    function handleRecoveredChannelPreview(
        event: CustomEvent<{
            item: RecoveryItem;
            mode: "video" | "audio";
        }>,
    ) {
        openPreview(event.detail.item, event.detail.mode);
    }

    function selectRecoveryTab(tab: RecoveryTab, focusTab = false) {
        if (
            recoveredChannelWorkflowId &&
            recoveredChannelWorkflowDirty &&
            !confirm("Leave this investigation and discard unsaved expected-duration edits?")
        )
            return;
        recoveredChannelWorkflowId = "";
        recoveredChannelWorkflowDirty = false;
        activeTab = tab;
        selectedPaths = new Set();
        resetMobileBatch();
        if (focusTab) {
            void tick().then(() =>
                document.getElementById(`recovery-tab-${tab}`)?.focus(),
            );
        }
    }

    function handleTabKeydown(event: KeyboardEvent, tab: RecoveryTab) {
        const currentIndex = cleanupTabs.indexOf(tab);
        let nextIndex: number | null = null;
        if (event.key === "ArrowRight") {
            nextIndex = (currentIndex + 1) % cleanupTabs.length;
        } else if (event.key === "ArrowLeft") {
            nextIndex =
                (currentIndex - 1 + cleanupTabs.length) % cleanupTabs.length;
        } else if (event.key === "Home") {
            nextIndex = 0;
        } else if (event.key === "End") {
            nextIndex = cleanupTabs.length - 1;
        }
        if (nextIndex === null) return;
        event.preventDefault();
        selectRecoveryTab(cleanupTabs[nextIndex], true);
    }

    // The sub-tab row under the top bar belongs to the layout. This page
    // tells it which entry is current and switches tabs without a reload.
    let lastCleanupTab: RecoveryTab = cleanupTabs.includes(startingPoint.tab)
        ? startingPoint.tab
        : "rescue";
    $: if (cleanupTabs.includes(activeTab)) lastCleanupTab = activeTab;
    $: navTab = cleanupTabs.includes(activeTab) ? "cleanup" : activeTab;

    function selectNavTab(tabId: string): boolean {
        if (tabId === "cleanup") selectRecoveryTab(lastCleanupTab);
        else if (recoveryTabs.includes(tabId as RecoveryTab))
            selectRecoveryTab(tabId as RecoveryTab);
        else return false; // another page, such as Salvage a file
        return true;
    }

    $: subnavControl.set({
        area: "recovery",
        current: navTab,
        counts: {
            unindexed: results.unindexed?.length || 0,
            jobs: activeJobCount,
            cleanup:
                (results.rescue?.length || 0) +
                (results.redundant?.length || 0) +
                (results.lost?.length || 0),
        },
        select: selectNavTab,
    });

    // Keep the address in step so a reload, or a shared link, lands on the
    // same tab and the same channel investigation.
    function syncLocation(tab: RecoveryTab, caseId: string) {
        if (typeof window === "undefined") return;
        const params = new URLSearchParams();
        if (cleanupTabs.includes(tab)) {
            params.set("tab", "cleanup");
            if (tab !== "rescue") params.set("view", tab);
        } else if (tab !== "unindexed") {
            params.set("tab", tab);
        }
        if (caseId) params.set("case", caseId);
        const query = params.toString();
        const next = window.location.pathname + (query ? `?${query}` : "");
        if (next !== window.location.pathname + window.location.search)
            window.history.replaceState(null, "", next);
    }
    $: syncLocation(activeTab, recoveredChannelWorkflowId);

    $: unindexedChannelSummary = summarizeUnindexedChannels(
        results.unindexed || [],
    );
    $: selectedSavedRecoveredCase = savedCaseForChannel(
        selectedUnindexedChannel,
    );
    $: savedOnlyRecoveredCases = savedRecoveredCases.filter(
        (savedCase) =>
            !unindexedChannelSummary.channels.some(
                (channel) => channel.id === savedCase.source_channel_id,
            ),
    );
    $: selectedUnindexedChannelMissing =
        selectedUnindexedChannel !== "" &&
        selectedUnindexedChannel !== UNKNOWN_SOURCE_CHANNEL &&
        !unindexedChannelSummary.channels.some(
            (channel) => channel.id === selectedUnindexedChannel,
        ) && !selectedSavedRecoveredCase;
    $: visibleItems = activeTab === "channels"
        ? channelVideos
        : activeTab === "unindexed" && selectedUnindexedChannel
          ? (results.unindexed || []).filter((item) =>
                selectedUnindexedChannel === UNKNOWN_SOURCE_CHANNEL
                    ? sourceChannelId(item) === null
                    : sourceChannelId(item) === selectedUnindexedChannel,
            )
          : results[activeTab] || [];
    $: renderedItems = mobileView
        ? visibleItems.slice(0, mobileVisibleCount)
        : visibleItems;
    $: selectionScopeItems = mobileView ? renderedItems : visibleItems;
    $: deletableScopeItems = selectionScopeItems.filter(canDeleteItem);
    $: selectableItems = deletableScopeItems.slice(0, MAX_DELETE_BATCH);
    $: bulkSelectionLabel = deletableScopeItems.length > MAX_DELETE_BATCH
        ? `Select first ${MAX_DELETE_BATCH} of ${deletableScopeItems.length} deletable shown items`
        : `Select all ${deletableScopeItems.length} deletable shown items`;
    $: allSelected =
        selectableItems.length > 0 &&
        selectableItems.every((item) => selectedPaths.has(item.path));
    $: selectionIndeterminate =
        !allSelected &&
        deletableScopeItems.some((item) => selectedPaths.has(item.path));

    $: readOnlyPermissions = permissions
        ? (Object.entries(permissions).filter(
              ([, details]: [string, any]) => details?.writeable === false,
          ) as [string, any][])
        : [];

    onMount(() => {
        mobileMediaQuery = window.matchMedia(MOBILE_QUERY);
        mobileView = mobileMediaQuery.matches;
        mobileMediaQuery.addEventListener("change", handleMobileViewChange);
        fetchChannels();
        void fetchSavedRecoveredCases();
        void fetchRecoveryJobOverview()
            .then((overview) => {
                activeJobCount = overview.running_count + overview.queued_count;
            })
            .catch(() => {});
        checkPermissions();
    });
</script>

<svelte:window on:beforeunload={handleBeforeUnload} />

<div class="recovery-overlay">
    <div class="recovery-page-header" inert={previewItem !== null}>
        <PageHeader
            title={tabHeadings[navTab]?.title ?? "Recovery"}
            icon="bi-bandaid"
            summary={tabHeadings[navTab]?.summary ?? ""}
            helpId={`recovery.${navTab}`}
        >
            <svelte:fragment slot="status">
                {#if destructMode}
                    <span class="destruct-state">Destruct mode active</span>
                {/if}
            </svelte:fragment>
            <svelte:fragment slot="help">
                {#if navTab === "unindexed"}
                    <p>
                        "Run scan" lists video files in the downloads, and real files in the
                        library folders, whose video ID TubeArchivist has no record of.
                    </p>
                    <p>
                        Recover stages one file, with its metadata, for TubeArchivist to import.
                        To bring back a whole channel, pick its channel ID and press Investigate
                        channel.
                    </p>
                    <p>
                        Files in the downloads can only be deleted while Destruct mode is on.
                    </p>
                {:else if navTab === "rebuild"}
                    <p>
                        This works when TubeArchivist's metadata is lost or its API is
                        unavailable. You name the channel, TubeSorter inspects every file, and you
                        choose which videos to publish.
                    </p>
                    <p>
                        The rebuilt folder is <code>Your channel name [Recovered]/</code>, holding
                        links named with the original video IDs, such as
                        <code>8jaoFHJ0SQE.mp4</code>. Original downloads stay in place.
                    </p>
                {:else if navTab === "jobs"}
                    <p>
                        Inspections keep running on the server after you leave this page. One
                        channel is inspected at a time; the rest wait in the order shown, which you
                        can change.
                    </p>
                {:else}
                    <p>
                        "Run scan" sorts leftover files into three lists. Only copies are real
                        files in the library folders whose download is gone: Rescue moves them
                        back. Duplicates still have their download and can be deleted. Marked lost
                        are downloads for videos you marked as lost media.
                    </p>
                    <p>
                        By channel lists one indexed channel so single videos can be removed.
                        Files in the downloads can only be deleted while Destruct mode is on.
                    </p>
                {/if}
            </svelte:fragment>
        </PageHeader>
    </div>
    <section
        class="recovery-workspace"
        aria-label="Recovery"
        aria-hidden={previewItem ? "true" : undefined}
        inert={previewItem !== null}
    >

        <!-- Permission Warnings -->
        {#if readOnlyPermissions.length > 0}
            <div class="notice notice-danger" role="status">
                <i class="bi bi-exclamation-octagon-fill" aria-hidden="true"></i>
                <div class="notice-copy">
                    <strong>Filesystem permissions</strong>
                    <span>These paths are not writable. Each operation will be validated by the server.</span>
                    {#each readOnlyPermissions as [name, details]}
                        <div class="permission-detail">
                            {name}: {details?.message || details?.status || "not writable"}
                        </div>
                    {/each}
                </div>
                <button
                    on:click={checkPermissions}
                    class="button button-danger-subtle notice-action"
                    disabled={loadingPermissions}
                >
                    {loadingPermissions ? "Checking…" : "Check again"}
                </button>
            </div>
        {/if}

        {#if operationError}
            <div class="operation-error" role="alert">
                {operationError}
            </div>
        {/if}

        {#if !recoveredChannelWorkflowId}
        {#if !investigationTabs.includes(activeTab)}
        <div class="recovery-toolbar">
            <div class="toolbar-actions">
                <button
                    class="button button-primary"
                    on:click={startScan}
                    disabled={scanning}
                >
                    <i class="bi bi-search" aria-hidden="true"></i>
                    {scanning ? "Scanning…" : "Run scan"}
                </button>

                {#if selectedPaths.size > 0}
                    <button
                        class="button button-danger"
                        on:click={deleteSelected}
                    >
                        <i class="bi bi-trash" aria-hidden="true"></i>
                        Delete selected ({selectedPaths.size})
                    </button>
                {/if}
            </div>

            <div class="toolbar-status">
                <label class="destruct-toggle">
                    <input
                        type="checkbox"
                        checked={destructMode}
                        on:change={handleDestructModeChange}
                        class="recovery-checkbox"
                    />
                    <span>
                        Destruct mode
                        {#if destructMode}
                            <i class="bi bi-exclamation-triangle-fill" aria-hidden="true"></i>
                        {/if}
                    </span>
                </label>

                <div class="scan-status" aria-live="polite">
                    <span>Status</span>
                    <strong>{status}</strong>
                </div>
            </div>
        </div>
        {/if}

        {#if navTab === "cleanup"}
        <div class="recovery-tabs" role="tablist" aria-label="Clean up views">
            {#each cleanupTabs as tab}
                <button
                    id={`recovery-tab-${tab}`}
                    class:active={activeTab === tab}
                    role="tab"
                    aria-selected={activeTab === tab}
                    aria-controls="recovery-tab-panel"
                    tabindex={activeTab === tab ? 0 : -1}
                    title={cleanupLabels[tab].about}
                    on:click={() => selectRecoveryTab(tab)}
                    on:keydown={(event) => handleTabKeydown(event, tab)}
                >
                    {cleanupLabels[tab].label}
                    {#if tab !== "channels"}
                        <span class="tab-count">{results[tab]?.length || 0}</span>
                    {/if}
                </button>
            {/each}
        </div>
        <p class="cleanup-about">{cleanupLabels[activeTab]?.about ?? ""}</p>
        {/if}
        {/if}

        <div
            id="recovery-tab-panel"
            class="workspace-content"
            class:workflow-active={Boolean(recoveredChannelWorkflowId)}
            role={recoveredChannelWorkflowId ? "region" : navTab === "cleanup" ? "tabpanel" : undefined}
            aria-label={recoveredChannelWorkflowId ? "Recovered channel workflow" : undefined}
            aria-labelledby={!recoveredChannelWorkflowId && navTab === "cleanup" ? `recovery-tab-${activeTab}` : undefined}
        >
            {#if recoveredChannelWorkflowId}
                <RecoveredChannelWorkflow
                    sourceChannelId={recoveredChannelWorkflowId}
                    sourceItems={visibleItems}
                    backLabel={activeTab === "jobs" ? "Back to jobs" : activeTab === "rebuild" ? "Back to channel folders" : "Back to Unindexed"}
                    on:exit={handleRecoveredChannelExit}
                    on:organized={handleRecoveredChannelOrganized}
                    on:dirtychange={handleRecoveredChannelDirty}
                    on:preview={handleRecoveredChannelPreview}
                />
            {:else if activeTab === "rebuild"}
                <SourceChannelPicker on:select={(event) => beginRecoveredChannelWorkflow(event.detail.channelId)} />
            {:else if activeTab === "jobs"}
                <RecoveryJobs
                    on:open={(event) => beginRecoveredChannelWorkflow(event.detail.channelId)}
                    on:counts={(event) => (activeJobCount = event.detail.running + event.detail.queued)}
                />
            {:else if activeTab === "channels"}
                <div class="channel-view">
                    <div class="channel-selector">
                        <div class="field-group">
                            <label for="recovery-channel">Indexed channel</label>
                            <select
                                id="recovery-channel"
                                value={selectedChannel}
                                on:change={(e) => fetchChannelVideos(e.currentTarget.value)}
                            >
                                <option value="">Choose a channel</option>
                                {#each channels as channel}
                                    <option value={channel}>{channel}</option>
                                {/each}
                            </select>
                        </div>
                        <button
                            class="button icon-button selector-refresh"
                            on:click={fetchChannels}
                            disabled={loadingChannels}
                            title="Refresh channel list"
                            aria-label="Refresh channel list"
                        >
                            <i class="bi bi-arrow-clockwise" aria-hidden="true"></i>
                        </button>
                    </div>

                    <div class="table-shell channel-table-shell">
                        {#if searchingVideos}
                            <div class="loading-state" aria-live="polite">
                                <span class="loading-spinner" aria-hidden="true"></span>
                                <span>Loading channel videos…</span>
                            </div>
                        {:else if channelVideos.length > 0}
                            <table class="recovery-table">
                                <thead>
                                    <tr>
                                        <th class="selection-column">
                                            <label class="select-all-control" title={bulkSelectionLabel}>
                                                <input
                                                    type="checkbox"
                                                    checked={allSelected}
                                                    indeterminate={selectionIndeterminate}
                                                    on:change={toggleAll}
                                                    disabled={selectableItems.length === 0}
                                                    class="recovery-checkbox"
                                                    aria-label={bulkSelectionLabel}
                                                />
                                                <span aria-hidden="true">{bulkSelectionLabel}</span>
                                            </label>
                                        </th>
                                        <th>Video ID</th>
                                        <th>Title</th>
                                        <th class="action-column">Action</th>
                                    </tr>
                                </thead>
                                <tbody>
                                    {#each renderedItems as item}
                                        <tr class:selected-row={selectedPaths.has(item.path)}>
                                            <td class="selection-column">
                                                <label
                                                    class="row-selection-control"
                                                    title={!itemPath(item) ? "No media path is available" : !canDeleteItem(item) ? "Enable Destruct Mode to select this source file" : "Select item"}
                                                >
                                                    <input
                                                        type="checkbox"
                                                        checked={selectedPaths.has(item.path)}
                                                        on:change={() => toggleSelect(item)}
                                                        disabled={!canDeleteItem(item)}
                                                        class="recovery-checkbox"
                                                        aria-label={`Select ${previewName(item)}`}
                                                    />
                                                </label>
                                            </td>
                                            <td class="item-id">
                                                <span class="mobile-cell-label">Video ID: </span>{item.video_id}
                                            </td>
                                            <td class="item-name" title={item.title}>
                                                <span class="mobile-cell-label mobile-cell-label--block">Title</span>
                                                <span>{item.title}</span>
                                                {#if item.path}
                                                    <span class="mobile-item-path">{item.path}</span>
                                                {/if}
                                            </td>
                                            <td class="action-column">
                                                <div class="row-actions">
                                                    <button
                                                        class="row-action preview-action"
                                                        on:click={() => openPreview(item)}
                                                        disabled={!itemPath(item)}
                                                        aria-label={`Preview ${previewName(item)}`}
                                                        title={itemPath(item) ? "Watch or listen" : "No media path is available"}
                                                    >
                                                        <i class="bi bi-play-circle" aria-hidden="true"></i>
                                                        Preview
                                                    </button>
                                                    <button
                                                        class="row-action action-danger icon-row-action"
                                                        on:click={() => deleteFile(item)}
                                                        disabled={!canDeleteItem(item)}
                                                        aria-label={`Delete ${previewName(item)}`}
                                                    >
                                                        <i class="bi bi-trash" aria-hidden="true"></i>
                                                    </button>
                                                </div>
                                            </td>
                                        </tr>
                                    {/each}
                                </tbody>
                            </table>
                            {#if mobileView && renderedItems.length < visibleItems.length}
                                <div class="mobile-load-more">
                                    <button
                                        class="button"
                                        type="button"
                                        on:click={loadMoreRecoveryItems}
                                    >
                                        Load more
                                        <span>{renderedItems.length} of {visibleItems.length} shown</span>
                                    </button>
                                </div>
                            {/if}
                        {:else}
                            <div class="empty-state">
                                <i class="bi bi-broadcast" aria-hidden="true"></i>
                                <span>{selectedChannel ? "No videos found for this channel." : "Choose a channel to view its archive."}</span>
                            </div>
                        {/if}
                    </div>
                </div>
            {:else if scanning && (!results[activeTab] || results[activeTab].length === 0)}
                <div class="loading-state" aria-live="polite">
                    <span class="loading-spinner" aria-hidden="true"></span>
                    <span>Scanning archive…</span>
                </div>
            {:else}
                <div
                    class="recovery-list-view"
                    class:has-filter={activeTab === "unindexed"}
                >
                {#if activeTab === "unindexed"}
                    <div class="channel-selector unindexed-channel-selector">
                        <div class="field-group">
                            <label for="recovery-unindexed-channel">
                                Source channel ID
                                <span class:saved-case-error={Boolean(savedRecoveredCasesError)} title={savedRecoveredCasesError || undefined}>
                                    {loadingSavedRecoveredCases ? "loading history" : savedRecoveredCasesError ? "history unavailable" : `${savedRecoveredCases.length} saved`}
                                </span>
                            </label>
                            <select
                                bind:this={unindexedChannelSelect}
                                id="recovery-unindexed-channel"
                                value={selectedUnindexedChannel}
                                on:change={handleUnindexedChannelFilter}
                            >
                                <option value="">All unindexed videos ({results.unindexed?.length || 0})</option>
                                {#if selectedUnindexedChannelMissing}
                                    <option value={selectedUnindexedChannel}>{selectedUnindexedChannel} (0)</option>
                                {/if}
                                {#each unindexedChannelSummary.channels as channel}
                                    <option value={channel.id}>{channel.id} ({channel.count}){savedCaseForChannel(channel.id) ? " · saved investigation" : ""}</option>
                                {/each}
                                {#if savedOnlyRecoveredCases.length > 0}
                                    <optgroup label="Saved investigations — no current unindexed videos">
                                        {#each savedOnlyRecoveredCases as savedCase}
                                            <option value={savedCase.source_channel_id}>{savedCase.source_channel_id} · {savedCase.target_folder_name || savedCase.channel_name} · {savedCase.repair_needed > 0 ? `${savedCase.repair_needed} link repair` : savedCase.status}</option>
                                        {/each}
                                    </optgroup>
                                {/if}
                                <option value={UNKNOWN_SOURCE_CHANNEL}>Unknown / other ({unindexedChannelSummary.unknownCount})</option>
                            </select>
                        </div>
                        <div class="filter-summary" aria-live="polite">
                            <strong>{visibleItems.length}</strong>
                            <span>of {results.unindexed?.length || 0} videos</span>
                        </div>
                        <button
                            bind:this={investigateChannelButton}
                            class="button investigate-channel-action"
                            type="button"
                            on:click={openRecoveredChannelWorkflow}
                            disabled={!selectedUnindexedChannel || selectedUnindexedChannel === UNKNOWN_SOURCE_CHANNEL || (visibleItems.length === 0 && !selectedSavedRecoveredCase)}
                            title={
                                selectedUnindexedChannel === UNKNOWN_SOURCE_CHANNEL
                                    ? "A canonical source channel ID is required"
                                    : selectedSavedRecoveredCase
                                      ? "Resume this saved recovered-channel investigation and check published links"
                                    : selectedUnindexedChannel
                                      ? "Inspect and organize this recovered channel"
                                      : "Choose a source channel ID first"
                            }
                        >
                            <i class="bi bi-collection-play" aria-hidden="true"></i>
                            {selectedSavedRecoveredCase ? "Resume investigation" : "Investigate channel"}
                        </button>
                    </div>
                {/if}
                <div class="table-shell">
                <table class="recovery-table">
                    {#if visibleItems.length > 0}
                    <thead>
                        <tr>
                            <th class="selection-column">
                                <label class="select-all-control" title={bulkSelectionLabel}>
                                    <input
                                        type="checkbox"
                                        checked={allSelected}
                                        indeterminate={selectionIndeterminate}
                                        on:change={toggleAll}
                                        disabled={selectableItems.length === 0}
                                        class="recovery-checkbox"
                                        aria-label={bulkSelectionLabel}
                                    />
                                    <span aria-hidden="true">{bulkSelectionLabel}</span>
                                </label>
                            </th>
                            <th>ID</th>
                            <th>Filename / target path</th>
                            <th>Info</th>
                            <th class="action-column">Action</th>
                        </tr>
                    </thead>
                    {/if}
                    <tbody>
                        {#each renderedItems as item}
                            <tr class:selected-row={selectedPaths.has(item.path)}>
                                <td class="selection-column">
                                    <label
                                        class="row-selection-control"
                                        title={!itemPath(item) ? "No media path is available" : !canDeleteItem(item) ? "Enable Destruct Mode to select this source file" : "Select item"}
                                    >
                                        <input
                                            type="checkbox"
                                            checked={selectedPaths.has(item.path)}
                                            on:change={() => toggleSelect(item)}
                                            disabled={!canDeleteItem(item)}
                                            class="recovery-checkbox"
                                            aria-label={`Select ${previewName(item)}`}
                                        />
                                    </label>
                                </td>
                                <td class="item-id">
                                    <span class="mobile-cell-label">ID: </span>{item.video_id}
                                </td>
                                <td class="item-name" title={item.path}>
                                    <span class="mobile-cell-label mobile-cell-label--block">Filename / target path</span>
                                    <span>{item.filename || item.path}</span>
                                    {#if item.filename && item.path && item.filename !== item.path}
                                        <span class="mobile-item-path">{item.path}</span>
                                    {/if}
                                </td>
                                <td class="item-info">
                                    <span class="mobile-cell-label">Info: </span>
                                    {#if activeTab === "unindexed"}
                                        <span
                                            class="source-channel-id"
                                            title={sourceChannelId(item) || item.ta_source || "Unknown or non-source layout"}
                                        >{sourceChannelId(item) || item.ta_source || "Unknown / other"}</span>
                                        {#if item.size_mb !== undefined && item.size_mb !== null}
                                            <span class="item-size"> · {item.size_mb} MB</span>
                                        {/if}
                                    {:else}
                                        {item.size_mb
                                            ? item.size_mb + " MB"
                                            : item.ta_source || "-"}
                                    {/if}
                                    {#if item.requires_destruct}
                                        <span class="source-flag">Source</span>
                                    {/if}
                                </td>
                                <td class="action-column">
                                    <div class="row-actions">
                                        {#if activeTab === "unindexed"}
                                            <button
                                                class="row-action"
                                                on:click={() =>
                                                    recoverFile(item.path)}
                                                disabled={!itemPath(item)}
                                                ><i class="bi bi-plus-circle" aria-hidden="true"></i> Recover</button
                                            >
                                        {:else}
                                            <button
                                                class="row-action preview-action"
                                                on:click={() => openPreview(item)}
                                                disabled={!itemPath(item)}
                                                aria-label={`Preview ${previewName(item)}`}
                                                title={itemPath(item) ? "Watch or listen" : "No media path is available"}
                                            >
                                                <i class="bi bi-play-circle" aria-hidden="true"></i>
                                                Preview
                                            </button>
                                        {/if}
                                        {#if activeTab === "redundant"}
                                            <button
                                                class="row-action action-danger"
                                                on:click={() =>
                                                    deleteFile(item)}
                                                disabled={!canDeleteItem(item)}
                                                ><i class="bi bi-trash" aria-hidden="true"></i> Delete</button
                                            >
                                        {:else if activeTab === "rescue"}
                                            <button
                                                class="row-action"
                                                on:click={() => rescueFile(item.path)}
                                                disabled={!itemPath(item)}
                                                ><i class="bi bi-rescue-ambulance" aria-hidden="true"></i> Rescue</button
                                            >
                                        {:else}
                                            <RowMenu
                                                items={rowMenuItems(item, activeTab, destructMode)}
                                                ariaLabel={`More actions for ${previewName(item)}`}
                                                on:select={(event) => runRowMenu(item, event.detail)}
                                            />
                                        {/if}
                                    </div>
                                </td>
                            </tr>
                        {/each}
                        {#if visibleItems.length === 0}
                            <tr>
                                <td colspan="5" class="empty-cell">
                                    <i class="bi bi-folder2-open" aria-hidden="true"></i>
                                    <span>{activeTab === "unindexed" && selectedUnindexedChannel ? "No videos match this source channel filter." : "No items in this view."}</span>
                                </td>
                            </tr>
                        {/if}
                    </tbody>
                </table>
                {#if mobileView && renderedItems.length < visibleItems.length}
                    <div class="mobile-load-more">
                        <button
                            class="button"
                            type="button"
                            on:click={loadMoreRecoveryItems}
                        >
                            Load more
                            <span>{renderedItems.length} of {visibleItems.length} shown</span>
                        </button>
                    </div>
                {/if}
                </div>
                </div>
            {/if}
        </div>
    </section>

    {#if previewItem}
        <MediaPreview
            path={itemPath(previewItem) ?? previewItem.path}
            title={previewName(previewItem)}
            chips={previewChips(previewItem)}
            mode={previewMode}
            on:close={closePreview}
        />
    {/if}
</div>

<style>
    .recovery-overlay {
        --canvas: #3e4637;
        --frame: #292d23;
        --surface: #434b3c;
        --row: #4c5844;
        --row-hover: #5a6452;
        --selected: #52604d;
        --rule: #8a9282;
        --rule-dim: #66705f;
        --text: #eef1e9;
        --text-secondary: #e0e6da;
        --muted: #d6ddd0;
        --danger-surface: #4a2e28;
        --danger-hover: #5a3830;
        --danger-rule: #8b5a4e;
        --danger-text: #f0d7cf;
        display: flex;
        height: calc(100dvh - 106px - var(--bottom-bar, 0px));
        min-height: 520px;
        flex-direction: column;
        gap: 10px;
        color: var(--text);
        font-family: Tahoma, Verdana, Arial, sans-serif;
        font-size: 12px;
        line-height: 1.35;
    }

    .recovery-overlay :global(*) {
        box-sizing: border-box;
    }

    .recovery-overlay button,
    .recovery-overlay select,
    .recovery-overlay input {
        font: inherit;
    }

    .recovery-overlay button,
    .recovery-overlay select {
        border-radius: 0;
    }

    .recovery-overlay button:focus-visible,
    .recovery-overlay select:focus-visible,
    .recovery-overlay input:focus-visible {
        outline: 2px solid var(--text);
        outline-offset: -2px;
    }

    /* The tables scroll inside the workspace, so it fills what the top bar,
       the sub-tab row and the page padding leave of the window. */
    .recovery-workspace {
        display: flex;
        width: 100%;
        min-height: 420px;
        flex: 1 1 0;
        flex-direction: column;
        overflow: hidden;
        background: var(--canvas);
        border: 1px solid var(--rule);
    }

    .destruct-state,
    .source-flag {
        display: inline-flex;
        align-items: center;
        min-height: 20px;
        padding: 2px 6px;
        color: var(--danger-text);
        background: var(--danger-surface);
        border: 1px solid var(--danger-rule);
        font-size: 10px;
        font-weight: 700;
        text-transform: uppercase;
    }

    .icon-button {
        display: inline-grid;
        width: 28px;
        height: 28px;
        flex: 0 0 auto;
        padding: 0;
        place-items: center;
        color: var(--text-secondary);
        background: var(--surface);
        border: 1px solid var(--rule-dim);
        cursor: pointer;
    }

    .icon-button:hover:not(:disabled) {
        color: var(--text);
        background: var(--row-hover);
        border-color: var(--rule);
    }

    .notice {
        display: flex;
        align-items: flex-start;
        gap: 8px;
        padding: 7px 9px;
        border-bottom: 1px solid;
        font-size: 11px;
    }

    .notice-danger,
    .operation-error {
        color: var(--danger-text);
        background: var(--danger-surface);
        border-color: var(--danger-rule);
    }

    .notice > i {
        margin-top: 1px;
        font-size: 13px;
    }

    .notice-copy {
        display: grid;
        min-width: 0;
        flex: 1;
        gap: 2px;
    }

    .notice-copy strong {
        font-size: 11px;
    }

    .permission-detail {
        color: #dbbdb4;
    }

    .notice-action {
        flex: 0 0 auto;
        margin-left: auto;
    }

    .operation-error {
        padding: 6px 10px;
        border-bottom: 1px solid var(--danger-rule);
        font-size: 11px;
    }

    .recovery-toolbar {
        display: flex;
        min-height: 44px;
        align-items: center;
        justify-content: space-between;
        gap: 8px 16px;
        padding: 6px 8px;
        background: var(--surface);
        border-bottom: 1px solid var(--rule);
    }

    .toolbar-actions,
    .toolbar-status,
    .row-actions {
        display: flex;
        align-items: center;
        gap: 6px;
    }

    .toolbar-status {
        gap: 12px;
    }

    .button {
        display: inline-flex;
        min-height: 29px;
        align-items: center;
        justify-content: center;
        gap: 6px;
        padding: 4px 9px;
        color: var(--text);
        background: var(--row);
        border: 1px solid var(--rule);
        font-size: 11px;
        font-weight: 700;
        cursor: pointer;
    }

    .button:hover:not(:disabled) {
        background: var(--row-hover);
    }

    .button-primary {
        color: var(--frame);
        background: var(--text-secondary);
        border-color: var(--text);
    }

    .button-primary:hover:not(:disabled) {
        background: var(--text);
    }

    .button-danger,
    .button-danger-subtle {
        color: var(--danger-text);
        background: var(--danger-surface);
        border-color: var(--danger-rule);
    }

    .button-danger:hover:not(:disabled),
    .button-danger-subtle:hover:not(:disabled) {
        background: var(--danger-hover);
    }

    .button:disabled,
    .icon-button:disabled,
    .row-action:disabled,
    .recovery-checkbox:disabled {
        cursor: not-allowed;
        opacity: 0.42;
    }

    .destruct-toggle {
        display: inline-flex;
        min-height: 28px;
        align-items: center;
        gap: 6px;
        padding: 3px 7px;
        color: var(--text-secondary);
        background: var(--frame);
        border: 1px solid var(--rule-dim);
        cursor: pointer;
        user-select: none;
    }

    .destruct-toggle:has(input:checked) {
        color: var(--danger-text);
        background: var(--danger-surface);
        border-color: var(--danger-rule);
    }

    .destruct-toggle span {
        display: inline-flex;
        align-items: center;
        gap: 5px;
    }

    .recovery-checkbox {
        width: 13px;
        height: 13px;
        margin: 0;
        accent-color: var(--text-secondary);
    }

    .select-all-control,
    .row-selection-control {
        display: inline-grid;
        place-items: center;
        cursor: pointer;
    }

    .select-all-control > span {
        display: none;
    }

    .select-all-control:has(.recovery-checkbox:disabled),
    .row-selection-control:has(.recovery-checkbox:disabled) {
        cursor: not-allowed;
    }

    .destruct-toggle .recovery-checkbox {
        accent-color: var(--danger-rule);
    }

    .scan-status {
        display: inline-flex;
        min-height: 28px;
        align-items: stretch;
        border: 1px solid var(--rule-dim);
    }

    .scan-status span,
    .scan-status strong {
        display: flex;
        align-items: center;
        padding: 3px 7px;
    }

    .scan-status span {
        color: var(--muted);
        background: var(--frame);
        border-right: 1px solid var(--rule-dim);
    }

    .scan-status strong {
        min-width: 62px;
        color: var(--text);
        background: var(--row);
        font-weight: 700;
        text-transform: capitalize;
    }

    .recovery-tabs {
        display: flex;
        flex: 0 0 auto;
        overflow-x: auto;
        background: var(--frame);
        border-bottom: 1px solid var(--rule);
        scrollbar-width: thin;
        white-space: nowrap;
    }

    .recovery-tabs button {
        display: inline-flex;
        min-width: 104px;
        min-height: 32px;
        flex: 0 0 auto;
        align-items: center;
        justify-content: space-between;
        gap: 12px;
        margin: 0;
        padding: 5px 8px;
        color: var(--muted);
        background: var(--frame);
        border: 0;
        border-bottom: 2px solid transparent;
        border-right: 1px solid var(--rule-dim);
        cursor: pointer;
        font-size: 11px;
        font-weight: 700;
    }

    .recovery-tabs button:hover,
    .recovery-tabs button.active {
        color: var(--text);
        background: var(--selected);
    }

    .recovery-tabs button.active {
        border-bottom-color: var(--text-secondary);
    }

    .tab-count {
        min-width: 20px;
        padding: 1px 4px;
        color: var(--text-secondary);
        background: var(--surface);
        border: 1px solid var(--rule-dim);
        text-align: center;
    }

    .active .tab-count {
        color: var(--text);
        background: var(--frame);
        border-color: var(--rule);
    }

    .cleanup-about {
        margin: 0;
        padding: 5px 9px;
        color: var(--muted);
        background: var(--surface);
        border-bottom: 1px solid var(--rule-dim);
        font-size: 11px;
    }

    .workspace-content {
        min-height: 0;
        flex: 1;
        overflow: hidden;
        padding: 7px;
        background: var(--canvas);
    }

    .workspace-content.workflow-active {
        padding: 0;
    }

    .investigate-channel-action {
        height: 29px;
        flex: 0 0 auto;
        white-space: nowrap;
    }

    .channel-view {
        display: grid;
        height: 100%;
        min-height: 0;
        grid-template-rows: auto minmax(0, 1fr);
        gap: 7px;
    }

    .recovery-list-view {
        display: grid;
        height: 100%;
        min-height: 0;
        grid-template-rows: minmax(0, 1fr);
    }

    .recovery-list-view.has-filter {
        grid-template-rows: auto minmax(0, 1fr);
        gap: 7px;
    }

    .channel-selector {
        display: flex;
        align-items: flex-end;
        gap: 5px;
    }

    .field-group {
        display: grid;
        min-width: 0;
        flex: 1;
        gap: 3px;
    }

    .field-group label {
        display: flex;
        align-items: center;
        justify-content: space-between;
        gap: 8px;
        color: var(--muted);
        font-size: 10px;
        font-weight: 700;
        text-transform: uppercase;
    }

    .field-group label span { color: var(--text-secondary); font-size: 9px; font-weight: 400; text-transform: none; }
    .field-group label span.saved-case-error { color: var(--danger-text); }

    .field-group select {
        width: 100%;
        height: 29px;
        padding: 3px 7px;
        color: var(--text);
        background: var(--frame);
        border: 1px solid var(--rule-dim);
        cursor: pointer;
    }

    .selector-refresh {
        height: 29px;
    }

    .filter-summary {
        display: inline-flex;
        height: 29px;
        flex: 0 0 auto;
        align-items: center;
        gap: 4px;
        padding: 3px 8px;
        color: var(--muted);
        background: var(--frame);
        border: 1px solid var(--rule-dim);
        font-size: 10px;
        white-space: nowrap;
    }

    .filter-summary strong,
    .source-channel-id {
        color: var(--text);
    }

    .item-size {
        color: var(--muted);
    }

    .table-shell {
        height: 100%;
        min-height: 0;
        overflow: auto;
        background: var(--frame);
        border: 1px solid var(--rule);
    }

    .channel-table-shell {
        min-height: 150px;
    }

    .mobile-load-more {
        display: none;
    }

    .recovery-table {
        width: 100%;
        min-width: 680px;
        color: var(--text-secondary);
        border-collapse: collapse;
        table-layout: fixed;
        font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
        font-size: 11px;
        text-align: left;
    }

    .recovery-table thead {
        position: sticky;
        z-index: 2;
        top: 0;
        color: var(--muted);
        background: var(--frame);
    }

    .recovery-table th,
    .recovery-table td {
        height: 30px;
        overflow: hidden;
        padding: 4px 7px;
        border-right: 1px solid var(--rule-dim);
        border-bottom: 1px solid var(--rule-dim);
        text-overflow: ellipsis;
        vertical-align: middle;
        white-space: nowrap;
    }

    .recovery-table th:last-child,
    .recovery-table td:last-child {
        border-right: 0;
    }

    .recovery-table th {
        height: 27px;
        color: var(--muted);
        font-family: Tahoma, Verdana, Arial, sans-serif;
        font-size: 10px;
        font-weight: 700;
        text-transform: uppercase;
    }

    .recovery-table tbody tr {
        background: var(--row);
    }

    .recovery-table tbody tr:nth-child(even) {
        background: #485240;
    }

    .recovery-table tbody tr:hover,
    .recovery-table tbody tr.selected-row {
        background: var(--row-hover);
    }

    .recovery-table tbody tr.selected-row {
        background: var(--selected);
    }

    .selection-column {
        width: 38px;
        text-align: center;
    }

    .action-column {
        width: 260px;
        text-align: right;
    }

    .item-id {
        width: 110px;
        color: var(--text);
        font-weight: 700;
    }

    .item-name {
        color: var(--text);
    }

    .mobile-item-path {
        display: none;
    }

    .mobile-cell-label {
        display: none;
    }

    .source-flag {
        min-height: 17px;
        margin-left: 6px;
        padding: 1px 4px;
        font-size: 9px;
    }

    .row-actions {
        justify-content: flex-end;
        gap: 4px;
    }

    .row-action {
        display: inline-flex;
        min-height: 22px;
        align-items: center;
        gap: 4px;
        padding: 2px 5px;
        color: var(--text-secondary);
        background: var(--surface);
        border: 1px solid var(--rule-dim);
        cursor: pointer;
        font-family: Tahoma, Verdana, Arial, sans-serif;
        font-size: 10px;
        font-weight: 700;
        text-decoration: none;
    }

    .row-action:hover:not(:disabled) {
        color: var(--text);
        background: var(--selected);
        border-color: var(--rule);
    }

    .row-action.action-danger {
        color: var(--danger-text);
        background: var(--danger-surface);
        border-color: var(--danger-rule);
    }

    .row-action.action-danger:hover:not(:disabled) {
        background: var(--danger-hover);
    }

    .icon-row-action {
        width: 24px;
        justify-content: center;
        padding-inline: 0;
    }

    .empty-state,
    .loading-state,
    .empty-cell {
        color: var(--muted);
    }

    .empty-state,
    .loading-state {
        display: flex;
        width: 100%;
        height: 100%;
        min-height: 150px;
        align-items: center;
        justify-content: center;
        gap: 8px;
        background: var(--frame);
        font-size: 11px;
    }

    .empty-state i,
    .empty-cell i {
        font-size: 14px;
    }

    .empty-cell {
        height: 150px !important;
        background: var(--frame);
        text-align: center;
    }

    .empty-cell span {
        margin-left: 6px;
    }

    .loading-spinner {
        display: inline-block;
        width: 13px;
        height: 13px;
        flex: 0 0 auto;
        border: 2px solid var(--rule-dim);
        border-top-color: var(--text);
        border-radius: 50%;
        animation: recovery-spin 700ms linear infinite;
    }

    .recovery-workspace,
    .table-shell,
    .recovery-tabs {
        scrollbar-color: var(--rule) var(--frame);
        scrollbar-width: thin;
    }

    .recovery-workspace :global(*::-webkit-scrollbar) {
        width: 7px;
        height: 7px;
    }

    .recovery-workspace :global(*::-webkit-scrollbar-track) {
        background: var(--frame);
    }

    .recovery-workspace :global(*::-webkit-scrollbar-thumb) {
        background: var(--rule-dim);
        border: 1px solid var(--frame);
    }

    .recovery-workspace :global(*::-webkit-scrollbar-thumb:hover) {
        background: var(--rule);
    }

    @keyframes recovery-spin {
        to {
            transform: rotate(360deg);
        }
    }

    @media (max-width: 720px) {
        .recovery-toolbar {
            align-items: stretch;
            flex-direction: column;
        }

        .toolbar-actions,
        .toolbar-status {
            justify-content: space-between;
        }

        .toolbar-actions .button {
            flex: 1;
        }

        .action-column {
            width: 240px;
        }
    }

    @media (max-width: 760px) {
        .workspace-content.workflow-active {
            display: grid;
            min-height: 0;
            grid-template-rows: minmax(0, 1fr);
            overflow: hidden;
        }
    }

    @media (max-width: 640px) {
        /* On a phone the whole page scrolls. A boxed area that scrolls inside
           the page has room for one or two rows once the header and the
           bottom bar have taken theirs. */
        .recovery-overlay {
            height: auto;
            min-height: 0;
        }

        .recovery-workspace {
            min-height: 0;
            flex: none;
            overflow: visible;
        }

        .workspace-content,
        .workspace-content.workflow-active {
            flex: none;
            grid-template-rows: auto;
            overflow: visible;
        }

        .destruct-state {
            max-width: 130px;
            overflow: hidden;
            text-overflow: ellipsis;
            white-space: nowrap;
        }

        .recovery-toolbar {
            padding-right: max(8px, env(safe-area-inset-right));
            padding-left: max(8px, env(safe-area-inset-left));
        }

        .recovery-overlay select {
            font-size: 16px;
        }

        .button,
        .icon-button,
        .row-action {
            min-height: 44px;
        }

        .button,
        .row-action {
            font-size: 13px;
        }

        .icon-button {
            width: 44px;
            height: 44px;
        }

        .destruct-toggle,
        .scan-status {
            min-height: 44px;
        }

        .recovery-checkbox {
            width: 20px;
            height: 20px;
        }

        .recovery-tabs {
            padding-right: env(safe-area-inset-right);
            padding-left: env(safe-area-inset-left);
            scroll-snap-type: x proximity;
        }

        .recovery-tabs button {
            min-width: 116px;
            min-height: 44px;
            scroll-snap-align: start;
            font-size: 13px;
        }

        .workspace-content {
            padding-top: 5px;
            padding-right: max(5px, env(safe-area-inset-right));
            padding-bottom: max(5px, env(safe-area-inset-bottom));
            padding-left: max(5px, env(safe-area-inset-left));
        }

        .field-group select,
        .selector-refresh,
        .filter-summary,
        .investigate-channel-action {
            height: 44px;
            min-height: 44px;
        }

        .unindexed-channel-selector {
            display: grid;
            grid-template-columns: minmax(0, 1fr);
            align-items: stretch;
        }

        .unindexed-channel-selector .field-group,
        .filter-summary,
        .investigate-channel-action {
            width: 100%;
        }

        .filter-summary {
            justify-content: center;
            font-size: 12px;
        }

        .table-shell {
            height: auto;
            overflow: visible;
            background: var(--canvas);
            border: 0;
        }

        .recovery-table,
        .recovery-table tbody {
            display: block;
            width: 100%;
            min-width: 0;
        }

        .recovery-table thead {
            position: static;
            display: block;
            margin-bottom: 7px;
        }

        .recovery-table thead tr {
            display: block;
        }

        .recovery-table thead th:not(.selection-column) {
            display: none;
        }

        .recovery-table thead .selection-column {
            display: block;
            width: 100%;
            min-height: 44px;
            padding: 0;
            border: 1px solid var(--rule-dim);
            background: var(--frame);
            text-align: left;
        }

        .select-all-control {
            display: flex;
            width: 100%;
            min-height: 44px;
            align-items: center;
            justify-content: flex-start;
            gap: 9px;
            padding: 8px 10px;
        }

        .select-all-control > span {
            display: inline;
            color: var(--text-secondary);
            font-family: Tahoma, Verdana, Arial, sans-serif;
            font-size: 12px;
            font-weight: 700;
            letter-spacing: 0;
            text-transform: none;
        }

        .recovery-table tbody tr {
            display: grid;
            grid-template-columns: 44px minmax(0, 1fr);
            gap: 3px 8px;
            margin-bottom: 7px;
            padding: 9px;
            border: 1px solid var(--rule-dim);
        }

        .recovery-table tbody tr:last-child {
            margin-bottom: 0;
        }

        .recovery-table td {
            display: block;
            width: auto;
            height: auto;
            padding: 0;
            border: 0;
            overflow: visible;
            text-overflow: clip;
            white-space: normal;
        }

        .recovery-table .selection-column {
            display: grid;
            width: 44px;
            min-height: 44px;
            grid-column: 1;
            grid-row: 1 / span 3;
            align-self: start;
            place-items: center;
            padding: 0;
        }

        .row-selection-control {
            width: 44px;
            height: 44px;
        }

        .select-all-control .recovery-checkbox,
        .row-selection-control .recovery-checkbox {
            width: 20px;
            height: 20px;
        }

        .recovery-table .item-name {
            grid-column: 2;
            grid-row: 1;
            font-family: Tahoma, Verdana, Arial, sans-serif;
            font-size: 14px;
            font-weight: 700;
            line-height: 1.4;
            overflow-wrap: anywhere;
        }

        .mobile-item-path {
            display: block;
            margin-top: 4px;
            color: var(--muted);
            font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
            font-size: 11px;
            font-weight: 400;
            line-height: 1.4;
            overflow-wrap: anywhere;
        }

        .recovery-table .item-id {
            width: auto;
            grid-column: 2;
            grid-row: 2;
            color: var(--muted);
            font-size: 11px;
            line-height: 1.35;
            overflow-wrap: anywhere;
        }

        .mobile-cell-label {
            display: inline;
            color: var(--text-secondary);
            font-family: Tahoma, Verdana, Arial, sans-serif;
            font-weight: 700;
        }

        .mobile-cell-label--block {
            display: block;
            margin-bottom: 2px;
            color: var(--muted);
            font-size: 10px;
            letter-spacing: 0.04em;
            text-transform: uppercase;
        }

        .recovery-table .item-info {
            grid-column: 2;
            grid-row: 3;
            color: var(--muted);
            font-size: 11px;
            line-height: 1.45;
            overflow-wrap: anywhere;
        }

        .source-channel-id {
            overflow-wrap: anywhere;
        }

        .recovery-table .action-column {
            width: auto;
            grid-column: 1 / -1;
            grid-row: 4;
            margin-top: 6px;
            padding-top: 8px;
            border-top: 1px solid var(--rule-dim);
            text-align: left;
        }

        .row-actions {
            flex-wrap: wrap;
            justify-content: stretch;
            gap: 6px;
        }

        .row-action {
            min-width: 0;
            width: 100%;
            flex: 1 1 100%;
            justify-content: center;
            padding: 7px 10px;
        }

        .icon-row-action {
            width: 100%;
        }

        .icon-row-action::after {
            content: "Delete";
        }

        .channel-table-shell .recovery-table .action-column {
            grid-row: 3;
        }

        .channel-table-shell .recovery-table .selection-column {
            grid-row: 1 / span 2;
        }

        .recovery-table .empty-cell {
            min-height: 150px;
            grid-column: 1 / -1;
            align-content: center;
            padding: 24px 10px;
            text-align: center;
        }

        .mobile-load-more {
            display: block;
            padding: 8px 0 2px;
        }

        .mobile-load-more .button {
            width: 100%;
            flex-wrap: wrap;
        }

        .mobile-load-more span {
            color: var(--muted);
            font-size: 11px;
            font-weight: 400;
        }
    }

    @media (max-width: 430px) {
        .toolbar-status {
            align-items: stretch;
            flex-direction: column;
            gap: 5px;
        }

        .destruct-toggle,
        .scan-status {
            width: 100%;
        }

        .scan-status strong {
            flex: 1;
        }

        .notice {
            flex-wrap: wrap;
        }

        .notice-action {
            width: 100%;
            margin-left: 0;
        }
    }

    @media (prefers-reduced-motion: reduce) {
        .loading-spinner {
            animation-duration: 1.8s;
        }
    }
</style>
