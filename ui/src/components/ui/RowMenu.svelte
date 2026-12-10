<script lang="ts">
    import { createEventDispatcher, onDestroy, tick } from "svelte";

    // The "More" menu on a row: the actions that are not the row's main one.
    type MenuItem = {
        id: string;
        label: string;
        icon?: string;
        danger?: boolean;
        disabled?: boolean;
        /** Why the item is unavailable, or what it does. */
        title?: string;
        /** Makes the item a link instead of a button. */
        href?: string;
        /** Opens a link item in a new tab. */
        external?: boolean;
    };

    export let items: MenuItem[] = [];
    export let label = "More";
    /** Spoken name, for rows where "More" alone would be ambiguous. */
    export let ariaLabel = "";
    export let disabled = false;

    const dispatch = createEventDispatcher<{ select: string }>();

    let open = false;
    let trigger: HTMLButtonElement | null = null;
    let menu: HTMLDivElement | null = null;
    let top = 0;
    let left = 0;

    function entries(): HTMLElement[] {
        return Array.from(
            menu?.querySelectorAll<HTMLElement>('[role="menuitem"]:not([aria-disabled="true"])') ?? [],
        );
    }

    // Fixed coordinates, so a scrolling table or panel cannot clip the menu.
    function place() {
        if (!trigger || !menu) return;
        const anchor = trigger.getBoundingClientRect();
        const size = menu.getBoundingClientRect();
        const margin = 6;
        let nextLeft = anchor.right - size.width;
        if (nextLeft < margin) nextLeft = Math.min(anchor.left, window.innerWidth - size.width - margin);
        let nextTop = anchor.bottom + 2;
        if (nextTop + size.height > window.innerHeight - margin)
            nextTop = Math.max(margin, anchor.top - size.height - 2);
        left = Math.max(margin, nextLeft);
        top = nextTop;
    }

    async function openMenu(focusLast = false) {
        if (open || disabled) return;
        open = true;
        await tick();
        place();
        const list = entries();
        (focusLast ? list[list.length - 1] : list[0])?.focus();
        window.addEventListener("pointerdown", handleOutside, true);
        window.addEventListener("scroll", handleReflow, true);
        window.addEventListener("resize", handleReflow);
    }

    function closeMenu(returnFocus = false) {
        if (!open) return;
        open = false;
        window.removeEventListener("pointerdown", handleOutside, true);
        window.removeEventListener("scroll", handleReflow, true);
        window.removeEventListener("resize", handleReflow);
        if (returnFocus) trigger?.focus();
    }

    function handleOutside(event: Event) {
        const target = event.target as Node | null;
        if (target && (menu?.contains(target) || trigger?.contains(target))) return;
        closeMenu();
    }

    function handleReflow(event: Event) {
        // Scrolling inside the menu itself is fine; anything else moves the row.
        if (event.type === "scroll" && menu?.contains(event.target as Node)) return;
        closeMenu();
    }

    function handleTriggerKeydown(event: KeyboardEvent) {
        if (event.key === "ArrowDown") {
            event.preventDefault();
            void openMenu();
        } else if (event.key === "ArrowUp") {
            event.preventDefault();
            void openMenu(true);
        }
    }

    function handleMenuKeydown(event: KeyboardEvent) {
        const list = entries();
        const index = list.indexOf(document.activeElement as HTMLElement);
        if (event.key === "Escape") {
            event.preventDefault();
            event.stopPropagation();
            closeMenu(true);
        } else if (event.key === "Tab") {
            closeMenu();
        } else if (event.key === "ArrowDown") {
            event.preventDefault();
            list[(index + 1) % list.length]?.focus();
        } else if (event.key === "ArrowUp") {
            event.preventDefault();
            list[(index - 1 + list.length) % list.length]?.focus();
        } else if (event.key === "Home") {
            event.preventDefault();
            list[0]?.focus();
        } else if (event.key === "End") {
            event.preventDefault();
            list[list.length - 1]?.focus();
        }
    }

    function choose(item: MenuItem) {
        if (item.disabled) return;
        closeMenu(true);
        dispatch("select", item.id);
    }

    onDestroy(() => closeMenu());
</script>

{#if items.length > 0}
    <span class="row-menu">
        <button
            bind:this={trigger}
            type="button"
            class="button row-menu__trigger"
            aria-haspopup="menu"
            aria-expanded={open}
            aria-label={ariaLabel || undefined}
            {disabled}
            on:click={() => (open ? closeMenu() : void openMenu())}
            on:keydown={handleTriggerKeydown}
        >
            {label}
            <i class="bi bi-chevron-down" aria-hidden="true"></i>
        </button>
        {#if open}
            <!-- svelte-ignore a11y_no_static_element_interactions a11y_interactive_supports_focus -->
            <div
                bind:this={menu}
                class="row-menu__list"
                role="menu"
                aria-label={ariaLabel || label}
                style={`top:${top}px;left:${left}px`}
                on:keydown={handleMenuKeydown}
            >
                {#each items as item (item.id)}
                    {#if item.href && !item.disabled}
                        <a
                            role="menuitem"
                            tabindex="-1"
                            href={item.href}
                            target={item.external ? "_blank" : undefined}
                            rel={item.external ? "noopener noreferrer" : undefined}
                            title={item.title}
                            class:danger={item.danger}
                            on:click={() => closeMenu()}
                        >
                            {#if item.icon}<i class={`bi ${item.icon}`} aria-hidden="true"></i>{/if}
                            <span>{item.label}</span>
                            {#if item.external}<i class="bi bi-box-arrow-up-right row-menu__external" aria-hidden="true"></i>{/if}
                        </a>
                    {:else}
                        <button
                            type="button"
                            role="menuitem"
                            tabindex="-1"
                            aria-disabled={item.disabled ? "true" : undefined}
                            title={item.title}
                            class:danger={item.danger}
                            on:click={() => choose(item)}
                        >
                            {#if item.icon}<i class={`bi ${item.icon}`} aria-hidden="true"></i>{/if}
                            <span>{item.label}</span>
                        </button>
                    {/if}
                {/each}
            </div>
        {/if}
    </span>
{/if}

<style>
    .row-menu {
        display: inline-flex;
    }

    .row-menu__trigger {
        gap: 5px;
        white-space: nowrap;
    }

    .row-menu__trigger i {
        font-size: 9px;
    }

    .row-menu__list {
        position: fixed;
        z-index: 150;
        display: grid;
        min-width: 180px;
        max-width: min(320px, calc(100vw - 12px));
        max-height: min(360px, calc(100dvh - 12px));
        overflow-y: auto;
        padding: 3px;
        border: 1px solid var(--line, #778371);
        background: var(--surface-raised, #4a5746);
        box-shadow: 0 6px 18px rgb(0 0 0 / 40%);
    }

    .row-menu__list button,
    .row-menu__list a {
        display: flex;
        min-height: 30px;
        align-items: center;
        gap: 8px;
        padding: 5px 9px;
        border: 0;
        border-radius: 0;
        background: transparent;
        color: var(--text, #eef1eb);
        cursor: pointer;
        font: inherit;
        font-size: 12px;
        text-align: left;
        text-decoration: none;
    }

    .row-menu__list button:hover,
    .row-menu__list a:hover,
    .row-menu__list button:focus-visible,
    .row-menu__list a:focus-visible {
        background: var(--surface-hover, #52604d);
        outline: none !important;
    }

    .row-menu__list [aria-disabled="true"] {
        cursor: not-allowed;
        opacity: 0.5;
    }

    .row-menu__list .danger {
        color: #f1d3cc;
    }

    .row-menu__list i {
        width: 14px;
        flex: 0 0 auto;
        color: var(--text-muted, #dbe1d7);
        text-align: center;
    }

    .row-menu__list .danger i {
        color: var(--danger, #c7877b);
    }

    .row-menu__external {
        margin-left: auto;
        font-size: 10px;
    }

    @media (max-width: 760px) {
        .row-menu__list button,
        .row-menu__list a {
            min-height: 44px;
            font-size: 14px;
        }
    }
</style>
