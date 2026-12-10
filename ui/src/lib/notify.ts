import { writable } from "svelte/store";

// Short results of an action ("Scan started"), shown in the corner of any
// page instead of a browser alert box.

export type ToastTone = "info" | "success" | "warning" | "error";

export type Toast = {
    id: number;
    message: string;
    tone: ToastTone;
    link?: { href: string; label: string };
};

export const toasts = writable<Toast[]>([]);

let nextId = 1;
const timers = new Map<number, ReturnType<typeof setTimeout>>();

export function dismissToast(id: number): void {
    const timer = timers.get(id);
    if (timer) clearTimeout(timer);
    timers.delete(id);
    toasts.update((items) => items.filter((item) => item.id !== id));
}

export function notify(
    message: string,
    options: { tone?: ToastTone; link?: { href: string; label: string } } = {},
): number {
    const id = nextId++;
    const tone = options.tone ?? "info";
    toasts.update((items) => [...items.slice(-4), { id, message, tone, link: options.link }]);
    // Problems stay until dismissed; everything else clears itself.
    if (tone !== "error" && tone !== "warning") {
        timers.set(id, setTimeout(() => dismissToast(id), 7000));
    }
    return id;
}
