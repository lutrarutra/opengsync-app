// Lab > Timeline search (templates/timeline_page.html #tl-search, server/routes/pages/timeline.py timeline_search):
// opened by the search button among the calendar's tools. Finds projects, requests, experiments, preps and pools
// like the navbar search (static/js/global-search.js), but a click picks a match instead of following it. Picks of
// any kinds add up across searches and show on the timeline together (?show=project:12,pool:3). While records are
// shown, they start out picked, so a search adds to them.
(function () {
    const panel = document.getElementById("tl-search");
    const calendar = document.getElementById("tl-calendar");
    if (!panel || !calendar) return;

    const form = panel.querySelector(".tls-form");
    const input = panel.querySelector(".tls-input");
    const select = panel.querySelector(".tls-kind");
    const results = panel.querySelector(".tls-results");
    const pickedBox = panel.querySelector(".tls-picked");
    const showButton = panel.querySelector("[data-tls='show']");
    const clearButton = panel.querySelector("[data-tls='clear']");
    const KINDS = JSON.parse(panel.dataset.kinds);      // a ref's kind ("pool") -> {key: search kind, label}
    const MAX = Number(panel.dataset.max) || 200;
    const HINT = `<div class="gs-empty">Type at least 2 characters. Pick one or more, of any kinds, then show them together.</div>`;
    const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

    // ref ("pool:3") -> {key (search kind, for its colour), label ("Pool"), title}, in the order picked
    const picked = new Map();
    let active = -1;

    const items = () => Array.from(results.querySelectorAll(".tls-result"));

    function setActive(index) {
        const list = items();
        list.forEach((el, i) => el.classList.toggle("active", i === index));
        active = index;
        if (index >= 0 && list[index]) list[index].scrollIntoView({ block: "nearest" });
    }

    // the matches' checkboxes, the picked list and the Show button, after any change
    function sync() {
        for (const item of items()) {
            const on = picked.has(item.dataset.ref);
            item.querySelector(".tls-check").checked = on;
            item.setAttribute("aria-selected", String(on));
        }
        pickedBox.innerHTML = picked.size
            ? [...picked].map(([ref, p]) => `<span class="tls-chip gs-kind-${esc(p.key)}" title="${esc(p.label)} ${esc(p.title)}"><span class="gs-badge">${esc(p.label)}</span><span class="tls-chip-title">${esc(p.title)}</span><button type="button" data-tls="unpick" data-ref="${esc(ref)}" title="Unpick" aria-label="Unpick ${esc(p.title)}"><i class="bi bi-x"></i></button></span>`).join("")
            : `<span class="tls-none">Nothing picked yet</span>`;
        showButton.disabled = !picked.size;
        showButton.textContent = picked.size > 1 ? `Show ${picked.size}` : "Show";
        clearButton.disabled = !picked.size;
    }

    function toggle(item) {
        const ref = item.dataset.ref;
        if (picked.has(ref)) picked.delete(ref);
        else if (picked.size < MAX) picked.set(ref, { key: item.dataset.key, label: item.dataset.label, title: item.dataset.title });
        sync();
    }

    function show() {
        if (!picked.size) return;
        window.location.href = `${panel.dataset.pageUrl}?show=${[...picked.keys()].join(",")}`;
    }

    // the latest search wins: an older answer arriving late is dropped
    let controller = null;
    let timer = null;
    async function search() {
        clearTimeout(timer);
        controller?.abort();
        if (input.value.trim().length < 2) {
            form.classList.remove("loading");
            results.innerHTML = HINT;
            active = -1;
            return;
        }
        controller = new AbortController();
        form.classList.add("loading");
        try {
            const params = new URLSearchParams({ q: input.value, kind: select.value });
            const response = await fetch(`${panel.dataset.url}?${params}`, { signal: controller.signal, headers: { "HX-Request": "true" } });
            if (!response.ok) throw new Error(response.statusText);
            results.innerHTML = (await response.text()) || HINT;
            setActive(-1);
            sync();
        } catch (error) {
            if (error.name === "AbortError") return;
            results.innerHTML = `<div class="gs-empty">Could not search: ${esc(error.message)}</div>`;
        }
        form.classList.remove("loading");
    }

    function open() {
        // just under the calendar's header, by the button
        panel.style.top = `${(calendar.querySelector(".tlc-head")?.offsetHeight || 56) + 6}px`;
        panel.hidden = false;
        if (!results.innerHTML.trim()) results.innerHTML = HINT;
        sync();
        input.focus();
        input.select();
    }

    function close() {
        panel.hidden = true;
        setActive(-1);
    }

    // the search button is drawn by timeline.js among its tools (re-rendered often): listen on the calendar
    calendar.addEventListener("click", (event) => {
        if (!event.target.closest("[data-tlc='search']")) return;
        if (panel.hidden) open(); else close();
    });

    // shown records start out picked (timeline.js tells which once loaded)
    calendar.addEventListener("timeline:shown", (event) => {
        for (const row of event.detail) {
            const [kind] = row.ref.split(":");
            if (KINDS[kind] && !picked.has(row.ref)) picked.set(row.ref, { key: KINDS[kind].key, label: KINDS[kind].label, title: row.title });
        }
        sync();
    });

    input.addEventListener("input", () => {
        clearTimeout(timer);
        timer = setTimeout(search, 250);
    });
    input.addEventListener("search", search);
    select.addEventListener("change", () => { search(); input.focus(); });

    results.addEventListener("mousemove", (event) => {
        const item = event.target.closest(".tls-result");
        if (item) setActive(items().indexOf(item));
    });

    results.addEventListener("click", (event) => {
        const more = event.target.closest("[data-gs-kind]");
        if (more) {
            select.value = more.dataset.gsKind;
            search();
            input.focus();
            return;
        }
        const item = event.target.closest(".tls-result");
        if (!item || event.target.closest(".tls-open")) return;   // its arrow opens its page
        toggle(item);
        input.focus();
    });

    panel.addEventListener("click", (event) => {
        const button = event.target.closest("[data-tls]");
        if (!button) return;
        const action = button.dataset.tls;
        if (action === "close") close();
        else if (action === "show") show();
        else if (action === "clear") { picked.clear(); sync(); input.focus(); }
        else if (action === "unpick") { picked.delete(button.dataset.ref); sync(); input.focus(); }
    });

    // arrows move through the matches, Enter picks (the first without one chosen), Ctrl/⌘ + Enter shows, Escape closes
    panel.addEventListener("keydown", (event) => {
        const list = items();
        if (event.key === "Escape") {
            event.preventDefault();   // keep the query: browsers clear type="search" inputs on Escape
            close();
            calendar.querySelector("[data-tlc='search']")?.focus();
        } else if (event.key === "Enter" && (event.metaKey || event.ctrlKey)) {
            event.preventDefault();
            show();
        } else if (event.target === input && event.key === "ArrowDown" && list.length) {
            event.preventDefault();
            setActive((active + 1) % list.length);
        } else if (event.target === input && event.key === "ArrowUp" && list.length) {
            event.preventDefault();
            setActive(active <= 0 ? list.length - 1 : active - 1);
        } else if (event.target === input && event.key === "Enter") {
            event.preventDefault();
            const item = list[active >= 0 ? active : 0];
            if (item) {
                toggle(item);
                if (active < 0) setActive(0);
            }
        }
    });

    // close on a press outside it (but on its button, which toggles it); on mousedown, since a click inside may
    // remove what was clicked (a picked chip) before the click reaches the document
    document.addEventListener("mousedown", (event) => {
        if (!panel.hidden && !panel.contains(event.target) && !event.target.closest("[data-tlc='search']")) close();
    });

    sync();
})();
