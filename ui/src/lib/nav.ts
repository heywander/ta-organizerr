// The one description of where everything lives. The top bar, the sub-tab
// row and the Recovery workspace all read it, so a page is listed once.

export type NavTab = {
    id: string;
    label: string;
    /** Page the tab lives on, without a query string. */
    path: string;
    /** Set when several tabs share one page and switch in place. */
    query?: string;
};

export type NavArea = {
    id: string;
    label: string;
    icon: string;
    path: string;
    tabs: NavTab[];
};

export const NAV_AREAS: NavArea[] = [
    { id: "library", label: "Library", icon: "bi-grid-1x2-fill", path: "/", tabs: [] },
    {
        id: "health",
        label: "Health",
        icon: "bi-heart-pulse",
        path: "/health",
        tabs: [
            { id: "files", label: "Files", path: "/health" },
            { id: "links", label: "Links", path: "/health/links" },
            { id: "availability", label: "Online availability", path: "/health/availability" },
        ],
    },
    {
        id: "recovery",
        label: "Recovery",
        icon: "bi-bandaid",
        path: "/recovery",
        tabs: [
            { id: "unindexed", label: "Unindexed", path: "/recovery" },
            { id: "rebuild", label: "Rebuild channels", path: "/recovery", query: "tab=rebuild" },
            { id: "jobs", label: "Jobs", path: "/recovery", query: "tab=jobs" },
            { id: "cleanup", label: "Clean up", path: "/recovery", query: "tab=cleanup" },
            { id: "salvage", label: "Salvage a file", path: "/recovery/salvage" },
        ],
    },
    {
        id: "maintenance",
        label: "Maintenance",
        icon: "bi-tools",
        path: "/maintenance",
        tabs: [
            { id: "tasks", label: "Tasks", path: "/maintenance" },
            { id: "channels", label: "Channel names", path: "/maintenance/channels" },
            { id: "hidden", label: "Hidden channels", path: "/maintenance/hidden" },
            { id: "transcode", label: "Transcode", path: "/maintenance/transcode" },
            { id: "log", label: "Activity log", path: "/maintenance/log" },
        ],
    },
];

export function tabHref(tab: NavTab): string {
    return tab.query ? `${tab.path}?${tab.query}` : tab.path;
}

/** The area and sub-tab a page path belongs to. */
export function locate(path: string): { area: NavArea | null; tab: NavTab | null } {
    const clean = path.replace(/\/+$/, "") || "/";
    for (const area of NAV_AREAS) {
        const tab = area.tabs.find((item) => item.path === clean && !item.query);
        if (tab) return { area, tab };
        if (area.path === clean) return { area, tab: null };
    }
    return { area: null, tab: null };
}
