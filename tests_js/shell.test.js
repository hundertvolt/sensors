// Tests js/shell.js: section switching, history and the stop handle.
import { afterEach, describe, expect, it, vi } from "vitest";
import { historyOf, startShell, visibilityOf } from "../js/shell.js";

/** @type {import("../js/definitions.js").SiteDefinitions} */
const DEFS = {
    device: { id: "fixture-device", displayName: "Fixture Device" },
    landingSection: "measurements",
    defaultPollIntervalMs: 3000,
    sections: [
        { key: "measurements", label: "Measurements", rest: { get: "/measurements" }, pollGroup: "settings", groups: [] },
        { key: "status", label: "Status", rest: { get: "/status" }, pollGroup: "settings", groups: [] },
    ],
};

/**
 * @param {unknown} body
 * @param {number} [status]
 */
function json(body, status = 200) {
    return new Response(JSON.stringify(body), { status });
}

/**
 * Answers /status and /measurements empty and every path in `routes` its own way; 404 otherwise.
 * @param {{routes?: Record<string, (init: RequestInit | undefined) => Promise<Response>>}} [options]
 */
function installFetchStub({ routes = {} } = {}) {
    const stub = vi.fn((/** @type {RequestInfo | URL} */ input, /** @type {RequestInit | undefined} */ init) => {
        const path = String(input);
        const route = routes[path];
        if (route !== undefined) {
            return route(init);
        }
        if (path === "/status" || path === "/measurements") {
            return Promise.resolve(json({}));
        }
        return Promise.resolve(json({ res: "ERR", code: 404, descr: "Not found", result: {} }, 404));
    });
    window.fetch = stub;
    return {
        /** @param {string} path */
        count: (path) => stub.mock.calls.filter(([input]) => String(input) === path).length,
        total: () => stub.mock.calls.length,
    };
}

/**
 * GETs held on the wire until the test answers them, each rejecting once its signal aborts as a real fetch does;
 * `events` logs every send and answer in order.
 */
function wireRecorder() {
    /** @type {{signal: AbortSignal | null | undefined, answer: () => void}[]} */
    const wire = [];
    /** @type {string[]} */
    const events = [];
    /**
     * @param {string} path
     * @param {RequestInit | undefined} init
     * @returns {Promise<Response>}
     */
    const hold = (path, init) => new Promise((resolve, reject) => {
        init?.signal?.addEventListener("abort", () => reject(new DOMException("Aborted", "AbortError")));
        events.push(`sent ${path}`);
        const answer = () => {
            events.push(`answered ${path}`);
            resolve(json({}));
        };
        wire.push({ signal: init?.signal, answer });
    });
    return { wire, events, hold };
}

function buildElements() {
    const appShellEl = document.createElement("div");
    const mainEl = document.createElement("main");
    const drawerEl = document.createElement("nav");
    const hamburgerEl = document.createElement("button");
    const backdropEl = document.createElement("div");
    const elements = { appShellEl, mainEl, drawerEl, hamburgerEl, backdropEl };
    document.body.append(...Object.values(elements));
    return elements;
}

/** @param {boolean} [startHidden] */
function fakeVisibility(startHidden = false) {
    let hidden = startHidden;
    /** @type {Set<() => void>} */
    const listeners = new Set();
    return {
        /** @type {import("../js/poll-manager.js").Visibility} */
        source: {
            isHidden: () => hidden,
            onChange: (callback) => {
                listeners.add(callback);
                return () => {
                    listeners.delete(callback);
                };
            },
        },
        /** @param {boolean} value */
        setHidden(value) {
            hidden = value;
            for (const callback of [...listeners]) {
                callback();
            }
        },
        get listenerCount() {
            return listeners.size;
        },
    };
}

/**
 * A section history the test drives: `pop(key)` is the browser's Back or Forward landing on that entry.
 * @param {string | null} [initial]
 */
function fakeHistory(initial = null) {
    let current = initial;
    /** @type {string[]} */
    const pushed = [];
    /** @type {Set<(key: string | null) => void>} */
    const listeners = new Set();
    return {
        source: {
            current: () => current,
            /** @param {string} key */
            push: (key) => {
                pushed.push(key);
                current = key;
            },
            /** @param {(key: string | null) => void} callback */
            onPop: (callback) => {
                listeners.add(callback);
                return () => {
                    listeners.delete(callback);
                };
            },
        },
        pushed,
        /** @param {string | null} key */
        pop(key) {
            current = key;
            for (const callback of [...listeners]) {
                callback(key);
            }
        },
        get listenerCount() {
            return listeners.size;
        },
    };
}

/**
 * The listeners still registered on `target`: every (type, listener) added and not removed since the spies began.
 * @param {EventTarget} target
 * @returns {() => number}
 */
function listenerCounter(target) {
    const added = vi.spyOn(target, "addEventListener");
    const removed = vi.spyOn(target, "removeEventListener");
    return () => added.mock.calls.filter(([type, listener]) => !removed.mock.calls.some(([t, l]) => t === type && l === listener)).length;
}

/** @param {HTMLElement} mainEl */
function headingOf(mainEl) {
    return mainEl.querySelector(".section-heading")?.textContent;
}

describe("startShell", () => {
    const originalFetch = window.fetch;
    /** @type {ReturnType<typeof buildElements> | undefined} */
    let elements;
    /** @type {(() => void) | undefined} */
    let stop;

    afterEach(() => {
        stop?.();
        stop = undefined;
        window.fetch = originalFetch;
        for (const el of Object.values(elements ?? {})) {
            el.remove();
        }
    });

    /**
     * @param {{
     *   defs?: import("../js/definitions.js").SiteDefinitions, visibility?: ReturnType<typeof fakeVisibility>,
     *   history?: ReturnType<typeof fakeHistory>, keyTarget?: EventTarget,
     * }} [parts]
     */
    function start({ defs = DEFS, visibility = fakeVisibility(), history = fakeHistory(), keyTarget = new EventTarget() } = {}) {
        elements = buildElements();
        stop = startShell({ defs, elements, keyTarget, visibility: visibility.source, history: history.source });
        return { elements, visibility, history, keyTarget };
    }

    it("opens the landing section, and leaves no timer, listener or request behind once stopped", async () => {
        vi.useFakeTimers();
        const requests = installFetchStub();
        const keyTarget = new EventTarget();
        const keyListeners = listenerCounter(keyTarget);
        const { elements: shown, visibility, history } = start({ keyTarget });
        await vi.waitFor(() => expect(requests.count("/measurements")).toBe(1));
        expect(headingOf(shown.mainEl)).toBe("Measurements");
        expect(keyListeners()).toBe(1);

        stop?.();
        stop = undefined;
        const before = requests.total();
        await vi.advanceTimersByTimeAsync(10 * DEFS.defaultPollIntervalMs);

        expect(requests.total()).toBe(before);
        expect(vi.getTimerCount()).toBe(0);
        expect(keyListeners()).toBe(0);
        expect(visibility.listenerCount).toBe(0);
        expect(history.listenerCount).toBe(0);
    });

    it("leaves one set of listeners after start, stop and start again", () => {
        installFetchStub();
        const keyTarget = new EventTarget();
        const keyListeners = listenerCounter(keyTarget);
        const visibility = fakeVisibility();
        const history = fakeHistory();
        start({ keyTarget, visibility, history });
        const firstCounts = [keyListeners(), visibility.listenerCount, history.listenerCount];
        stop?.();

        start({ keyTarget, visibility, history });

        expect([keyListeners(), visibility.listenerCount, history.listenerCount]).toEqual(firstCounts);
        expect(firstCounts[0]).toBe(1);
    });

    it("pushes one history entry per menu selection of another section, none for the current one", () => {
        installFetchStub();
        const { elements: shown, history } = start();
        const statusLink = /** @type {HTMLElement} */ (shown.drawerEl.querySelector('[data-section-key="status"]'));

        statusLink.click();
        statusLink.click();

        expect(history.pushed).toEqual(["status"]);
        expect(headingOf(shown.mainEl)).toBe("Status");
        expect(statusLink.getAttribute("aria-current")).toBe("page");
    });

    it("selects the popped section without pushing: Back, then Forward, then back to the landing entry", () => {
        installFetchStub();
        const { elements: shown, history } = start();
        /** @type {HTMLElement} */ (shown.drawerEl.querySelector('[data-section-key="status"]')).click();

        history.pop(null);
        expect(headingOf(shown.mainEl)).toBe("Measurements");
        history.pop("status");
        expect(headingOf(shown.mainEl)).toBe("Status");
        history.pop("measurements");
        expect(headingOf(shown.mainEl)).toBe("Measurements");

        expect(history.pushed).toEqual(["status"]);
        const current = shown.drawerEl.querySelector('[aria-current="page"]');
        expect(current?.getAttribute("data-section-key")).toBe("measurements");
    });

    it("on a switch lets the left section's GET on the wire end before the next section's first GET, and a page stop right after a switch aborts it", async () => {
        const { wire, events, hold } = wireRecorder();
        let statusGets = 0;
        installFetchStub({
            routes: {
                "/measurements": (init) => hold("/measurements", init),
                // The status section's first GET stays on the wire.
                "/status": (init) => {
                    statusGets += 1;
                    return hold("/status", init);
                },
            },
        });
        const { elements: shown } = start();
        /** @param {string} key */
        const select = (key) => /** @type {HTMLElement} */ (shown.drawerEl.querySelector(`[data-section-key="${key}"]`)).click();
        await vi.waitFor(() => expect(events).toEqual(["sent /measurements"]));

        select("status");
        await new Promise((resolve) => {
            setTimeout(resolve, 50);
        });
        expect(wire[0]?.signal?.aborted).toBe(false);
        expect(statusGets).toBe(0);
        wire[0]?.answer();
        await vi.waitFor(() => expect(events).toEqual(["sent /measurements", "answered /measurements", "sent /status"]));

        select("measurements");
        stop?.();
        stop = undefined;
        await vi.waitFor(() => expect(wire[1]?.signal?.aborted).toBe(true));
    });

    it("opens a deep-linked section, and the landing section for an unknown key, pushing nothing", () => {
        installFetchStub();
        const deepLink = start({ history: fakeHistory("status") });
        expect(headingOf(deepLink.elements.mainEl)).toBe("Status");
        stop?.();
        for (const el of Object.values(deepLink.elements)) {
            el.remove();
        }

        const unknown = start({ history: fakeHistory("no-such-section") });

        expect(headingOf(unknown.elements.mainEl)).toBe("Measurements");
        expect([deepLink.history.pushed, unknown.history.pushed]).toEqual([[], []]);
    });
});

describe("historyOf and visibilityOf", () => {
    const originalUrl = window.location.href;

    afterEach(() => {
        window.history.replaceState(null, "", originalUrl);
    });

    it("reads the section from the URL hash, pushes one entry per key and reports a Back as a pop", async () => {
        const history = historyOf(window);
        expect(history.current()).toBeNull();

        history.push("status");
        expect(window.location.hash).toBe("#status");
        expect(history.current()).toBe("status");

        /** @type {(string | null)[]} */
        const popped = [];
        const removePop = history.onPop((key) => popped.push(key));
        window.history.back();
        await vi.waitFor(() => expect(popped).toEqual([null]));
        removePop();
        window.history.forward();
        await vi.waitFor(() => expect(history.current()).toBe("status"));
        expect(popped).toEqual([null]);
    });

    it("reads the document's visibility and reports each change until released", () => {
        const visibility = visibilityOf(document);
        expect(visibility.isHidden()).toBe(document.visibilityState === "hidden");
        const changes = vi.fn();
        const release = visibility.onChange(changes);

        document.dispatchEvent(new Event("visibilitychange"));
        release();
        document.dispatchEvent(new Event("visibilitychange"));

        expect(changes).toHaveBeenCalledTimes(1);
    });
});
