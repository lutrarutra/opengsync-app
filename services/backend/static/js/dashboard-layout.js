// Insider dashboard layout: a VS Code-style dock of panels. Tabs can be reordered, moved between groups,
// dropped on a group's edge to split it and hidden (right-click); the dividers between groups are draggable.
// Hidden panels can be peeked at from a group's ⋯ menu: a click opens a temporary (italic) preview tab that
// is never saved, dragging the panel (from the menu or its preview tab) into the layout keeps it.
// The server renders every panel once into a hidden store; this module moves those nodes into the layout
// (never re-creating them, so htmx-loaded content survives). The layout lives only in a long-lived cookie.
//
// Layout model (short keys keep the cookie small):
//   split: {s: "row" | "col", z: [fractions summing to 1], c: [children]}
//   group: {t: [panel ids], a: active panel id, pv: previewed hidden panel id}
//          (a and pv are not saved: every group opens on its first tab, previews close on reload)
//   state: {v: VERSION, root: split | group, h: [hidden panel ids]}
(function () {
    "use strict";

    const VERSION = 1;
    const MAX_AGE = 400 * 24 * 60 * 60; // browsers cap cookie lifetimes at 400 days; rewritten on every visit
    const MIME = "application/x-dash-panels";
    const EDGE = 0.3; // outer share of a group's body that splits instead of adding a tab
    const MIN_W = 260;
    const MIN_H = 140;
    const SASH = 10; // px, matches the old gap between dashboard cards
    // kept scrolled where they were when the layout is rebuilt (moving a node resets its scrolling); the timelines'
    // dates (.tlc-head-scroll) scroll sideways
    const SCROLLERS = ".dash-panel, .dash-panel-scroll, .banner-container, .workflow-tiles, .tlc-scroll, .tlc-head-scroll";
    const LEGACY_COOKIES = ["dashboardTab-0", "dashboardTab-1"];

    let grid, store, cookieName, defaultLayout;
    let panels = {}; // id -> <section class="dash-panel">
    let tabs = {}; // id -> tab button, reused across renders so the oob-swapped count badge stays inside
    let state = null;
    let dragging = null; // {ids, from: group}
    const mobile = window.matchMedia("(max-width: 768px)");

    // ── cookie ──────────────────────────────────────────────────────────────────────────────────────

    function readCookie(name) {
        const prefix = name + "=";
        for (const part of document.cookie.split(";")) {
            const c = part.trim();
            if (c.startsWith(prefix)) return c.substring(prefix.length);
        }
        return null;
    }

    function writeCookie(name, value, maxAge) {
        document.cookie = `${name}=${value}; max-age=${maxAge}; path=/; SameSite=Lax`;
    }

    function save() {
        const json = JSON.stringify({ v: VERSION, root: state.root, h: state.h },
            (k, v) => (k === "a" || k === "pv" ? undefined : typeof v === "number" && k !== "v" ? Math.round(v * 1e4) / 1e4 : v));
        writeCookie(cookieName, encodeURIComponent(json), MAX_AGE);
    }

    function load() {
        const raw = readCookie(cookieName);
        if (!raw) return null;
        try {
            return sanitize(JSON.parse(decodeURIComponent(raw)));
        } catch (e) {
            console.warn("Dashboard layout cookie unreadable, using the default layout", e);
            return null;
        }
    }

    // ── model ───────────────────────────────────────────────────────────────────────────────────────

    const isGroup = (n) => Array.isArray(n.t);
    const clone = (o) => JSON.parse(JSON.stringify(o));

    // Drops empty groups, collapses single-child splits, flattens same-direction nesting, rescales sizes.
    function normalize(node) {
        if (!node) return null;
        if (isGroup(node)) {
            if (node.t.length === 0) return null;
            if (node.pv && !state.h.includes(node.pv)) node.pv = null;
            if (!node.t.includes(node.a) && node.a !== node.pv) node.a = node.t[0];
            return node;
        }
        const children = [];
        const sizes = [];
        node.c.forEach((child, i) => {
            const n = normalize(child);
            if (!n) return;
            const z = node.z[i] > 0 ? node.z[i] : 1 / node.c.length;
            if (!isGroup(n) && n.s === node.s) {
                n.c.forEach((cc, j) => { children.push(cc); sizes.push(z * n.z[j]); });
            } else {
                children.push(n);
                sizes.push(z);
            }
        });
        if (children.length === 0) return null;
        if (children.length === 1) return children[0];
        const total = sizes.reduce((a, b) => a + b, 0);
        node.c = children;
        node.z = sizes.map((s) => s / total);
        return node;
    }

    // Validates a parsed layout against the panels on the page. Unknown or duplicate ids are dropped;
    // panels the layout doesn't know (e.g. added in a later release) go into the first group, but those
    // marked data-default-hidden (opt-in panels: the timelines) start hidden, to be added from the ⋯ menu.
    function sanitize(raw) {
        if (!raw || typeof raw !== "object" || raw.v !== VERSION) return null;
        const ids = Object.keys(panels);
        const seen = new Set();
        const take = (id) => {
            if (typeof id !== "string" || !ids.includes(id) || seen.has(id)) return false;
            seen.add(id);
            return true;
        };
        function walk(n, depth) {
            if (!n || typeof n !== "object" || depth > 16) return null;
            if (Array.isArray(n.t)) {
                const t = n.t.filter(take);
                return { t, a: t[0] };
            }
            if ((n.s === "row" || n.s === "col") && Array.isArray(n.c)) {
                const c = n.c.map((x) => walk(x, depth + 1));
                const z = c.map((_, i) => {
                    const v = Number(Array.isArray(n.z) ? n.z[i] : NaN);
                    return Number.isFinite(v) && v > 0 ? v : 1;
                });
                return { s: n.s, z, c };
            }
            return null;
        }
        const root = normalize(walk(raw.root, 0));
        if (!root) return null;
        const h = Array.isArray(raw.h) ? raw.h.filter(take) : [];
        const missing = ids.filter((id) => !seen.has(id));
        const optIn = (id) => panels[id].hasAttribute("data-default-hidden");
        h.push(...missing.filter(optIn));
        if (missing.some((id) => !optIn(id))) firstGroup(root).t.push(...missing.filter((id) => !optIn(id)));
        return { root, h };
    }

    function firstGroup(n) {
        return isGroup(n) ? n : firstGroup(n.c[0]);
    }

    function findParent(node, target) {
        if (isGroup(node)) return null;
        for (let i = 0; i < node.c.length; i++) {
            if (node.c[i] === target) return { parent: node, index: i };
            const found = findParent(node.c[i], target);
            if (found) return found;
        }
        return null;
    }

    function forEachGroup(node, fn) {
        if (isGroup(node)) fn(node);
        else node.c.forEach((c) => forEachGroup(c, fn));
    }

    function removePanels(ids) {
        forEachGroup(state.root, (g) => {
            g.t = g.t.filter((id) => !ids.includes(id));
            if (ids.includes(g.pv)) g.pv = null;
        });
        state.h = state.h.filter((id) => !ids.includes(id));
    }

    function insertTabs(g, index, ids) {
        const before = g.t.slice(0, index).filter((id) => ids.includes(id)).length;
        removePanels(ids);
        g.t.splice(index - before, 0, ...ids);
        g.a = ids[0];
    }

    function splitGroup(g, side, ids) {
        removePanels(ids);
        const dir = side === "left" || side === "right" ? "row" : "col";
        const after = side === "right" || side === "bottom";
        const fresh = { t: ids.slice(), a: ids[0] };
        const loc = findParent(state.root, g);
        if (loc && loc.parent.s === dir) {
            const p = loc.parent;
            const half = p.z[loc.index] / 2;
            const at = loc.index + (after ? 1 : 0);
            p.z[loc.index] = half;
            p.c.splice(at, 0, fresh);
            p.z.splice(at, 0, half);
        } else {
            const split = { s: dir, z: [0.5, 0.5], c: after ? [g, fresh] : [fresh, g] };
            if (loc) loc.parent.c[loc.index] = split;
            else state.root = split;
        }
    }

    // the tabs a group shows: its own, then the preview of a hidden panel
    function tabsOf(g) {
        return g.pv ? [...g.t, g.pv] : g.t;
    }

    function previewed() {
        const ids = new Set();
        forEachGroup(state.root, (g) => { if (g.pv) ids.add(g.pv); });
        return ids;
    }

    function visibleCount() {
        return Object.keys(panels).length - state.h.length;
    }

    function commit() {
        state.root = normalize(state.root);
        render();
        save();
    }

    // Panels hidden at page load don't fetch their feed until shown: their "load once" trigger is swapped
    // for a custom event before htmx processes the page (this script runs before DOMContentLoaded).
    function deferLoad(id) {
        panels[id].querySelectorAll('[hx-trigger="load once"]').forEach((el) => {
            el.setAttribute("hx-trigger", "dash-show once");
            el.setAttribute("data-dash-deferred", "");
        });
    }

    function ensureLoaded(id) {
        panels[id].querySelectorAll("[data-dash-deferred]").forEach((el) => {
            el.removeAttribute("data-dash-deferred");
            if (window.htmx) htmx.trigger(el, "dash-show");
        });
    }

    // ── actions ─────────────────────────────────────────────────────────────────────────────────────

    function hidePanel(id) {
        if (state.h.includes(id)) {
            // a preview: close it, the panel was never part of the layout
            forEachGroup(state.root, (g) => { if (g.pv === id) g.pv = null; });
        } else {
            if (visibleCount() <= 1) return;
            removePanels([id]);
            state.h.push(id);
        }
        commit();
    }

    // Shows a hidden panel as a temporary tab of g; it stays hidden in the saved layout.
    function previewPanel(g, id) {
        forEachGroup(state.root, (other) => { if (other.pv === id) other.pv = null; });
        g.pv = id;
        g.a = id;
        ensureLoaded(id);
        commit();
    }

    function confirmResetLayout() {
        TabMenu.confirmReset("Reset dashboard layout?",
            "All panels go back to their default places and sizes, and hidden panels are shown again (the optional ones, such as the timelines, go back to the ⋯ menu).", resetLayout);
    }

    function resetLayout() {
        state = sanitize({ v: VERSION, root: clone(defaultLayout), h: [] }) || state;
        Object.keys(panels).forEach(ensureLoaded);
        commit();
    }

    function activate(groupEl, id) {
        const g = groupEl._dash;
        g.a = id;
        groupEl.querySelectorAll(".dash-tab").forEach((tab) => {
            const on = tab.dataset.panel === id;
            tab.classList.toggle("active", on);
            tab.setAttribute("aria-selected", on ? "true" : "false");
            tab.tabIndex = on ? 0 : -1;
        });
        tabsOf(g).forEach((pid) => { panels[pid].hidden = pid !== id; });
        updateGroupLink(groupEl);
    }

    // ── render ──────────────────────────────────────────────────────────────────────────────────────

    function el(tag, className, attrs) {
        const node = document.createElement(tag);
        if (className) node.className = className;
        if (attrs) Object.entries(attrs).forEach(([k, v]) => node.setAttribute(k, v));
        return node;
    }

    function render() {
        const scroll = [];
        grid.querySelectorAll(SCROLLERS).forEach((s) => { if (s.scrollTop || s.scrollLeft) scroll.push([s, s.scrollTop, s.scrollLeft]); });

        const tree = buildNode(state.root);
        tree.style.flex = "1 1 0px";
        grid.replaceChildren(tree);
        const shown = previewed();
        state.h.filter((id) => !shown.has(id)).forEach((id) => {
            panels[id].hidden = true;
            store.appendChild(panels[id]);
        });

        scroll.forEach(([s, top, left]) => { s.scrollTop = top; s.scrollLeft = left; });
    }

    function buildNode(n) {
        if (isGroup(n)) return buildGroup(n);
        const split = el("div", `dash-split dash-split-${n.s}`);
        split._dash = n;
        n.c.forEach((child, i) => {
            if (i > 0) {
                const sash = el("div", `dash-sash dash-sash-${n.s}`, { role: "separator", "aria-orientation": n.s === "row" ? "vertical" : "horizontal" });
                sash._dash = { split: n, index: i - 1 };
                split.appendChild(sash);
            }
            const childEl = buildNode(child);
            childEl.style.flex = `${n.z[i]} 1 0px`;
            split.appendChild(childEl);
        });
        return split;
    }

    function buildGroup(g) {
        const groupEl = el("div", "dash-group dash-component-container");
        groupEl._dash = g;

        const header = el("div", "dash-component-header dash-group-header");
        // data-overflow-init: the strip scrolls by itself, nav.js must not wrap it in its scroll arrows
        const strip = el("div", "nav nav-tabs dash-tabs", { role: "tablist", "data-overflow-init": "true" });
        strip.draggable = !mobile.matches;
        tabsOf(g).forEach((id) => strip.appendChild(buildTab(id, id === g.a, id === g.pv)));
        header.appendChild(strip);
        header.appendChild(el("div", "dash-insert-marker"));
        header.appendChild(buildActions(groupEl));
        groupEl.appendChild(header);

        const body = el("div", "dash-component-content dash-group-body");
        tabsOf(g).forEach((id) => {
            panels[id].hidden = id !== g.a;
            body.appendChild(panels[id]);
        });
        body.appendChild(el("div", "dash-drop-overlay"));
        groupEl.appendChild(body);

        updateGroupLink(groupEl);
        return groupEl;
    }

    function buildTab(id, active, preview) {
        let tab = tabs[id];
        if (!tab) {
            const panel = panels[id];
            tab = el("button", "nav-link dash-tab", { type: "button", role: "tab", "data-panel": id });
            if (panel.dataset.icon) tab.appendChild(el("i", `bi ${panel.dataset.icon}`, { "aria-hidden": "true" }));
            const title = el("span", "dash-tab-title");
            title.textContent = panel.dataset.title || id;
            tab.appendChild(title);
            if (panel.dataset.countId) tab.appendChild(el("span", "", { id: panel.dataset.countId }));
            tabs[id] = tab;
        }
        tab.classList.remove("is-dragging");
        tab.classList.toggle("active", active);
        tab.classList.toggle("is-preview", !!preview);
        if (preview) tab.title = "Preview: drag onto a tab bar to keep it";
        else tab.removeAttribute("title");
        tab.setAttribute("aria-selected", active ? "true" : "false");
        tab.tabIndex = active ? 0 : -1;
        tab.draggable = !mobile.matches;
        return tab;
    }

    function buildActions(groupEl) {
        const actions = el("div", "dash-group-actions");
        const link = el("a", "dash-group-btn dash-group-link", { title: "Open full list", "aria-label": "Open full list" });
        link.appendChild(el("i", "bi bi-box-arrow-up-right", { "aria-hidden": "true" }));
        actions.appendChild(link);

        const dropdown = el("div", "dropdown");
        const toggle = el("button", "dash-group-btn", {
            type: "button", title: "Panels", "aria-label": "Panels", "aria-expanded": "false",
            "data-bs-toggle": "dropdown", "data-bs-popper-config": '{"strategy":"fixed"}',
        });
        toggle.appendChild(el("i", "bi bi-three-dots", { "aria-hidden": "true" }));
        const menu = el("ul", "dropdown-menu dropdown-menu-end dash-group-menu");
        dropdown.append(toggle, menu);
        dropdown.addEventListener("show.bs.dropdown", () => fillMenu(menu, groupEl));
        actions.appendChild(dropdown);
        return actions;
    }

    function fillMenu(menu, groupEl) {
        menu.replaceChildren();
        const header = el("li");
        header.appendChild(el("h6", "dropdown-header")).textContent = "Hidden panels";
        menu.appendChild(header);
        const hint = el("li");
        hint.appendChild(el("span", "dropdown-item-text dash-menu-hint")).textContent =
            state.h.length ? "Click to preview, drag onto a tab bar to keep" : "All panels are shown";
        menu.appendChild(hint);
        state.h.forEach((id) => {
            const li = el("li");
            const item = el("button", "dropdown-item dash-menu-panel", { type: "button", "data-menu-panel": id });
            item.draggable = !mobile.matches;
            if (panels[id].dataset.icon) item.appendChild(el("i", `bi ${panels[id].dataset.icon} me-2`, { "aria-hidden": "true" }));
            item.appendChild(document.createTextNode(panels[id].dataset.title || id));
            item.addEventListener("click", () => previewPanel(groupEl._dash, id));
            li.appendChild(item);
            menu.appendChild(li);
        });
        menu.appendChild(el("li")).appendChild(el("hr", "dropdown-divider"));
        const reset = el("button", "dropdown-item", { type: "button" });
        reset.appendChild(el("i", "bi bi-arrow-counterclockwise me-2", { "aria-hidden": "true" }));
        reset.appendChild(document.createTextNode("Reset layout"));
        reset.addEventListener("click", confirmResetLayout);
        menu.appendChild(el("li")).appendChild(reset);
    }

    function updateGroupLink(groupEl) {
        const link = groupEl.querySelector(".dash-group-link");
        const href = panels[groupEl._dash.a] && panels[groupEl._dash.a].dataset.href;
        link.hidden = !href;
        if (href) link.href = href;
        else link.removeAttribute("href");
    }

    // ── tabs: click, keyboard ───────────────────────────────────────────────────────────────────────

    function onClick(e) {
        const tab = e.target.closest(".dash-tab");
        if (!tab) return;
        activate(tab.closest(".dash-group"), tab.dataset.panel);
    }

    // ── tab context menu (right-click, js/tab-menu.js): hide the tab, reset the layout ─────────────────

    function onContextMenu(e) {
        const tab = e.target.closest(".dash-tab");
        if (!tab) return;
        const id = tab.dataset.panel;
        const isPreview = state.h.includes(id);
        TabMenu.open(e, [
            { icon: "bi-eye-slash", label: isPreview ? "Close preview" : "Hide tab", onSelect: () => hidePanel(id), disabled: !isPreview && visibleCount() <= 1 },
            "divider",
            { icon: "bi-arrow-counterclockwise", label: "Reset layout", onSelect: confirmResetLayout },
        ]);
    }

    function onKeyDown(e) {
        const tab = e.target.closest(".dash-tab");
        if (!tab || (e.key !== "ArrowLeft" && e.key !== "ArrowRight")) return;
        const all = Array.from(tab.parentElement.querySelectorAll(".dash-tab"));
        const next = all[(all.indexOf(tab) + (e.key === "ArrowRight" ? 1 : all.length - 1)) % all.length];
        e.preventDefault();
        next.focus();
        activate(next.closest(".dash-group"), next.dataset.panel);
    }

    // ── drag and drop ───────────────────────────────────────────────────────────────────────────────

    function onDragStart(e) {
        if (!e.target.closest || mobile.matches) return;
        const menuItem = e.target.closest(".dash-menu-panel");
        const strip = e.target.closest(".dash-tabs");
        let ids;
        if (menuItem) {
            // a hidden panel dragged out of the ⋯ menu; the open menu fades out so it doesn't cover drop targets
            ids = [menuItem.dataset.menuPanel];
            document.body.classList.add("dash-dragging-menu");
        } else if (strip) {
            const tab = e.target.closest(".dash-tab");
            ids = tab ? [tab.dataset.panel] : strip.closest(".dash-group")._dash.t.slice();
        } else {
            return;
        }
        dragging = { ids };
        e.dataTransfer.effectAllowed = "move";
        e.dataTransfer.setData(MIME, JSON.stringify(ids));
        e.dataTransfer.setData("text/plain", ids.map((id) => panels[id].dataset.title || id).join(", "));
        requestAnimationFrame(() => ids.forEach((id) => tabs[id] && tabs[id].classList.add("is-dragging")));
    }

    function onDragEnd() {
        dragging = null;
        hideIndicators();
        if (document.body.classList.contains("dash-dragging-menu")) {
            document.body.classList.remove("dash-dragging-menu");
            grid.querySelectorAll('[data-bs-toggle="dropdown"][aria-expanded="true"]')
                .forEach((t) => bootstrap.Dropdown.getOrCreateInstance(t).hide());
        }
        Object.values(tabs).forEach((t) => t.classList.remove("is-dragging"));
    }

    // Where a drop at the pointer would go: {kind: "tab", index} on the tab strip, {kind: "split", side}
    // near a body edge, {kind: "center"} in the middle of the body. null for drops that change nothing.
    function dropZone(e, groupEl) {
        const g = groupEl._dash;
        const ids = dragging.ids;
        const wholeGroup = g.t.every((id) => ids.includes(id));
        const header = e.target.closest(".dash-group-header");
        if (header) {
            const tabEls = Array.from(header.querySelectorAll(".dash-tab"));
            let index = tabEls.findIndex((t) => {
                const r = t.getBoundingClientRect();
                return e.clientX < r.left + r.width / 2;
            });
            if (index < 0) index = tabEls.length;
            if (wholeGroup) return null;
            if (ids.length === 1) {
                const cur = g.t.indexOf(ids[0]);
                if (cur >= 0 && (index === cur || index === cur + 1)) return null;
            }
            return { kind: "tab", index, tabEls };
        }
        const body = groupEl.querySelector(".dash-group-body");
        const r = body.getBoundingClientRect();
        const dist = {
            left: (e.clientX - r.left) / r.width,
            right: (r.right - e.clientX) / r.width,
            top: (e.clientY - r.top) / r.height,
            bottom: (r.bottom - e.clientY) / r.height,
        };
        const side = Object.keys(dist).reduce((a, b) => (dist[a] <= dist[b] ? a : b));
        if (dist[side] < EDGE) return wholeGroup ? null : { kind: "split", side };
        return ids.every((id) => g.t.includes(id)) ? null : { kind: "center" };
    }

    let indicated = null;

    function hideIndicators() {
        if (!indicated) return;
        indicated.querySelector(".dash-drop-overlay").removeAttribute("data-zone");
        indicated.querySelector(".dash-insert-marker").style.display = "";
        indicated = null;
    }

    function showIndicator(groupEl, zone) {
        if (indicated !== groupEl) hideIndicators();
        indicated = groupEl;
        const overlay = groupEl.querySelector(".dash-drop-overlay");
        const marker = groupEl.querySelector(".dash-insert-marker");
        if (zone.kind === "tab") {
            overlay.removeAttribute("data-zone");
            const header = groupEl.querySelector(".dash-group-header").getBoundingClientRect();
            const tabEls = zone.tabEls;
            let x;
            if (tabEls.length === 0) x = header.left + 10;
            else if (zone.index < tabEls.length) x = tabEls[zone.index].getBoundingClientRect().left;
            else x = tabEls[tabEls.length - 1].getBoundingClientRect().right;
            marker.style.left = `${Math.max(0, x - header.left - 1)}px`;
            marker.style.display = "block";
        } else {
            marker.style.display = "";
            overlay.setAttribute("data-zone", zone.kind === "split" ? zone.side : "center");
        }
    }

    function onDragOver(e) {
        if (!dragging) return;
        const groupEl = e.target.closest(".dash-group");
        const zone = groupEl && dropZone(e, groupEl);
        if (!zone) {
            hideIndicators();
            return;
        }
        e.preventDefault();
        e.dataTransfer.dropEffect = "move";
        showIndicator(groupEl, zone);
    }

    function onDrop(e) {
        if (!dragging) return;
        const groupEl = e.target.closest(".dash-group");
        const zone = groupEl && dropZone(e, groupEl);
        if (!zone) return;
        e.preventDefault();
        const g = groupEl._dash;
        const ids = dragging.ids;
        if (zone.kind === "tab") insertTabs(g, zone.index, ids);
        else if (zone.kind === "center") insertTabs(g, g.t.length, ids);
        else splitGroup(g, zone.side, ids);
        onDragEnd();
        commit();
    }

    // ── resizing ────────────────────────────────────────────────────────────────────────────────────

    function minSize(n, horizontal) {
        if (isGroup(n)) return horizontal ? MIN_W : MIN_H;
        const mins = n.c.map((c) => minSize(c, horizontal));
        if ((n.s === "row") === horizontal) return mins.reduce((a, b) => a + b, 0) + SASH * (n.c.length - 1);
        return Math.max(...mins);
    }

    function onPointerDown(e) {
        const sash = e.target.closest(".dash-sash");
        if (!sash || e.button !== 0 || mobile.matches) return;
        e.preventDefault();
        const { split, index } = sash._dash;
        const horizontal = split.s === "row";
        const a = sash.previousElementSibling;
        const b = sash.nextElementSibling;
        const size = (node) => (horizontal ? node.getBoundingClientRect().width : node.getBoundingClientRect().height);
        const sizeA = size(a);
        const pxTotal = sizeA + size(b);
        const minA = minSize(split.c[index], horizontal);
        const minB = minSize(split.c[index + 1], horizontal);
        const zTotal = split.z[index] + split.z[index + 1];
        const start = horizontal ? e.clientX : e.clientY;
        if (pxTotal < minA + minB) return;

        sash.setPointerCapture(e.pointerId);
        sash.classList.add("is-active");
        document.body.classList.add(horizontal ? "dash-resizing-row" : "dash-resizing-col");

        const move = (ev) => {
            const delta = (horizontal ? ev.clientX : ev.clientY) - start;
            const na = Math.max(minA, Math.min(pxTotal - minB, sizeA + delta));
            split.z[index] = (zTotal * na) / pxTotal;
            split.z[index + 1] = zTotal - split.z[index];
            a.style.flex = `${split.z[index]} 1 0px`;
            b.style.flex = `${split.z[index + 1]} 1 0px`;
        };
        const up = () => {
            sash.removeEventListener("pointermove", move);
            sash.removeEventListener("pointerup", up);
            sash.removeEventListener("pointercancel", up);
            sash.classList.remove("is-active");
            document.body.classList.remove("dash-resizing-row", "dash-resizing-col");
            save();
        };
        sash.addEventListener("pointermove", move);
        sash.addEventListener("pointerup", up);
        sash.addEventListener("pointercancel", up);
    }

    function onDoubleClick(e) {
        const sash = e.target.closest(".dash-sash");
        if (!sash) return;
        const { split } = sash._dash;
        split.z = split.c.map(() => 1 / split.c.length);
        Array.from(sash.parentElement.children)
            .filter((c) => !c.classList.contains("dash-sash"))
            .forEach((c, i) => { c.style.flex = `${split.z[i]} 1 0px`; });
        save();
    }

    // ── init ────────────────────────────────────────────────────────────────────────────────────────

    function init(gridEl, storeEl, opts) {
        grid = gridEl;
        store = storeEl;
        cookieName = opts.cookieName || "dash_layout";
        defaultLayout = opts.defaultLayout;
        store.querySelectorAll(".dash-panel").forEach((p) => { panels[p.dataset.panel] = p; });

        state = load() || sanitize({ v: VERSION, root: clone(defaultLayout), h: [] });
        if (!state) {
            // a default that doesn't match the panels: show everything in one group rather than nothing
            const ids = Object.keys(panels);
            state = { root: { t: ids, a: ids[0] }, h: [] };
        }
        state.h.forEach(deferLoad);
        commit(); // also rewrites the cookie, which renews its lifetime
        LEGACY_COOKIES.forEach((name) => writeCookie(name, "", 0));

        grid.addEventListener("click", onClick);
        grid.addEventListener("contextmenu", onContextMenu);
        grid.addEventListener("keydown", onKeyDown);
        grid.addEventListener("dragstart", onDragStart);
        grid.addEventListener("dragend", onDragEnd);
        grid.addEventListener("dragover", onDragOver);
        grid.addEventListener("drop", onDrop);
        grid.addEventListener("pointerdown", onPointerDown);
        grid.addEventListener("dblclick", onDoubleClick);
        document.addEventListener("dragover", (e) => { if (dragging && !grid.contains(e.target)) hideIndicators(); });
        mobile.addEventListener("change", render);
    }

    window.DashLayout = { init };
})();
