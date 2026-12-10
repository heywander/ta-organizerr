<script lang="ts">
    import { NAV_AREAS, tabHref, type NavTab } from "../../lib/nav";
    import { subnavControl } from "../../lib/subnav";

    export let area: string;
    export let current: string | null = null;

    $: definition = NAV_AREAS.find((item) => item.id === area);
    $: tabs = definition?.tabs ?? [];
    $: control = $subnavControl && $subnavControl.area === area ? $subnavControl : null;
    $: active = control ? control.current : current;

    function handleClick(event: MouseEvent, tab: NavTab) {
        if (
            !control ||
            event.button !== 0 ||
            event.metaKey ||
            event.ctrlKey ||
            event.shiftKey ||
            event.altKey
        )
            return;
        if (control.select(tab.id)) event.preventDefault();
    }
</script>

{#if tabs.length > 0}
    <nav class="subnav" aria-label={`${definition?.label ?? ""} sections`}>
        {#each tabs as tab (tab.id)}
            <a
                href={tabHref(tab)}
                aria-current={active === tab.id ? "page" : undefined}
                on:click={(event) => handleClick(event, tab)}
            >
                {tab.label}
                {#if control && control.counts[tab.id] > 0}
                    <span class="subnav__count">{control.counts[tab.id]}</span>
                {/if}
            </a>
        {/each}
    </nav>
{/if}
