// Customizable tab bars on the main pages, for insiders (base.html loads this only for them). A bar opts in
// with data-tabs-key="<page type>". Tabs can be dragged into another order and hidden from the right-click
// menu (js/tab-menu.js); hidden tabs are listed under the ⋯ button after the bar, where a click opens one as
// a temporary (italic) preview and dragging that preview tab keeps it. Order and hidden tabs are kept per
// page type in a long-lived cookie (tabs_<key>), written only once the bar differs from the default.
//
// Which tab opens: a #hash / ?tab= link (nav.js), else a tab the server marks with data-tab-open (e.g. the
// Review tab of a submitted request), else the first visible tab. The open tab itself is never saved.
//
// Runs at the end of <body>, before DOMContentLoaded: the bar is in its final order before htmx loads the
// visible tab's content and before nav.js adds the scroll arrows.
(function () {
    "use strict";

    const MAX_AGE = 400 * 24 * 60 * 60; // browsers cap cookie lifetimes at 400 days; renewed on every visit
    const PREFIX = "tabs_";
    const touch = window.matchMedia("(pointer: coarse)");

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

    // tab ids are the panes' ids; the common "-tab" suffix is left out of the cookie
    const targetOf = (li) => li.querySelector(":scope > [data-bs-target]");
    const idOf = (li) => targetOf(li).getAttribute("data-bs-target").replace(/^#/, "");
    const keyOf = (li) => idOf(li).replace(/-tab$/, "");
    const isTab = (li) => targetOf(li).getAttribute("data-bs-toggle") === "tab";
    const isDisabled = (li) => targetOf(li).classList.contains("disabled");

    function requestedTab() {
        const hash = window.location.hash.slice(1);
        return hash || new URLSearchParams(window.location.search).get("tab");
    }

    function init(ul) {
        const cookieName = PREFIX + ul.dataset.tabsKey;
        const items = () => Array.from(ul.querySelectorAll(":scope > li.nav-item")).filter(targetOf);
        const byKey = new Map(items().map((li) => [keyOf(li), li]));
        const defaultOrder = items().map(keyOf);
        if (defaultOrder.length < 2) return;
        const hidden = new Set();

        // ── saved order and hidden tabs ──
        let saved = null;
        try {
            const raw = readCookie(cookieName);
            if (raw) saved = JSON.parse(decodeURIComponent(raw));
        } catch (e) {
            console.warn(`Tab layout cookie ${cookieName} unreadable, using the default order`, e);
        }
        if (saved && Array.isArray(saved.o)) {
            const order = saved.o.filter((k, i) => byKey.has(k) && saved.o.indexOf(k) === i);
            // tabs the cookie doesn't know (new, or shown only in some states) go after their default predecessor
            defaultOrder.forEach((k, i) => {
                if (order.includes(k)) return;
                let at = 0;
                for (let j = i - 1; j >= 0; j--) {
                    const pos = order.indexOf(defaultOrder[j]);
                    if (pos >= 0) { at = pos + 1; break; }
                }
                order.splice(at, 0, k);
            });
            order.forEach((k) => ul.appendChild(byKey.get(k)));
        }
        if (saved && Array.isArray(saved.h)) saved.h.forEach((k) => { if (byKey.has(k)) hidden.add(k); });
        if (hidden.size >= byKey.size) hidden.clear();
        items().forEach((li) => { li.hidden = hidden.has(keyOf(li)); });
        if (saved) save(); // renews the cookie's lifetime

        function save() {
            const order = items().map(keyOf);
            if (hidden.size === 0 && order.join() === defaultOrder.join()) {
                writeCookie(cookieName, "", 0);
                return;
            }
            writeCookie(cookieName, encodeURIComponent(JSON.stringify({ o: order, h: Array.from(hidden) })), MAX_AGE);
        }

        const visible = () => items().filter((li) => !li.hidden && !li.classList.contains("is-preview"));

        // ── open tab ──
        function preview(li) {
            li.hidden = false;
            li.classList.add("is-preview");
            li.title = "Preview: drag the tab to keep it";
        }

        // marks a tab active without Bootstrap's events, so the default tab doesn't write a #hash into the URL
        function markActive(li) {
            items().filter(isTab).forEach((other) => {
                const on = other === li;
                const button = targetOf(other);
                button.classList.toggle("active", on);
                button.setAttribute("aria-selected", on ? "true" : "false");
                const pane = document.getElementById(idOf(other));
                if (pane) {
                    pane.classList.toggle("active", on);
                    pane.classList.toggle("show", on);
                }
            });
        }

        const requested = requestedTab();
        let open = requested && items().find((li) => idOf(li) === requested);
        if (open && !isTab(open)) open = null; // e.g. a popup trigger: nav.js opens it, the default tab stays
        if (!open) open = items().find((li) => li.querySelector(":scope > [data-tab-open]"));
        if (!open) open = items().find((li) => !li.hidden && isTab(li) && !isDisabled(li));
        if (open) {
            if (open.hidden) preview(open);
            markActive(open);
        }

        function show(li) {
            if (isTab(li)) bootstrap.Tab.getOrCreateInstance(targetOf(li)).show();
            else open_tab(idOf(li));
        }

        // nav.js opens tabs from links/buttons on the page; a hidden one is shown as a preview first
        const openTab = window.open_tab;
        window.open_tab = function (id) {
            const li = items().find((x) => idOf(x) === id);
            if (li && li.hidden) preview(li);
            return openTab(id);
        };

        // ── hide, reset ──
        function hide(li) {
            if (li.classList.contains("is-preview")) {
                li.classList.remove("is-preview");
                li.removeAttribute("title");
            } else {
                if (visible().length <= 1) return;
                hidden.add(keyOf(li));
                save();
            }
            const wasActive = targetOf(li).classList.contains("active");
            li.hidden = true;
            if (wasActive) {
                const next = visible().find((x) => isTab(x) && !isDisabled(x));
                if (next) show(next);
            }
        }

        function reset() {
            hidden.clear();
            defaultOrder.forEach((k) => {
                const li = byKey.get(k);
                li.hidden = false;
                li.classList.remove("is-preview");
                li.removeAttribute("title");
                ul.appendChild(li);
            });
            save();
        }

        function confirmReset() {
            TabMenu.confirmReset("Reset tabs?", "The tabs of this page go back to their default order, and hidden tabs are shown again.", reset);
        }

        ul.addEventListener("contextmenu", (e) => {
            const li = e.target.closest("li.nav-item");
            if (!li || !ul.contains(li) || !targetOf(li)) return;
            const isPreview = li.classList.contains("is-preview");
            TabMenu.open(e, [
                { icon: "bi-eye-slash", label: isPreview ? "Close preview" : "Hide tab", onSelect: () => hide(li), disabled: !isPreview && visible().length <= 1 },
                "divider",
                { icon: "bi-arrow-counterclockwise", label: "Reset tabs", onSelect: confirmReset },
            ]);
        });

        // ── ⋯ menu with the hidden tabs; nav.js moves it into the scroll wrapper next to the bar ──
        const more = document.createElement("div");
        more.className = "page-tabs-more dropdown";
        more.innerHTML = '<button type="button" title="Hidden tabs" aria-label="Hidden tabs" aria-expanded="false" '
            + 'data-bs-toggle="dropdown" data-bs-popper-config=\'{"strategy":"fixed"}\'><i class="bi bi-three-dots" aria-hidden="true"></i></button>'
            + '<ul class="dropdown-menu dropdown-menu-end"></ul>';
        ul.after(more);
        const menu = more.querySelector(".dropdown-menu");
        more.addEventListener("show.bs.dropdown", () => {
            menu.replaceChildren();
            const add = (html) => { const li = document.createElement("li"); li.innerHTML = html; menu.appendChild(li); return li; };
            add('<h6 class="dropdown-header">Hidden tabs</h6>');
            const closed = items().filter((li) => li.hidden);
            add('<span class="dropdown-item-text page-tabs-hint"></span>').firstChild.textContent =
                closed.length ? "Click to preview, then drag the tab to keep it" : "All tabs are shown";
            closed.forEach((li) => {
                const button = document.createElement("button");
                button.type = "button";
                button.className = "dropdown-item";
                button.innerHTML = targetOf(li).innerHTML; // label with its count badge
                button.addEventListener("click", () => { preview(li); show(li); });
                add("").appendChild(button);
            });
            add('<hr class="dropdown-divider">');
            const resetButton = document.createElement("button");
            resetButton.type = "button";
            resetButton.className = "dropdown-item";
            resetButton.innerHTML = '<i class="bi bi-arrow-counterclockwise me-2" aria-hidden="true"></i>Reset tabs';
            resetButton.addEventListener("click", confirmReset);
            add("").appendChild(resetButton);
        });

        // ── drag to reorder (SortableJS, js/libs.js); a dragged preview is kept ──
        load_sortablejs().then((Sortable) => {
            Sortable.create(ul, {
                animation: 150,
                draggable: "li.nav-item",
                delay: 200,
                delayOnTouchOnly: true,
                disabled: touch.matches,
                onEnd: (evt) => {
                    const li = evt.item;
                    if (li.classList.contains("is-preview")) {
                        li.classList.remove("is-preview");
                        li.removeAttribute("title");
                        hidden.delete(keyOf(li));
                    } else if (evt.oldIndex === evt.newIndex) {
                        return;
                    }
                    save();
                },
            });
        }).catch((e) => console.warn("Tab reordering unavailable", e));
    }

    document.querySelectorAll("ul.page-tabs[data-tabs-key]").forEach(init);
})();
