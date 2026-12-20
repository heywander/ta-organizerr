<script lang="ts">
    import { createEventDispatcher, tick } from "svelte";

    export let caseId: string;
    export let item: Record<string, any>;
    export let disabled = false;
    /** A name found in the Wayback Machine for this video, if any. */
    export let suggestion: Record<string, any> | null = null;

    const dispatch = createEventDispatcher<{
        saved: { item: Record<string, unknown> };
    }>();

    let title = "";
    let published = "";
    let sourceUrl = "";
    let notes = "";
    let syncedKey = "";
    let saving = false;
    let error: string | null = null;
    let savedNotice: string | null = null;

    function stored(value: unknown): string {
        return typeof value === "string" ? value : "";
    }

    function storedKey(next: Record<string, any>): string {
        return JSON.stringify([
            next.id,
            stored(next.manual_title),
            stored(next.manual_published),
            stored(next.metadata_source_url),
            stored(next.metadata_notes),
        ]);
    }

    // Re-seed the form only when the saved values change, so a list refresh
    // does not discard what the administrator is typing.
    $: if (storedKey(item) !== syncedKey) {
        syncedKey = storedKey(item);
        title = stored(item.manual_title);
        published = stored(item.manual_published);
        sourceUrl = stored(item.metadata_source_url);
        notes = stored(item.metadata_notes);
    }

    $: dirty =
        title.trim() !== stored(item.manual_title) ||
        published !== stored(item.manual_published) ||
        sourceUrl.trim() !== stored(item.metadata_source_url) ||
        notes.trim() !== stored(item.metadata_notes);
    $: isPublished = Boolean(item.organized_path);
    $: suffix = stored(item.original_suffix) || ".mp4";
    $: previewLabel = [published, title.trim().replace(/[\\/:*?"<>|]/g, "_")]
        .filter(Boolean)
        .join(" - ");
    $: previewName = previewLabel
        ? `${previewLabel} [${item.video_id}]${suffix}`
        : `${item.video_id}${suffix}`;
    $: currentName =
        stored(item.link_name) || `${item.video_id}${suffix}`;
    $: fieldId = `video-details-${item.id}`;

    async function save() {
        if (saving || disabled || !dirty) return;
        if (
            isPublished &&
            previewName !== currentName &&
            !confirm(
                `Rename the published link?\n\n${currentName}\n→ ${previewName}\n\nThe original download is not changed.`,
            )
        )
            return;
        saving = true;
        error = null;
        savedNotice = null;
        try {
            const response = await fetch(
                `/api/recovery/channel-cases/${encodeURIComponent(caseId)}/items/${encodeURIComponent(item.id)}/metadata`,
                {
                    method: "PATCH",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({
                        manual_title: title.trim() || null,
                        manual_published: published || null,
                        metadata_source_url: sourceUrl.trim() || null,
                        metadata_notes: notes.trim() || null,
                    }),
                },
            );
            const body = await response.json().catch(() => ({}));
            if (response.status === 401) {
                window.location.href = "/login";
                return;
            }
            if (!response.ok) {
                throw new Error(
                    body.error || `Request failed with status ${response.status}`,
                );
            }
            savedNotice = isPublished ? "Saved. Link renamed." : "Saved.";
            dispatch("saved", { item: body.item });
        } catch (value) {
            error = value instanceof Error ? value.message : String(value);
        } finally {
            saving = false;
        }
    }

    // Offered only while the video has no name of its own.
    /** Where a suggested name comes from, in the person's own terms. */
    function sourceName(entry: Record<string, any>): string {
        const kind = String(entry.kind || "");
        if (kind === "youtube") return "YouTube";
        if (kind === "tubearchivist") return entry.source_label || "TubeArchivist backup";
        if (kind.startsWith("snapshot")) return entry.source_label || "Saved list";
        return "Wayback";
    }

    // A name read back from an old folder lost its punctuation there, so an
    // archived page's title is offered in its place; a typed name is kept.
    $: replacesFolderName = Boolean(item.name_from_folder && stored(item.manual_title));
    $: offered =
        suggestion &&
        suggestion.title &&
        (!stored(item.manual_title) ||
            (item.name_from_folder && suggestion.title !== item.manual_title))
            ? suggestion
            : null;

    async function useSuggestion() {
        if (!offered || saving || disabled) return;
        title = String(offered.title);
        if (!published && offered.published) published = String(offered.published);
        if (!sourceUrl.trim() && offered.source_url) sourceUrl = String(offered.source_url);
        // Let the form notice it has changed before saving it.
        await tick();
        await save();
    }

    function discard() {
        syncedKey = "";
        error = null;
        savedNotice = null;
    }
</script>

{#if offered}
    <div class="video-suggestion">
        <span class="video-suggestion__label">
            <i class="bi bi-clock-history" aria-hidden="true"></i> {sourceName(offered)}{replacesFolderName ? ", replaces the folder name" : ""}
        </span>
        <span class="video-suggestion__title" title={offered.title}>{offered.title}</span>
        <span class="video-suggestion__date">
            {#if offered.published}
                {offered.published}{offered.published_precision === "day" ? " (estimated)" : ""}
            {:else if offered.published_hint}
                {offered.published_hint}
            {/if}
        </span>
        {#if offered.source_url}
            <a href={offered.source_url} target="_blank" rel="noopener noreferrer" title="Open the archived page">source ↗</a>
        {/if}
        <button type="button" on:click={useSuggestion} disabled={disabled || saving}>
            {saving ? "Saving…" : "Use this name"}
        </button>
    </div>
{/if}
<details class="video-details">
    <summary>
        <i class="bi bi-pencil-square" aria-hidden="true"></i>
        <span>{stored(item.manual_title) ? "Video name" : "Name this video"}</span>
        <code>{currentName}</code>
    </summary>
    <form class="video-details__form" on:submit|preventDefault={save}>
        <label for={`${fieldId}-title`}>Title</label>
        <input
            id={`${fieldId}-title`}
            bind:value={title}
            maxlength="200"
            autocomplete="off"
            placeholder="Leave empty to keep the video ID as the name"
            disabled={disabled || saving}
        />
        <div class="video-details__row">
            <div>
                <label for={`${fieldId}-date`}>Published date <small>(optional)</small></label>
                <input
                    id={`${fieldId}-date`}
                    type="date"
                    bind:value={published}
                    disabled={disabled || saving}
                />
            </div>
            <div>
                <label for={`${fieldId}-source`}>Where the name came from <small>(optional URL)</small></label>
                <input
                    id={`${fieldId}-source`}
                    type="url"
                    bind:value={sourceUrl}
                    maxlength="2000"
                    autocomplete="off"
                    spellcheck="false"
                    placeholder="https://web.archive.org/…"
                    disabled={disabled || saving}
                />
            </div>
        </div>
        <label for={`${fieldId}-notes`}>Notes <small>(optional)</small></label>
        <textarea
            id={`${fieldId}-notes`}
            bind:value={notes}
            maxlength="2000"
            rows="2"
            placeholder="For example: title confirmed by the uploader"
            disabled={disabled || saving}
        ></textarea>
        <div class="video-details__preview">
            <span>{isPublished ? "Link name after saving" : "Link name when published"}</span>
            <code>{previewName}</code>
            <small>The exact video ID always stays in the name. The original download is never renamed.</small>
        </div>
        {#if error}
            <p class="video-details__error" role="alert">{error}</p>
        {:else if savedNotice && !dirty}
            <p class="video-details__saved" role="status">{savedNotice}</p>
        {/if}
        <div class="video-details__actions">
            <button type="button" on:click={discard} disabled={!dirty || saving}>Discard</button>
            <button class="video-details__save" type="submit" disabled={!dirty || saving || disabled}>
                <i class="bi bi-check2" aria-hidden="true"></i>
                {saving ? "Saving…" : isPublished && previewName !== currentName ? "Save and rename link" : "Save"}
            </button>
        </div>
    </form>
</details>

<style>
    .video-suggestion { display: flex; flex-wrap: wrap; align-items: center; gap: 4px 8px; margin: 6px 0 0; padding: 5px 8px; border: 1px dashed var(--rule, var(--line)); background: var(--frame, var(--page-deep)); font-size: 10px; }
    .video-suggestion__label { display: inline-flex; align-items: center; gap: 4px; color: var(--muted, var(--text-muted)); font-weight: 700; text-transform: uppercase; letter-spacing: .04em; font-size: 9px; }
    .video-suggestion__label i { color: var(--accent); }
    .video-suggestion__title { min-width: 0; flex: 1 1 160px; color: var(--text); font-size: 11px; font-weight: 600; overflow-wrap: anywhere; }
    .video-suggestion__date { color: var(--muted, var(--text-muted)); }
    .video-suggestion a { color: var(--accent-strong, var(--accent)); }
    .video-suggestion button { min-height: 26px; padding: 2px 8px; border: 1px solid var(--accent-strong, var(--accent)); border-radius: 0; background: var(--accent); color: var(--page-deep, #2b3329); cursor: pointer; font: inherit; font-size: 10px; font-weight: 700; }
    .video-suggestion button:disabled { cursor: not-allowed; opacity: .55; }
    @media (max-width: 640px) { .video-suggestion button { min-height: 44px; } }
    .video-details { margin: 6px 0; border: 1px solid var(--rule-dim, var(--line-soft)); background: var(--frame, var(--page-deep)); }
    .video-details summary { display: flex; align-items: center; gap: 6px; min-height: 30px; padding: 5px 8px; cursor: pointer; color: var(--text-secondary, var(--text-soft)); font-size: 10px; font-weight: 700; }
    .video-details summary:focus-visible { outline: 2px solid var(--accent); outline-offset: -2px; }
    .video-details summary i { color: var(--accent); }
    .video-details summary span { flex: 0 0 auto; }
    .video-details summary code { min-width: 0; overflow: hidden; color: var(--muted, var(--text-muted)); font-size: 9px; font-weight: 400; text-overflow: ellipsis; white-space: nowrap; }
    .video-details__form { display: grid; gap: 5px; padding: 8px; border-top: 1px solid var(--rule-dim, var(--line-soft)); }
    .video-details__form label { color: var(--text-secondary, var(--text-soft)); font-size: 10px; font-weight: 700; }
    .video-details__form label small { color: var(--muted, var(--text-muted)); font-weight: 400; }
    .video-details__form input,
    .video-details__form textarea { width: 100%; min-width: 0; min-height: 32px; padding: 5px 7px; color: var(--text); background: var(--canvas, var(--page)); border: 1px solid var(--rule, var(--line)); border-radius: 0; font: inherit; font-size: 11px; }
    .video-details__form textarea { resize: vertical; }
    .video-details__row { display: grid; grid-template-columns: minmax(130px, 1fr) minmax(0, 2fr); gap: 8px; }
    .video-details__row > div { display: grid; gap: 5px; min-width: 0; }
    .video-details__preview { display: grid; gap: 2px; padding: 6px; border: 1px solid var(--rule-dim, var(--line-soft)); }
    .video-details__preview span { color: var(--muted, var(--text-muted)); font-size: 8px; font-weight: 700; letter-spacing: .05em; text-transform: uppercase; }
    .video-details__preview code { color: var(--text-secondary, var(--text-soft)); font-size: 10px; overflow-wrap: anywhere; }
    .video-details__preview small { color: var(--muted, var(--text-muted)); font-size: 9px; }
    .video-details__error { margin: 0; color: var(--danger-text, #f0d7cf); font-size: 10px; }
    .video-details__saved { margin: 0; color: var(--success); font-size: 10px; }
    .video-details__actions { display: flex; justify-content: flex-end; gap: 6px; }
    .video-details__actions button { min-height: 28px; padding: 4px 9px; color: var(--text); background: var(--surface-raised, var(--surface)); border: 1px solid var(--rule, var(--line)); border-radius: 0; font: inherit; font-size: 10px; cursor: pointer; }
    .video-details__actions button:disabled { cursor: not-allowed; opacity: .55; }
    .video-details__actions .video-details__save { border-color: var(--accent); font-weight: 700; }

    @media (max-width: 600px) {
        .video-details summary { min-height: 44px; font-size: 12px; }
        .video-details__row { grid-template-columns: minmax(0, 1fr); }
        .video-details__form input,
        .video-details__form textarea { min-height: 44px; font-size: 16px; }
        .video-details__actions button { min-height: 44px; flex: 1; font-size: 12px; }
    }
</style>
