/**
 * The page shell both entries share: the nav, section switching and one stop handle.
 * Takes every document-derived input from its entry (SPECIFICATION.md Part H.2, H.3).
 */

import { initNav } from "./nav.js";
import { renderSection } from "./render.js";

/** @typedef {import("./definitions.js").SiteDefinitions} SiteDefinitions */
/** @typedef {import("./poll-manager.js").Visibility} Visibility */
/** @typedef {{current: () => string | null, push: (key: string) => void, onPop: (cb: (key: string | null) => void) => () => void}} SectionHistory */

/**
 * The open section as the URL's `#<key>`, one entry per selection from the menu, so Back and Forward walk the sections.
 * @param {Window} win
 * @returns {SectionHistory}
 */
export function historyOf(win) {
    const current = () => (win.location.hash.length > 1 ? win.location.hash.slice(1) : null);
    return {
        current,
        push: (key) => win.history.pushState({ section: key }, "", `#${key}`),
        onPop: (cb) => {
            const listener = () => cb(current());
            win.addEventListener("popstate", listener);
            return () => win.removeEventListener("popstate", listener);
        },
    };
}

/**
 * Starts the nav and the section the history names (else the landing one).
 * @param {{
 *   defs: SiteDefinitions,
 *   elements: {appShellEl: HTMLElement, mainEl: HTMLElement, drawerEl: HTMLElement, hamburgerEl: HTMLElement, backdropEl: HTMLElement},
 *   keyTarget: EventTarget,
 *   visibility: Visibility,
 *   history: SectionHistory,
 * }} options
 * @returns {() => void} stop: ends the section and every listener the shell added.
 */
export function startShell({ defs, elements, keyTarget, visibility, history }) {
    const { mainEl, ...navElements } = elements;
    let stopped = false;
    /** @type {string | null} */
    let currentKey = null;
    let stopSection = () => { /* no section rendered yet - replaced on the first select */ };
    /** @param {string | null} key */
    const knownOrLanding = (key) => defs.sections.find((entry) => entry.key === key)?.key ?? defs.landingSection;

    const nav = initNav({ defs, ...navElements, keyTarget, onSelect: (key) => selectSection(key, { push: true }) });
    const removePop = history.onPop((key) => selectSection(knownOrLanding(key)));

    /**
     * @param {string} key
     * @param {{push?: boolean}} [options]
     */
    function selectSection(key, { push = false } = {}) {
        const section = defs.sections.find((entry) => entry.key === key);
        if (section === undefined) {
            return; // unreachable - narrows the type for tsc: keys come from defs.sections
        }
        if (push && key !== currentKey) {
            history.push(key);
        }
        currentKey = key;
        stopSection();
        nav.setCurrent(key);
        stopSection = renderSection(defs, section, mainEl, { visibility });
    }

    function stop() {
        if (stopped) {
            return;
        }
        stopped = true;
        stopSection();
        nav.dispose();
        removePop();
    }

    selectSection(knownOrLanding(history.current()));
    return stop;
}

/**
 * The document's visibility as the poll loops read it.
 * @param {Document} doc
 * @returns {Visibility}
 */
export function visibilityOf(doc) {
    return {
        isHidden: () => doc.visibilityState === "hidden",
        onChange: (cb) => {
            doc.addEventListener("visibilitychange", cb);
            return () => doc.removeEventListener("visibilitychange", cb);
        },
    };
}
