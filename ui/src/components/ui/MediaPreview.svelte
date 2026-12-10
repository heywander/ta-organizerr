<script lang="ts">
    import { createEventDispatcher, onDestroy, onMount, tick } from "svelte";

    // The one Watch / Listen dialog. The server streams the original file
    // (range requests, so seeking works) or a temporary audio-only stream.
    // Nothing is changed by previewing.

    /** Full path of the file to play. */
    export let path: string;
    export let title = "";
    /** Short facts shown above the player, such as the video ID. */
    export let chips: string[] = [];
    export let mode: "video" | "audio" = "video";
    /** Which preview service allows this path. */
    export let service: "recovery" | "salvage" = "recovery";
    export let pathLabel = "Source file";

    const dispatch = createEventDispatcher<{ close: void }>();

    const ENDPOINTS = {
        recovery: { video: "/api/recovery/preview", audio: "/api/recovery/preview-audio" },
        salvage: { video: "/api/salvage/preview", audio: "/api/salvage/preview/audio" },
    };

    const STATUS_MESSAGES: Record<"video" | "audio", Record<number, string>> = {
        video: {
            401: "Your session expired. Sign in again before previewing media.",
            403: "The server refused access to this media file.",
            404: "The media file no longer exists at this path.",
            415: "This file type is not available for browser preview.",
            429: "Too many previews are already open. Close one and try again.",
            503: "The preview service is temporarily unavailable.",
        },
        audio: {
            401: "Your session expired. Sign in again before previewing media.",
            403: "The server refused access to this media file.",
            404: "The media file no longer exists at this path.",
            415: "This file type cannot be inspected for audio.",
            422: "No readable audio track was found in this file.",
            429: "Another Listen only preview is active. Close it and try again.",
            503: "The audio compatibility service is temporarily unavailable.",
        },
    };

    let url = "";
    let loading = false;
    let error: string | null = null;
    let element: HTMLMediaElement | null = null;
    let dialog: HTMLElement | null = null;
    let closeButton: HTMLButtonElement | null = null;
    let returnFocus: HTMLElement | null = null;
    let previousBodyOverflow = "";
    let sequence = 0;
    let request: AbortController | null = null;

    $: name = title || path.split("/").pop() || path;

    function unload() {
        if (!element) return;
        element.pause();
        element.removeAttribute("src");
        element.load();
        element = null;
    }

    function cancelRequest() {
        sequence += 1;
        request?.abort();
        request = null;
    }

    async function start(nextMode: "video" | "audio") {
        cancelRequest();
        unload();
        mode = nextMode;
        error = null;
        loading = true;
        url = "";

        const current = ++sequence;
        const controller = new AbortController();
        request = controller;
        const target = `${ENDPOINTS[service][nextMode]}?filepath=${encodeURIComponent(path)}`;
        try {
            const response = await fetch(target, { method: "HEAD", signal: controller.signal });
            if (!response.ok) {
                throw new Error(
                    STATUS_MESSAGES[nextMode][response.status] ||
                        `The preview request failed with status ${response.status}.`,
                );
            }
            if (current !== sequence) return;
            url = target;
        } catch (caught) {
            if ((caught as Error)?.name === "AbortError") return;
            if (current !== sequence) return;
            loading = false;
            error = caught instanceof Error ? caught.message : String(caught);
        } finally {
            if (current === sequence) request = null;
        }
    }

    function handleReady() {
        loading = false;
        error = null;
    }

    function handleMediaError() {
        loading = false;
        const code = element?.error?.code;
        const messages: Record<number, string> = {
            1: "Playback was cancelled before the file finished loading.",
            2: "The media stream was interrupted while loading.",
            3:
                mode === "audio"
                    ? "The audio-only preview could not be decoded. The file may not contain an audio track."
                    : "The browser could not decode this video. Try Listen only.",
            4:
                mode === "audio"
                    ? "The audio-only preview could not start. The server may be busy or FFmpeg may be unavailable."
                    : "This video format is not supported by the browser. Try Listen only.",
        };
        error =
            (code && messages[code]) ||
            "The media could not be loaded. It may be missing or unreadable.";
    }

    function close() {
        dispatch("close");
    }

    function handleKeydown(event: KeyboardEvent) {
        if (event.key === "Escape") {
            event.preventDefault();
            close();
            return;
        }
        if (event.key !== "Tab" || !dialog) return;
        const focusable = Array.from(
            dialog.querySelectorAll<HTMLElement>(
                'button:not(:disabled), video[controls], audio[controls], [href], [tabindex]:not([tabindex="-1"])',
            ),
        );
        if (focusable.length === 0) {
            event.preventDefault();
            return;
        }
        const first = focusable[0];
        const last = focusable[focusable.length - 1];
        const active = document.activeElement;
        if (!dialog.contains(active)) {
            event.preventDefault();
            (event.shiftKey ? last : first).focus();
        } else if (event.shiftKey && active === first) {
            event.preventDefault();
            last.focus();
        } else if (!event.shiftKey && active === last) {
            event.preventDefault();
            first.focus();
        }
    }

    onMount(() => {
        returnFocus =
            document.activeElement instanceof HTMLElement ? document.activeElement : null;
        previousBodyOverflow = document.body.style.overflow;
        document.body.style.overflow = "hidden";
        void start(mode);
        void tick().then(() => closeButton?.focus());
    });

    onDestroy(() => {
        cancelRequest();
        unload();
        if (typeof document !== "undefined") {
            document.body.style.overflow = previousBodyOverflow;
            // The page behind is still inert while this component is being
            // removed, so hand focus back once it is usable again.
            const target = returnFocus;
            setTimeout(() => {
                if (target?.isConnected) target.focus();
            }, 0);
        }
    });
</script>

<svelte:window on:keydown={handleKeydown} />

<section
    class="preview-backdrop"
    role="dialog"
    aria-modal="true"
    aria-labelledby="media-preview-title"
>
    <div bind:this={dialog} class="preview-dialog">
        <header class="preview-header">
            <div class="preview-heading">
                <div class="preview-eyebrow">
                    <i class="bi bi-play-btn" aria-hidden="true"></i>
                    Media preview
                </div>
                <h2 id="media-preview-title" title={name}>{name}</h2>
            </div>
            <button
                bind:this={closeButton}
                type="button"
                class="preview-close"
                on:click={close}
                aria-label="Close media preview"
                title="Close media preview"
            >
                <i class="bi bi-x-lg" aria-hidden="true"></i>
            </button>
        </header>

        <div class="preview-body">
            {#if chips.length > 0}
                <div class="preview-context" aria-label="Media context">
                    {#each chips as chip}
                        <span>{chip}</span>
                    {/each}
                </div>
            {/if}

            <div class="preview-mode-switch" role="group" aria-label="Preview mode">
                <button
                    type="button"
                    class:active={mode === "video"}
                    aria-pressed={mode === "video"}
                    on:click={() => void start("video")}
                >
                    <i class="bi bi-play-btn" aria-hidden="true"></i>
                    Watch
                </button>
                <button
                    type="button"
                    class:active={mode === "audio"}
                    aria-pressed={mode === "audio"}
                    on:click={() => void start("audio")}
                >
                    <i class="bi bi-headphones" aria-hidden="true"></i>
                    Listen only
                </button>
            </div>

            <div class="preview-media-frame" class:audio-mode={mode === "audio"}>
                {#if loading}
                    <div class="preview-loading" aria-live="polite">
                        <span class="preview-spinner"></span>
                        Loading archive media…
                    </div>
                {/if}

                {#if url}
                    {#if mode === "audio"}
                        <audio
                            bind:this={element}
                            class="preview-audio"
                            src={url}
                            controls
                            preload="metadata"
                            on:loadedmetadata={handleReady}
                            on:canplay={handleReady}
                            on:error={handleMediaError}
                        >
                            Your browser cannot play this audio preview.
                        </audio>
                    {:else}
                        <!-- svelte-ignore a11y_media_has_caption -->
                        <video
                            bind:this={element}
                            class="preview-media"
                            src={url}
                            controls
                            playsinline
                            preload="metadata"
                            on:loadedmetadata={handleReady}
                            on:canplay={handleReady}
                            on:error={handleMediaError}
                        >
                            Your browser cannot play this archive media.
                        </video>
                    {/if}
                {/if}
            </div>

            {#if error}
                <div class="preview-error" role="alert">
                    <i class="bi bi-exclamation-triangle" aria-hidden="true"></i>
                    <div>
                        <strong>Preview unavailable</strong>
                        <p>{error}</p>
                    </div>
                </div>
            {:else}
                <p class="preview-hint">
                    {mode === "audio"
                        ? "Listen only plays the first audio track through a temporary stream."
                        : "Watch streams the original file. Use Listen only when the browser cannot decode the video."}
                    Previewing changes nothing.
                </p>
            {/if}

            <div class="preview-path">
                <span>{pathLabel}</span>
                <code title={path}>{path}</code>
            </div>
        </div>

        <footer class="preview-footer">
            <button type="button" class="button" on:click={close}>Close preview</button>
        </footer>
    </div>
</section>

<style>
    .preview-backdrop {
        position: fixed;
        inset: 0;
        z-index: 120;
        display: grid;
        padding: 12px;
        place-items: center;
        background: rgb(24 28 22 / 94%);
    }

    .preview-dialog {
        display: flex;
        width: min(900px, 100%);
        max-height: calc(100dvh - 24px);
        flex-direction: column;
        overflow: hidden;
        border: 1px solid var(--line);
        background: var(--surface);
        color: var(--text);
        font-size: 12px;
    }

    .preview-header,
    .preview-footer {
        display: flex;
        flex: 0 0 auto;
        align-items: center;
        gap: 12px;
        padding: 7px 8px 7px 11px;
        background: var(--page-deep);
    }

    .preview-header {
        justify-content: space-between;
        border-bottom: 1px solid var(--line);
    }

    .preview-footer {
        justify-content: flex-end;
        border-top: 1px solid var(--line-soft);
    }

    .preview-heading {
        min-width: 0;
    }

    .preview-eyebrow {
        display: flex;
        align-items: center;
        gap: 6px;
        color: var(--text-muted);
        font-size: 10px;
        font-weight: 700;
        letter-spacing: 0.05em;
        text-transform: uppercase;
    }

    h2 {
        margin: 2px 0 0;
        overflow: hidden;
        color: var(--text);
        font-size: 13px;
        font-weight: 700;
        text-overflow: ellipsis;
        white-space: nowrap;
    }

    .preview-close {
        display: grid;
        width: 30px;
        height: 30px;
        flex: 0 0 auto;
        padding: 0;
        place-items: center;
        border: 1px solid var(--line-soft);
        border-radius: 0;
        background: var(--surface);
        color: var(--text-soft);
        cursor: pointer;
    }

    .preview-close:hover {
        background: var(--surface-hover);
        color: var(--text);
    }

    .preview-body {
        display: grid;
        min-height: 0;
        gap: 8px;
        overflow-y: auto;
        padding: 10px;
    }

    .preview-context {
        display: flex;
        flex-wrap: wrap;
        gap: 5px;
    }

    .preview-context span {
        max-width: 100%;
        overflow: hidden;
        padding: 2px 6px;
        border: 1px solid var(--line-soft);
        background: var(--page-deep);
        color: var(--text-soft);
        font-size: 10px;
        text-overflow: ellipsis;
        white-space: nowrap;
    }

    .preview-mode-switch {
        display: grid;
        width: min(320px, 100%);
        grid-template-columns: 1fr 1fr;
    }

    .preview-mode-switch button {
        display: inline-flex;
        min-height: 30px;
        align-items: center;
        justify-content: center;
        gap: 7px;
        border: 1px solid var(--line);
        border-radius: 0;
        background: var(--surface-raised);
        color: var(--text-soft);
        cursor: pointer;
        font: inherit;
        font-weight: 600;
    }

    .preview-mode-switch button + button {
        border-left: 0;
    }

    .preview-mode-switch button.active {
        background: var(--accent);
        border-color: var(--accent-strong);
        color: var(--page-deep);
    }

    .preview-media-frame {
        position: relative;
        display: grid;
        min-height: 220px;
        place-items: center;
        border: 1px solid var(--line-soft);
        background: #171a15;
    }

    .preview-media-frame.audio-mode {
        min-height: 110px;
        padding: 16px;
    }

    .preview-media {
        display: block;
        width: 100%;
        max-height: min(62dvh, 560px);
        background: #000;
    }

    .preview-audio {
        width: min(560px, 100%);
    }

    .preview-loading {
        position: absolute;
        inset: 0;
        z-index: 1;
        display: flex;
        align-items: center;
        justify-content: center;
        gap: 9px;
        background: rgb(23 26 21 / 85%);
        color: var(--text-soft);
        pointer-events: none;
    }

    .preview-spinner {
        width: 14px;
        height: 14px;
        border: 2px solid var(--line);
        border-top-color: var(--accent);
        border-radius: 50%;
        animation: preview-spin 900ms linear infinite;
    }

    @keyframes preview-spin {
        to {
            transform: rotate(360deg);
        }
    }

    .preview-error {
        display: flex;
        align-items: flex-start;
        gap: 9px;
        padding: 8px 10px;
        border: 1px solid var(--danger);
        color: #f0d4ce;
    }

    .preview-error p,
    .preview-hint {
        margin: 2px 0 0;
    }

    .preview-hint {
        color: var(--text-muted);
        font-size: 11px;
    }

    .preview-path {
        display: grid;
        gap: 2px;
    }

    .preview-path span {
        color: var(--text-muted);
        font-size: 9px;
        font-weight: 700;
        letter-spacing: 0.04em;
        text-transform: uppercase;
    }

    .preview-path code {
        color: var(--text-soft);
        font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
        font-size: 11px;
        overflow-wrap: anywhere;
    }

    @media (max-width: 640px) {
        .preview-backdrop {
            padding: 0;
        }

        .preview-dialog {
            width: 100%;
            height: 100dvh;
            max-height: 100dvh;
            border: 0;
        }

        .preview-header {
            padding-top: max(7px, env(safe-area-inset-top));
        }

        .preview-footer {
            padding-bottom: max(7px, env(safe-area-inset-bottom));
        }

        .preview-close,
        .preview-mode-switch button {
            min-height: 44px;
        }

        .preview-close {
            width: 44px;
        }

        .preview-media-frame {
            min-height: 180px;
        }
    }
</style>
