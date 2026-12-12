<script lang="ts">
    import { tick } from "svelte";
    import { NAV_AREAS, tabHref, type NavTab } from "../../lib/nav";
    import { subnavControl } from "../../lib/subnav";

    export let area: string;
    export let current: string | null = null;

    $: definition = NAV_AREAS.find((item) => item.id === area);
    $: tabs = definition?.tabs ?? [];
    $: control = $subnavControl && $subnavControl.area === area ? $subnavControl : null;
    $: active = control ? control.current : current;

    let nav: HTMLElement | undefined;

    // The row scrolls sideways on a phone. Keep the current tab in view, so
    // the page never opens with its own tab off the edge of the screen.
    // `row` is a plain local on purpose: writing to a property of `nav`
    // itself would count as changing `nav` and run the statement below again,
    // without end.
    async function reveal(row: HTMLElement, _current: string | null) {
        await tick();
        const link = row.querySelector<HTMLElement>('[aria-current="page"]');
        if (!link || row.scrollWidth <= row.clientWidth) return;
        const offset =
            link.getBoundingClientRect().left - row.getBoundingClientRect().left + row.scrollLeft;
        row.scrollTo({ left: Math.max(0, offset - (row.clientWidth - link.offsetWidth) / 2) });
    }

    $: if (nav) reveal(nav, active);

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
    <nav class="subnav" aria-label={`${definition?.label ?? ""} sections`} bind:this={nav}>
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
