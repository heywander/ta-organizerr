// Small "open or closed" memory for help notes and collapsible panels, kept
// per browser. Nothing else about the interface is remembered.

const PREFIX = "tubesorter.open.";

export function rememberedOpen(id: string, fallback: boolean): boolean {
    if (!id || typeof window === "undefined") return fallback;
    try {
        const stored = window.localStorage.getItem(PREFIX + id);
        return stored === null ? fallback : stored === "1";
    } catch {
        return fallback;
    }
}

export function rememberOpen(id: string, open: boolean): void {
    if (!id || typeof window === "undefined") return;
    try {
        window.localStorage.setItem(PREFIX + id, open ? "1" : "0");
    } catch {
        // Private browsing or a full store: the choice just is not kept.
    }
}
