<script lang="ts">
    import { notify } from "../lib/notify";
    import PageHeader from "./ui/PageHeader.svelte";

    type TaskName = "symlinks" | "cleanup" | "orphans" | "leftovers";
    let runningTask: TaskName | null = null;

    type Leftover = {
        root: string;
        name: string;
        files: number;
        size_bytes: number;
        directories: number;
        sample: string[];
    };
    let leftovers: Leftover[] | null = null;
    let removing = "";

    const LOG_LINK = { href: "/maintenance/log", label: "Open the activity log" };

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

    function messageFrom(error: unknown): string {
        return error instanceof Error ? error.message : String(error);
    }

    async function fixSymlinks() {
        if (
            !confirm(
                "Repair broken symlinks? This removes zero-byte crash remnants and rescans the library to recreate valid links.",
            )
        )
            return;

        runningTask = "symlinks";
        try {
            const res = await fetch("/api/maintenance/fix-symlinks", {
                method: "POST",
            });
            const data = await readResponse(res);
            if (data.status === "started") {
                notify("Symlink repair started.", { link: LOG_LINK });
            } else {
                notify(data.message || "The repair request did not start.", {
                    tone: "warning",
                });
            }
        } catch (error) {
            notify("Repair failed: " + messageFrom(error), { tone: "error" });
        } finally {
            runningTask = null;
        }
    }

    async function runCleanup() {
        if (!confirm("Remove empty channel and video directories?")) return;

        runningTask = "cleanup";
        try {
            const res = await fetch("/api/cleanup", { method: "POST" });
            await readResponse(res);
            notify("Cleanup started.", { link: LOG_LINK });
        } catch (error) {
            notify("Cleanup failed: " + messageFrom(error), { tone: "error" });
        } finally {
            runningTask = null;
        }
    }

    async function checkOrphans() {
        runningTask = "orphans";
        try {
            const res = await fetch("/api/check-orphans", { method: "POST" });
            const data = await readResponse(res);
            if (data.count === 0) {
                notify("No orphaned links found.", { tone: "success" });
            } else {
                notify(
                    `${data.count} orphaned ${data.count === 1 ? "link" : "links"} found.`,
                    {
                        tone: "warning",
                        link: { href: "/health/links", label: "Review them under Health › Links" },
                    },
                );
            }
        } catch (error) {
            notify("Orphan check failed: " + messageFrom(error), { tone: "error" });
        } finally {
            runningTask = null;
        }
    }

    async function findLeftovers(announce = true) {
        runningTask = "leftovers";
        try {
            const data = await readResponse(await fetch("/api/maintenance/leftover-folders"));
            leftovers = Array.isArray(data.folders) ? data.folders : [];
            if (announce && leftovers.length === 0) {
                notify("No leftover folders found.", { tone: "success" });
            }
        } catch (error) {
            notify("Could not look for leftover folders: " + messageFrom(error), { tone: "error" });
        } finally {
            runningTask = null;
        }
    }

    function sizeLabel(bytes: number): string {
        if (bytes < 1024) return `${bytes} B`;
        if (bytes < 1024 * 1024) return `${Math.round(bytes / 1024)} KB`;
        return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
    }

    async function removeLeftover(folder: Leftover) {
        const more = folder.files > folder.sample.length ? `\n… and ${folder.files - folder.sample.length} more` : "";
        if (
            !confirm(
                `Delete the leftover folder "${folder.name}"?\n\n` +
                    `It holds no links and no media, only ${folder.files} other ` +
                    `${folder.files === 1 ? "file" : "files"} (${sizeLabel(folder.size_bytes)}):\n` +
                    folder.sample.join("\n") + more +
                    "\n\nThis cannot be undone.",
            )
        )
            return;
        removing = `${folder.root}/${folder.name}`;
        try {
            const res = await fetch("/api/maintenance/leftover-folders/remove", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ root: folder.root, name: folder.name }),
            });
            await readResponse(res);
            notify(`Removed "${folder.name}".`, { tone: "success" });
            await findLeftovers(false);
        } catch (error) {
            notify("Could not remove the folder: " + messageFrom(error), { tone: "error" });
        } finally {
            removing = "";
        }
    }
</script>

<div class="maintenance-page">
    <PageHeader
        title="Maintenance tasks"
        icon="bi-tools"
        summary="Housekeeping for the library folders. One task starts at a time."
        helpId="maintenance.tasks"
    >
        <svelte:fragment slot="help">
            <p>
                These tasks only touch the organized library folders, never the downloads
                TubeArchivist manages. Progress is written to the activity log.
            </p>
            <p>A full library scan is started from the Library page.</p>
        </svelte:fragment>
    </PageHeader>

    <section class="panel" aria-label="Maintenance tasks">
        <div class="task-list">
            <div class="task-row">
                <span class="task-row__icon"><i class="bi bi-link-45deg"></i></span>
                <div class="task-row__copy">
                    <strong>Repair symlinks</strong>
                    <span>Remove zero-byte remnants and recreate valid library links.</span>
                </div>
                <button class="button-primary" on:click={fixSymlinks} disabled={runningTask !== null}>
                    <i class="bi bi-wrench-adjustable"></i>
                    {runningTask === "symlinks" ? "Starting…" : "Repair"}
                </button>
            </div>

            <div class="task-row">
                <span class="task-row__icon"><i class="bi bi-folder-minus"></i></span>
                <div class="task-row__copy">
                    <strong>Remove empty folders</strong>
                    <span>Delete empty channel and video directories left after moves.</span>
                </div>
                <button class="button" on:click={runCleanup} disabled={runningTask !== null}>
                    <i class="bi bi-trash3"></i>
                    {runningTask === "cleanup" ? "Starting…" : "Clean up"}
                </button>
            </div>

            <div class="task-row">
                <span class="task-row__icon"><i class="bi bi-search"></i></span>
                <div class="task-row__copy">
                    <strong>Check for orphaned links</strong>
                    <span>Count links whose target file is gone. Nothing is changed.</span>
                </div>
                <button class="button" on:click={checkOrphans} disabled={runningTask !== null}>
                    <i class="bi bi-link-45deg"></i>
                    {runningTask === "orphans" ? "Checking…" : "Check links"}
                </button>
            </div>

            <div class="task-row">
                <span class="task-row__icon"><i class="bi bi-folder-x"></i></span>
                <div class="task-row__copy">
                    <strong>Find leftover folders</strong>
                    <span>Old channel folders with no links or media left, only stray files such as posters.</span>
                </div>
                <button class="button" on:click={() => findLeftovers()} disabled={runningTask !== null}>
                    <i class="bi bi-search"></i>
                    {runningTask === "leftovers" ? "Looking…" : "Find"}
                </button>
            </div>
        </div>
    </section>

    {#if leftovers && leftovers.length > 0}
        <section class="panel" aria-labelledby="leftover-title">
            <div class="panel-header">
                <div>
                    <h2 class="section-title" id="leftover-title">Leftover folders</h2>
                    <p class="section-description">
                        These hold no links and no media. They are usually what remains after a
                        channel's videos moved to another folder.
                    </p>
                </div>
            </div>
            <div class="task-list">
                {#each leftovers as folder (`${folder.root}/${folder.name}`)}
                    <div class="task-row">
                        <span class="task-row__icon"><i class="bi bi-folder"></i></span>
                        <div class="task-row__copy">
                            <strong>{folder.name}</strong>
                            <span>
                                In {folder.root} · {folder.files}
                                {folder.files === 1 ? "file" : "files"} · {sizeLabel(folder.size_bytes)} ·
                                {folder.sample.slice(0, 3).join(", ")}{folder.files > 3 ? ", …" : ""}
                            </span>
                        </div>
                        <button
                            class="button-danger"
                            on:click={() => removeLeftover(folder)}
                            disabled={removing !== "" || runningTask !== null}
                        >
                            <i class="bi bi-trash3"></i>
                            {removing === `${folder.root}/${folder.name}` ? "Removing…" : "Remove"}
                        </button>
                    </div>
                {/each}
            </div>
        </section>
    {/if}
</div>

<style>
    .maintenance-page {
        display: grid;
        gap: 12px;
    }

    .task-list {
        display: grid;
    }

    .task-row {
        display: grid;
        grid-template-columns: 32px minmax(0, 1fr) auto;
        min-height: 58px;
        align-items: center;
        gap: 10px;
        padding: 8px 10px;
        border-bottom: 1px solid var(--line-soft);
        background: var(--surface);
    }

    .task-row:last-child {
        border-bottom: 0;
    }

    .task-row:hover {
        background: var(--surface-hover);
    }

    .task-row__icon {
        display: grid;
        width: 30px;
        height: 30px;
        place-items: center;
        border: 1px solid var(--line-soft);
        background: var(--page-deep);
        color: var(--accent);
    }

    .task-row__copy {
        display: grid;
        gap: 2px;
    }

    .task-row__copy strong {
        color: var(--text);
        font-size: 12px;
        font-weight: 600;
    }

    .task-row__copy span {
        color: var(--text-muted);
        font-size: 11px;
    }

    @media (max-width: 560px) {
        .task-row {
            grid-template-columns: 30px minmax(0, 1fr);
            padding: 10px;
        }

        .task-row > :global(button) {
            width: 100%;
            min-height: 44px;
            grid-column: 1 / -1;
        }

        .maintenance-page :global(button) {
            min-width: 44px;
            min-height: 44px;
        }
    }
</style>
