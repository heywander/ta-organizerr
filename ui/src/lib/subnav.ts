import { writable } from "svelte/store";

// A page whose sub-tabs switch in place (Recovery) takes over the sub-tab row
// the layout already rendered: it names the current tab, supplies counts, and
// handles a click itself instead of letting the link reload the page.
export type SubnavControl = {
    area: string;
    current: string;
    counts: Record<string, number>;
    /** Return true when the tab was switched in place. */
    select: (tabId: string) => boolean;
};

export const subnavControl = writable<SubnavControl | null>(null);
