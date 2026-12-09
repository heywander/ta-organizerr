<script lang="ts">
    import { createEventDispatcher } from "svelte";

    export let caseId: string;
    export let currentName = "";
    export let folderName = "";
    export let hasPublishedLinks = false;
    export let disabled = false;

    const dispatch = createEventDispatcher<{
        renamed: { case: Record<string, unknown> };
    }>();

    let name = "";
    let syncedName: string | null = null;
    let saving = false;
    let error: string | null = null;

    $: if (currentName !== syncedName) {
        syncedName = currentName;
        name = currentName;
    }
    $: trimmed = name.trim();
    $: dirty = trimmed !== "" && trimmed !== currentName;
    // Keep any designation marker the server appended after [Recovered].
    $: trailingMarkers = folderName.includes("[Recovered]")
        ? folderName.slice(folderName.indexOf("[Recovered]") + "[Recovered]".length)
        : "";
    $: nextFolder = `${trimmed} [Recovered]${trailingMarkers}`;

    async function rename() {
        if (!dirty || saving || disabled) return;
        if (
            hasPublishedLinks &&
            !confirm(
                `Rename the published channel folder?\n\n${folderName}\n→ ${nextFolder}\n\nThe folder is renamed in place with every link inside it. Original downloads are not changed. Media servers will see it as a new folder.`,
            )
        )
            return;
        saving = true;
        error = null;
        try {
            const response = await fetch(
                `/api/recovery/channel-cases/${encodeURIComponent(caseId)}`,
                {
                    method: "PATCH",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({ target_channel_name: trimmed }),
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
            dispatch("renamed", { case: body.case });
        } catch (value) {
            error = value instanceof Error ? value.message : String(value);
        } finally {
            saving = false;
        }
    }
</script>

<details class="channel-rename">
    <summary>
        <i class="bi bi-pencil-square" aria-hidden="true"></i>
        <span>Rename this channel</span>
        <code>{folderName}</code>
    </summary>
    <form on:submit|preventDefault={rename}>
        <label for={`channel-rename-${caseId}`}>Channel name</label>
        <div class="channel-rename__controls">
            <input
                id={`channel-rename-${caseId}`}
                bind:value={name}
                maxlength="160"
                autocomplete="off"
                spellcheck="false"
                disabled={disabled || saving}
            />
            <button type="submit" disabled={!dirty || saving || disabled}>
                <i class="bi bi-check2" aria-hidden="true"></i>
                {saving ? "Renaming…" : "Rename"}
            </button>
        </div>
        {#if dirty}
            <p class="channel-rename__preview">New folder: <code>{nextFolder}</code></p>
        {/if}
        <p class="channel-rename__help">
            {hasPublishedLinks
                ? "The published folder is renamed in place, so its links and anything else inside move with it."
                : "Nothing is published yet, so only the saved name changes."}
            The raw channel ID stays attached to the investigation.
        </p>
        {#if error}
            <p class="channel-rename__error" role="alert">{error}</p>
        {/if}
    </form>
</details>

<style>
    .channel-rename { border: 1px solid var(--rule-dim, var(--line-soft)); background: var(--frame, var(--page-deep)); }
    .channel-rename summary { display: flex; align-items: center; gap: 6px; min-height: 32px; padding: 6px 8px; cursor: pointer; color: var(--text-secondary, var(--text-soft)); font-size: 11px; font-weight: 700; }
    .channel-rename summary:focus-visible { outline: 2px solid var(--accent); outline-offset: -2px; }
    .channel-rename summary i { color: var(--accent); }
    .channel-rename summary span { flex: 0 0 auto; }
    .channel-rename summary code { min-width: 0; overflow: hidden; color: var(--muted, var(--text-muted)); font-size: 10px; font-weight: 400; text-overflow: ellipsis; white-space: nowrap; }
    .channel-rename form { display: grid; gap: 6px; padding: 8px; border-top: 1px solid var(--rule-dim, var(--line-soft)); }
    .channel-rename label { color: var(--text-secondary, var(--text-soft)); font-size: 10px; font-weight: 700; }
    .channel-rename__controls { display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: 6px; }
    .channel-rename input { min-width: 0; min-height: 32px; padding: 5px 8px; color: var(--text); background: var(--canvas, var(--page)); border: 1px solid var(--rule, var(--line)); border-radius: 0; font: inherit; font-size: 11px; }
    .channel-rename button { min-height: 32px; padding: 4px 10px; color: var(--text); background: var(--surface-raised, var(--surface)); border: 1px solid var(--accent); border-radius: 0; font: inherit; font-size: 10px; font-weight: 700; cursor: pointer; }
    .channel-rename button:disabled { cursor: not-allowed; opacity: .55; }
    .channel-rename p { margin: 0; color: var(--muted, var(--text-muted)); font-size: 10px; line-height: 1.45; }
    .channel-rename p code { color: var(--text-secondary, var(--text-soft)); overflow-wrap: anywhere; }
    .channel-rename .channel-rename__error { color: var(--danger-text, #f0d7cf); }

    @media (max-width: 600px) {
        .channel-rename summary { min-height: 44px; font-size: 12px; }
        .channel-rename__controls { grid-template-columns: minmax(0, 1fr); }
        .channel-rename input { min-height: 44px; font-size: 16px; }
        .channel-rename button { min-height: 44px; font-size: 12px; }
    }
</style>
