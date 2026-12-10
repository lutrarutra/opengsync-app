// Lab > Timeline calendar (templates/timeline_page.html, server/routes/pages/timeline.py).
// Shows one view at a time (pools, samples, preps, projects: the dropdown in the header), each loaded from data-url when
// first picked. Scrolls sideways and loads more weeks near either edge. Under the dates, a window over all the weeks
// loaded shows the part in view: drag it to move, drag its edges to zoom. Also zooms with the buttons, Ctrl/⌘ +
// wheel or a trackpad pinch, keeping the day under the pointer in place. Labels stay pinned on the left.
// With data-show (?show=project:12,pool:3, the "Timeline" link on a record's page; later search results), it shows
// only those records instead of a view, a row each with all their events, zoomed to fit them.
// The dashboard's timeline panels (dashboard-insider.html) are more calendars on one page: Timeline.init(root) for
// each, with data-view (one view, no switch) and data-key (its own zoom, Relevant / All and folded groups).
// The page's address follows what it shows, so a link or a reload opens the same: ?view= (the dimension), &events=
// (relevant or all) and the time window, either &days= (that many days, today at its usual place) or &start=&end=
// (those days, ISO dates). These win over what this browser kept; the dashboard's panels leave the address alone.
(function () {
    function init(root) {
        if (!root || root.dataset.tlcReady) return;
        root.dataset.tlcReady = "1";

        const DAY_MS = 864e5;
        const CHUNK = 56;            // days loaded per fetch (8 weeks, so the range keeps starting on a Monday)
        const EDGE = 400;            // px from an edge that triggers loading more
        const LABEL_W = parseFloat(getComputedStyle(root).getPropertyValue("--tl-label-width")) || 280;   // the label column (CSS)
        const ZOOMS = [3, 5, 8, 12, 18, 26, 38, 56, 80];   // px per day: the steps of the buttons and the wheel
        const MIN_PX = ZOOMS[0], MAX_PX = ZOOMS[ZOOMS.length - 1];    // dragging the window's edges zooms in between
        const clampPx = (value) => Math.min(MAX_PX, Math.max(MIN_PX, value));
        // what is kept for this browser: per calendar (data-key: a dashboard panel's own), the view only on the page
        const SUFFIX = root.dataset.key ? `-${root.dataset.key}` : "";
        const STORE = `timeline-zoom${SUFFIX}`;
        const VIEW_STORE = "timeline-view";
        const MAX_DAYS = 364;        // per fetch (the server takes at most 366)
        // the page's own calendar keeps its settings in the address (not a dashboard panel)
        const OWN_URL = !root.dataset.key && !root.closest(".tl-embedded");
        const params = new URLSearchParams(OWN_URL ? location.search : "");

        // the date header scrolls sideways (its scrollbar sits under the dates) and the rows follow it; the rows scroll
        // up and down only, and pass sideways wheel and trackpad scrolling to the header
        const scroller = root.querySelector(".tlc-scroll");      // the rows
        const canvas = root.querySelector(".tlc-body-canvas");
        const headBox = root.querySelector(".tlc-head");         // the header strip: tools over the labels, then the dates
        const tools = root.querySelector(".tlc-head-tools");
        const head = root.querySelector(".tlc-head-scroll");     // the dates: scrolled sideways by the code (no scrollbar)
        const brush = root.querySelector(".tlc-brush");          // under the dates: all the weeks loaded...
        const brushWin = root.querySelector(".tlc-brush-window"); // ...and the window over those in view
        const brushToday = root.querySelector(".tlc-brush-today");
        const headCanvas = root.querySelector(".tlc-head-canvas");
        let statusText = "";
        const setStatus = (text) => {
            statusText = text;
            const el = root.querySelector(".tlc-status");
            if (el) el.textContent = text;
        };
        const url = root.dataset.url;

        const dayOf = (iso) => Math.round(Date.parse(iso + "T00:00:00Z") / DAY_MS);
        const isoOf = (day) => new Date(day * DAY_MS).toISOString().slice(0, 10);
        const dateOf = (day) => new Date(day * DAY_MS);
        const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
        const short = (day) => { const d = dateOf(day); return `${d.getUTCDate()} ${MONTHS[d.getUTCMonth()]}`; };
        const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

        const today = dayOf(root.dataset.today);
        const monday = today - ((dateOf(today).getUTCDay() + 6) % 7);

        // the default zoom (also of the reset button): ZOOMS[4], or data-zoom (a dashboard panel: more weeks)
        const DEFAULT_PX = clampPx(Number(root.dataset.zoom) || ZOOMS[4]);
        let px = clampPx(Number(localStorage.getItem(STORE)) || DEFAULT_PX);
        // the view puts today at 70% of its width: mostly the past, some of what is ahead
        const TODAY_AT = 0.7;
        const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;
        const todayOffset = () => (scroller.clientWidth - LABEL_W) * TODAY_AT;
        let from = monday - 2 * CHUNK;    // first day on the calendar (16 weeks back)
        let to = monday + CHUNK - 1;      // last day on the calendar (8 weeks ahead)

        // the views (name -> label), and what each has loaded: its groups (id -> details), their and their rows'
        // events (id -> Map(event key -> event)) and the days loaded (lo..hi; null: nothing yet). Pools and samples
        // answer the same whatever the dates ("ranged": false), so they load once; projects load the weeks in view.
        const VIEWS = Object.fromEntries(JSON.parse(root.dataset.views));   // [[name, label], ...] keeps their order
        const showRefs = root.dataset.show || "";
        const showing = Boolean(showRefs);
        let shown = null;     // when showing: the answer's title and span (the days its rows cover; null: no events)
        // one view only (data-view: a dashboard panel), or the one asked for (data-start-view: ?view=, the panels'
        // link here), else the last one picked
        const fixedView = VIEWS[root.dataset.view] ? root.dataset.view : null;
        if (!fixedView && VIEWS[root.dataset.startView]) localStorage.setItem(VIEW_STORE, root.dataset.startView);
        let view = showing ? "show" : fixedView || (VIEWS[localStorage.getItem(VIEW_STORE)] ? localStorage.getItem(VIEW_STORE) : Object.keys(VIEWS)[0]);
        const stores = Object.fromEntries([...Object.keys(VIEWS), "show"].map((v) => [v, { groups: new Map(), events: new Map(), lo: null, hi: null }]));
        let loading = 0;

        // a whole answer replaces what the view had; a ranged one adds its rows to those of earlier answers (rows sorted
        // by "sort", latest first) and its events to theirs
        function merge(s, answer) {
            if (!answer.ranged) {
                s.groups = new Map();
                s.events = new Map();
            }
            for (const g of answer.groups) {
                const old = s.groups.get(g.id);
                if (old && answer.ranged) {
                    const rows = new Map(old.rows.map((r) => [r.id, r]));
                    for (const r of g.rows) rows.set(r.id, r);
                    g.rows = [...rows.values()].sort((a, b) => (a.sort < b.sort ? 1 : a.sort > b.sort ? -1 : 0));
                    // the count covers the rows of all answers
                    if (g.noun) {
                        const libs = g.rows.reduce((sum, r) => sum + (r.num_libraries || 0), 0);
                        g.sub = `${plural(g.rows.length, g.noun)} · ${plural(libs, "library").replace(/ys$/, "ies")}`;
                    }
                }
                s.groups.set(g.id, g);
            }
            const add = (id, list) => {
                if (!s.events.has(id)) s.events.set(id, new Map());
                const map = s.events.get(id);
                for (const e of list) map.set(e.key || `${e.kind}|${e.start}`, e);
            };
            for (const g of answer.groups) {
                add(g.id, g.events);
                for (const r of g.rows) add(r.id, r.events);
            }
        }

        // a spinner on the side being loaded ("left", "right"), or in the middle for the first load
        function showSpinner(side) {
            root.querySelector(".tlc-spinner")?.remove();
            if (!side) return;
            root.insertAdjacentHTML("beforeend", `<div class="tlc-spinner ${side}" role="status">
                <span class="spinner-border spinner-border-sm" aria-hidden="true"></span><span>Loading weeks…</span></div>`);
        }

        async function load(v, a, b) {
            const query = v === "show" ? `${root.dataset.showUrl}?refs=${encodeURIComponent(showRefs)}` : `${url}?view=${v}&start=${isoOf(a)}&end=${isoOf(b)}`;
            const response = await fetch(query, { headers: { Accept: "application/json" } });
            if (!response.ok) throw new Error(response.statusText);
            const answer = await response.json();
            if (v === "show") {
                shown = { label: answer.label, title: answer.title, span: answer.span };
                // for the search (timeline-search.js), which starts with them picked
                const rows = answer.groups.flatMap((g) => g.rows).map((r) => ({ ref: r.id.replace("-", ":"), title: r.title }));
                root.dispatchEvent(new CustomEvent("timeline:shown", { detail: rows }));
            }
            const s = stores[v];
            merge(s, answer);
            if (!answer.ranged) [s.lo, s.hi] = [-Infinity, Infinity];
            else [s.lo, s.hi] = [Math.min(s.lo ?? a, a), Math.max(s.hi ?? b, b)];
        }

        // load what view v is missing of days a..b (its days loaded stay one stretch, since the calendar only grows);
        // returns whether anything was loaded
        let queue = Promise.resolve();
        function fill(v, a, b, side = "middle") {
            const run = async () => {
                const s = stores[v];
                const parts = s.lo === null ? [[a, b]] : [[a, Math.min(b, s.lo - 1)], [Math.max(a, s.hi + 1), b]].filter(([p, q]) => p <= q);
                if (!parts.length) return false;
                loading++;
                setStatus("");
                showSpinner(side);
                try {
                    for (const [p, q] of parts) {
                        for (let c = p; c <= q; c += MAX_DAYS) await load(v, c, Math.min(q, c + MAX_DAYS - 1));
                    }
                    return true;
                } catch (error) {
                    setStatus(v === "show" ? `Could not load: ${error.message}` : `Could not load ${VIEWS[v].toLowerCase()} for ${short(a)} – ${short(b)}: ${error.message}`);
                    return false;
                } finally {
                    if (--loading === 0) showSpinner(null);
                }
            };
            const next = queue.then(run);
            queue = next.catch(() => false);
            return next;
        }

        // after the calendar grew or the view changed: load what the view is missing and show it
        async function ensureView(side) {
            const v = view;
            if ((await fill(v, from, to, side)) && v === view) render();
        }

        function setView(next) {
            if (next === view || !VIEWS[next] || fixedView) return;
            view = next;
            localStorage.setItem(VIEW_STORE, next);
            showLegend();
            scroller.scrollTop = 0;
            render();
            ensureView("middle");
        }

        // Relevant / All (the legend's switch): a view's relevant events only (the legend's data-relevant: projects
        // show their sequencing, sequenced and data released), or all; kept for this browser. Records shown show all.
        // A dashboard panel has no legend: its view's relevant events only, always (data-relevant).
        const legend = root.closest(".tl-embedded") ? null : (root.closest(".timeline-page") || document).querySelector(".timeline-legend");
        const EVENTS_STORE = `timeline-events${SUFFIX}`;
        const fixedRelevant = fixedView && root.dataset.relevant !== undefined;
        const eventsParam = ["relevant", "all"].includes(params.get("events")) ? params.get("events") : null;
        let onlyRelevant = fixedRelevant || (eventsParam || localStorage.getItem(EVENTS_STORE)) !== "all";
        const RELEVANT = {};   // view -> Set of event kinds
        if (fixedRelevant) RELEVANT[fixedView] = new Set(root.dataset.relevant.split(" ").filter(Boolean));
        for (const item of legend?.querySelectorAll("[data-relevant]") || []) {
            for (const v of item.dataset.relevant.split(" ").filter(Boolean)) (RELEVANT[v] ||= new Set()).add(item.dataset.kind);
        }
        // the kinds to draw (null: all)
        const kept = () => (!showing && onlyRelevant && RELEVANT[view] ? RELEVANT[view] : null);
        // relevant events, and those that opened its open stretches (periods' "by": a request only submitted, a card put on
        // the board), so no stretch starts without its event
        const keep = (list, kinds, periods = []) => (kinds
            ? list.filter((e) => kinds.has(e.kind) || periods.some((p) => p.by === e.kind && p.start === e.start)) : list);

        // the legend lists the event types the view shows (with the switch on Relevant, only those, and those drawn for
        // opening a stretch: openers, from the latest render)
        let openers = new Set();
        function showLegend() {
            const kinds = kept();
            for (const item of legend?.querySelectorAll("[data-views]") || []) {
                item.hidden = (!showing && !item.dataset.views.split(" ").includes(view)) || Boolean(kinds && !kinds.has(item.dataset.kind) && !openers.has(item.dataset.kind));
            }
            const filter = legend?.querySelector(".tl-legend-filter");
            if (!filter) return;
            filter.hidden = showing || !RELEVANT[view];
            for (const button of filter.querySelectorAll("[data-tl-events]")) {
                button.setAttribute("aria-pressed", String((button.dataset.tlEvents === "relevant") === onlyRelevant));
            }
            const names = [...(legend.querySelectorAll("[data-relevant]") || [])].filter((i) => RELEVANT[view]?.has(i.dataset.kind)).map((i) => i.textContent.trim());
            filter.querySelector("[data-tl-events='relevant']").title = `Only what matters here: ${names.join(", ")}`;
        }
        legend?.addEventListener("click", (event) => {
            const button = event.target.closest("[data-tl-events]");
            if (!button || (button.dataset.tlEvents === "relevant") === onlyRelevant) return;
            onlyRelevant = !onlyRelevant;
            localStorage.setItem(EVENTS_STORE, onlyRelevant ? "relevant" : "all");
            showLegend();
            render();
        });

        const x = (day) => (day - from) * px;

        // collapsed groups ("group:experiment-132"), kept in a cookie for this browser;
        // expanded by default
        const COLLAPSED_COOKIE = `timeline_collapsed${SUFFIX.replace("-", "_")}`;
        function readCollapsed() {
            const entry = document.cookie.split("; ").find((c) => c.startsWith(COLLAPSED_COOKIE + "="));
            const value = entry ? decodeURIComponent(entry.split("=")[1]) : "";
            return new Set(value ? value.split(",") : []);
        }
        const collapsed = readCollapsed();
        function toggleCollapsed(key) {
            if (collapsed.has(key)) collapsed.delete(key); else collapsed.add(key);
            document.cookie = `${COLLAPSED_COOKIE}=${encodeURIComponent([...collapsed].join(","))}; path=/; max-age=31536000; SameSite=Lax`;
            render();
        }
        // a group is open unless collapsed; a folded one (Stale) is closed unless opened ("open:group:stale-pools")
        const keyOf = (g) => (g.folded ? `open:group:${g.id}` : `group:${g.id}`);
        const isOpen = (g) => g.headless || (g.folded ? collapsed.has(keyOf(g)) : !collapsed.has(keyOf(g)));
        const toggleHtml = (key, what, open = !collapsed.has(key)) => {
            return `<button type="button" class="tlc-toggle" data-tlc="toggle" data-key="${esc(key)}" aria-expanded="${open}" title="${open ? "Collapse" : "Expand"} ${esc(what)}"><i class="bi bi-chevron-${open ? "down" : "right"}"></i></button>`;
        };

        // a row's name: its identifier (projects: BSA_1139) set apart from the rest, as on the dashboard
        function nameHtml(r) {
            const id = r.identifier;
            if (!id || !r.title.startsWith(id)) return esc(r.title);
            const rest = r.title.slice(id.length).trim();
            return `<span class="tl-ident">${esc(id)}</span>${rest ? ` <span class="tl-name-rest">${esc(rest)}</span>` : ""}`;
        }

        // the user looking (assigning themselves to projects)
        const ME = JSON.parse(root.dataset.user || "null");

        // a project's assignees as on the dashboard: initials (yours first: a button unassigning you) and, unless you are
        // one, a button assigning you (the project routes the dashboard uses)
        function assigneesHtml(r) {
            if (!r.assignees || !ME) return "";
            const list = [...r.assignees].sort((a, b) => (b.id === ME.id) - (a.id === ME.id));
            const mine = list.some((a) => a.id === ME.id);
            const badges = list.map((a) => (a.id === ME.id && r.unassign_url
                ? `<button type="button" class="btn badge assignee-badge badge-success" data-tl-assign="remove" data-row="${esc(r.id)}" data-url="${esc(r.unassign_url)}" title="${esc(a.name)} (you): click to unassign yourself" aria-label="Unassign yourself">${esc(a.initials)}</button>`
                : `<span class="badge assignee-badge" title="${esc(a.name)}">${esc(a.initials)}</span>`)).join("");
            const add = !mine && r.assign_url
                ? `<button type="button" class="btn assignee-badge" data-tl-assign="add" data-row="${esc(r.id)}" data-url="${esc(r.assign_url)}" title="Assign yourself" aria-label="Assign yourself"><i class="bi bi-person-fill-add"></i></button>` : "";
            return `<span class="tl-assignees">${add}${badges}</span>`;
        }

        // events drawn in the latest render, with what they belong to, for their hover cards (and rows, for their names')
        let cards = [];
        let hover = null;

        // single-day markers of a row that would overlap (the same day, or days closer than a marker is wide at this
        // zoom) fan out a little: sideways around where they were and alternately up and down, so each stays visible
        // and can be hovered. The steps (diamonds) and the small markers each have their own lane.
        const SPREAD = { step: { gap: 10, dx: 9, dy: 3 }, small: { gap: 7, dx: 7, dy: 2 } };   // px: closer than gap → one cluster
        function spread(list) {
            const offsets = new Map();
            for (const lane of ["step", "small"]) {
                const { gap, dx, dy } = SPREAD[lane];
                const points = list.filter((e) => e.end === null && Boolean(e.small) === (lane === "small"))
                    .map((e) => ({ e, at: x(dayOf(e.start)) + px / 2 }))
                    .sort((p, q) => p.at - q.at || (p.e.kind < q.e.kind ? -1 : p.e.kind > q.e.kind ? 1 : 0));
                let cluster = [];
                const place = () => {
                    const n = cluster.length;
                    cluster.forEach((p, i) => offsets.set(p.e, n > 1 ? [(i - (n - 1) / 2) * dx, i % 2 ? dy : -dy] : [0, 0]));
                    cluster = [];
                };
                for (const p of points) {
                    if (cluster.length && p.at - cluster[0].at >= gap) place();
                    cluster.push(p);
                }
                place();
            }
            return offsets;
        }

        // a track's events, spread; the small markers drawn last, so where they meet a step they sit on top of it
        function eventsHtml(list, subject, group) {
            const offsets = spread(list);
            return [...list.filter((e) => !e.small), ...list.filter((e) => e.small)]
                .map((e) => eventHtml(e, subject, group, offsets)).join("");
        }

        function eventHtml(e, subject, group, offsets) {
            const a = dayOf(e.start);
            const planned = e.done ? "" : "planned";
            const card = `data-hc="${cards.push({ e, subject, group }) - 1}" tabindex="0" aria-label="${esc(e.title)}"`;
            if (e.end === null) {
                const [dx, dy] = offsets?.get(e) || [0, 0];
                return `<i class="tl-ev tl-point ${e.small ? "tl-small" : ""} ${e.kind} ${planned}" style="left:${x(a) + px / 2 + dx}px${dy ? `;translate:0 ${dy}px` : ""}" ${card}></i>`;
            }
            const b = dayOf(e.end);
            const width = (b - a + 1) * px;
            const done = e.done_fraction ? `<i class="tl-range-done" style="width:${e.done_fraction * 100}%"></i>` : "";
            let html = `<span class="tl-ev tl-range ${e.kind} ${e.certainty || ""} ${planned}" style="left:${x(a)}px;width:${width}px" ${card}>${done}</span>`;
            if (e.late_from) {
                const l = dayOf(e.late_from);
                html += `<span class="tl-late" style="left:${x(l)}px;width:${(b - l + 1) * px}px" title="Ready only after the run starts: may miss it"></span>`;
            }
            return html;
        }

        // the stretches a row was open (worked out on the server, not stored): a band behind its events, with a card
        function periodsHtml(periods, subject, group) {
            return (periods || []).map((p) => {
                const a = dayOf(p.start), b = dayOf(p.end);
                const e = {
                    kind: "active", label: p.ongoing ? "Open" : "Was open", start: p.start, end: p.end, ongoing: p.ongoing, done: !p.ongoing,
                    title: `Open ${short(a)} – ${p.ongoing ? "now" : short(b)}`,
                    details: [["Opened", p.opened], ["Closed", p.closed || "still open"], ["Open for", plural(b - a + 1, "day")]],
                };
                const card = `data-hc="${cards.push({ e, subject, group }) - 1}" aria-label="${esc(e.title)}"`;
                return `<span class="tl-active ${p.ongoing ? "ongoing" : ""}" style="left:${x(a)}px;width:${(b - a + 1) * px}px" ${card}></span>`;
            }).join("");
        }

        function noteHtml(row, list) {
            if (!row.note || !list.length) return "";
            const end = Math.max(...list.map((e) => dayOf(e.end || e.start)));
            return `<span class="tl-bar-label ${row.late ? "late" : ""}" style="left:${x(end + 1)}px">${esc(row.note)}</span>`;
        }

        // libraries prepared of all, compact: a mini meter and "done/total"; customer pools need no prep
        function prepMeter(row) {
            if (row.customer_pool) return "";   // made by the customer: nothing to prepare (the name is blue)
            const total = row.num_libraries, done = row.num_prepared, left = total - done;
            if (!total) return "";
            return `<span class="tl-prep ${left <= 0 ? "done" : ""}" title="${done} of ${total} libraries prepared, ${left} to do"><span class="tl-prep-count">${done}/${total}</span><span class="tl-prep-meter"><i style="width:${(done / total) * 100}%"></i></span></span>`;
        }

        // the header's two parts: its tools (over the labels) and the axis (months always; week starts from 5 px a day;
        // day numbers from 18 px a day)
        function axisHtml() {
            let months = "", ticks = "";
            for (let day = from; day <= to; day++) {
                const d = dateOf(day);
                if (d.getUTCDate() === 1 || day === from) {
                    months += `<span class="tlc-month" style="left:${x(day)}px">${MONTHS[d.getUTCMonth()]} ${d.getUTCFullYear()}</span>`;
                }
                const isMonday = d.getUTCDay() === 1;
                if (px >= 18) {
                    const cls = [isMonday ? "monday" : "", d.getUTCDay() % 6 === 0 ? "weekend" : "", day === today ? "today" : ""].join(" ");
                    ticks += `<span class="tlc-day ${cls}" style="left:${x(day)}px;width:${px}px" ${day === today ? 'title="Today"' : ""}>${d.getUTCDate()}</span>`;
                } else if (px >= 5 && isMonday) {
                    ticks += `<span class="tlc-week" style="left:${x(day)}px">${d.getUTCDate()}</span>`;
                }
            }
            const options = Object.entries(VIEWS).map(([v, label]) => {
                const n = rowCount(v);
                return `<option value="${v}" ${v === view ? "selected" : ""} title="${esc(viewTitle(v))}">${esc(label)}${n === null ? "" : ` (${n})`}</option>`;
            }).join("");
            // when showing chosen records: what is shown (✕ back to the views) and a button to fit their events again
            const title = shown?.title || "Loading…";
            const picker = fixedView
                ? `<span class="tlc-view-name" title="${esc(viewTitle(view))}">${esc(VIEWS[view])}${rowCount(view) === null ? "" : ` (${rowCount(view)})`}</span>`
                : showing
                ? `<span class="tlc-show" title="Only ${esc(title)}"><i class="bi bi-crosshair" aria-hidden="true"></i><span class="tlc-show-title">${esc(shown?.label || title)}</span><a href="${esc(root.dataset.pageUrl)}" data-same-tab title="Back to the whole timeline" aria-label="Back to the whole timeline"><i class="bi bi-x-lg"></i></a></span>
                   <button type="button" class="tlc-btn" data-tlc="fit" title="Zoom to fit all its events" aria-label="Zoom to fit all its events" ${shown?.span ? "" : "disabled"}><i class="bi bi-arrows-angle-expand"></i></button>`
                : `<select class="tlc-select" data-tlc="view" aria-label="View" title="${esc(viewTitle(view))}">${options}</select>`;
            const toolsHtml = `<div class="tlc-tools">
                ${picker}
                ${root.querySelector(".tls") ? `<button type="button" class="tlc-btn" data-tlc="search" title="Find projects, requests, experiments, preps or pools and show them" aria-label="Search" aria-controls="tl-search"><i class="bi bi-search"></i></button>` : ""}
                <button type="button" class="tlc-btn" data-tlc="today" title="Scroll to today">Today</button>
                <div class="tlc-seg" role="group" aria-label="Zoom">
                    <button type="button" class="tlc-btn" data-tlc="zoom-out" title="Zoom out (Ctrl/⌘ + wheel)" aria-label="Zoom out" ${px <= MIN_PX + 0.01 ? "disabled" : ""}><i class="bi bi-dash-lg"></i></button>
                    <button type="button" class="tlc-btn" data-tlc="zoom-in" title="Zoom in (Ctrl/⌘ + wheel)" aria-label="Zoom in" ${px >= MAX_PX - 0.01 ? "disabled" : ""}><i class="bi bi-plus-lg"></i></button>
                </div>
                ${showing ? "" : `<button type="button" class="tlc-btn" data-tlc="reset" title="Reset: the default zoom, scrolled to today" aria-label="Reset zoom and scroll to today"><i class="bi bi-arrow-counterclockwise"></i></button>`}
                <span class="tlc-status text-muted" aria-live="polite">${esc(statusText)}</span></div>`;
            return [toolsHtml, `<div class="tlc-row tlc-axis"><div class="tlc-track">${months}${ticks}${px >= 18 ? "" : `<span class="tl-today-mark" style="left:${x(today) + px / 2}px" title="Today, ${short(today)}"></span>`}</div></div>`];
        }

        // what a view shows, with its row count once loaded (for the switch's tooltips)
        const VIEW_ROWS = { pools: ["pool", "Open pools: not on an experiment, and on experiments not sequenced yet"], samples: ["raw-samples request", "Library prep still to do: raw-samples requests with libraries not in a pool"], preps: ["prep", "Lab preps: those preparing by prep type, then the completed ones"], projects: ["project", "Open projects (Processing, Sequenced), the most recently sequenced first"] };
        // active rows a view has loaded (null: not loaded yet)
        function rowCount(v) {
            const s = stores[v];
            // active ones only: not those of the folded groups (Stale, Completed)
            return s.lo === null ? null : [...s.groups.values()].filter((g) => !g.folded).reduce((sum, g) => sum + g.rows.length, 0);
        }

        function viewTitle(v) {
            const [noun, what] = VIEW_ROWS[v] || ["row", VIEWS[v]];
            const n = rowCount(v);
            return n === null ? what : `${what} (${plural(n, `active ${noun}`)}; stale and completed ones not counted)`;
        }

        function render() {
            const width = (to - from + 1) * px;
            root.style.setProperty("--tlc-width", `${width}px`);
            root.style.setProperty("--tlc-week", `${7 * px}px`);
            root.style.setProperty("--tlc-grid-offset", `${x(monday) % (7 * px)}px`);
            root.style.setProperty("--today", `${x(today) + px / 2}px`);
            [tools.innerHTML, headCanvas.innerHTML] = axisHtml();
            let html = "";
            hover?.hide();
            cards = [];
            const { groups, events, lo } = stores[view];
            const kinds = kept();
            const drawnOpeners = new Set();
            const ordered = [...groups.values()].sort((a, b) => (a.sort < b.sort ? -1 : a.sort > b.sort ? 1 : 0));
            for (const g of ordered) {
                const groupKey = keyOf(g);
                const groupOpen = isOpen(g);
                const gEvents = keep([...(events.get(g.id)?.values() || [])], kinds, g.periods);
                for (const e of gEvents) if (kinds && !kinds.has(e.kind)) drawnOpeners.add(e.kind);
                const run = g.run ? `style="--run:${x(dayOf(g.run))}px"` : "";
                html += `<section class="tlc-group ${g.run ? "tl-has-run" : ""} ${g.unplanned ? "tl-unplanned" : ""} ${g.id.startsWith("stale-") ? "tl-stale" : ""} ${groupOpen ? "" : "collapsed"}" ${run}>`;
                // a group's head is a white bar on one line, folding the group at a click anywhere on it (but its links
                // and events). One without events of its own (Not on an experiment, Planned, Stale, prep types) spans the
                // whole width, its text kept in view when scrolled sideways; an experiment's keeps its text in the label
                // column and its events (created, sequencing, open) in the calendar part.
                const headOnly = !gEvents.length && !(g.periods || []).length;
                const titleHtml = g.url ? `<a href="${esc(g.url)}">${esc(g.title)}</a>` : esc(g.title);
                if (!g.headless) {
                    html += `<div class="tlc-row tlc-group-head tl-bar ${headOnly ? "tl-bar-wide" : ""}" data-tlc="toggle" data-key="${esc(groupKey)}" title="${groupOpen ? "Collapse" : "Expand"} ${esc(g.title)}">
                        <div class="tlc-band" title="${esc(g.title)} · ${esc(g.sub)}">${toggleHtml(groupKey, g.title, groupOpen)}<b>${titleHtml}</b><small>${esc(g.sub)}</small></div>`;
                    if (!headOnly) html += `<div class="tlc-track">${periodsHtml(g.periods, g.title, null)}${eventsHtml(gEvents, g.title, null)}</div>`;
                    html += `</div>`;
                }
                for (const r of groupOpen ? g.rows : []) {
                    const list = keep([...(events.get(r.id)?.values() || [])], kinds, r.periods);
                    for (const e of list) if (kinds && !kinds.has(e.kind)) drawnOpeners.add(e.kind);
                    html += `<div class="tlc-row"><div class="tlc-label"><div class="tlc-line"><a class="tlc-row-title ${r.pool_type ? `pool-${r.pool_type}` : ""}" href="${esc(r.url)}" ${r.card ? `data-hc="${cards.push({ row: r }) - 1}"` : `title="${esc(r.title)}${r.pool_type === "design" ? " (planning board card, no pool yet)" : r.pool_type ? ` (${r.pool_type} pool)` : ""}"`}>${r.pool_type === "design" ? `<i class="bi bi-palette" aria-hidden="true"></i>` : ""}${nameHtml(r)}</a>${prepMeter(r)}${assigneesHtml(r)}</div><small title="${esc(r.sub)}">${r.status ? `${r.status} ` : ""}${esc(r.sub)}</small></div>
                        <div class="tlc-track">${periodsHtml(r.periods, r.title, g.title)}${eventsHtml(list, r.title, g.title)}${noteHtml(r, list)}</div></div>`;
                }
                html += `</section>`;
            }
            if (lo !== null && !ordered.some((g) => g.rows.length || !g.headless)) {
                html = showing ? `<div class="tlc-empty text-muted">Nothing to show: no such record (${esc(showRefs)}).</div>`
                    : `<div class="tlc-empty text-muted">No ${esc((VIEW_ROWS[view] || ["row"])[0])}s open right now.</div>`;
            }
            canvas.innerHTML = html;
            if ([...drawnOpeners].sort().join() !== [...openers].sort().join()) {
                openers = drawnOpeners;
                showLegend();
            }
            syncHead();
        }

        // the header is as wide as the rows' visible area (not over their vertical scrollbar); the rows follow it
        function syncHead() {
            headBox.style.width = `${scroller.clientWidth}px`;
            scroller.scrollLeft = head.scrollLeft;
            updateBrush();
        }

        // the window: where the days in view are among all those loaded (from..to), and today's mark
        function updateBrush() {
            const total = to - from + 1, w = brush.clientWidth;
            if (!w) return;
            const start = head.scrollLeft / px, days = head.clientWidth / px;
            const width = Math.min(w, Math.max(18, (days / total) * w));
            brushWin.style.left = `${Math.min((start / total) * w, w - width)}px`;
            brushWin.style.width = `${width}px`;
            brushToday.style.left = `${((today - from + 0.5) / total) * w}px`;
            brushWin.setAttribute("aria-valuetext", `${short(Math.floor(from + start))} – ${short(Math.floor(from + start + days - 1))}`);
            queueUrl();
        }

        // the address (OWN_URL): the view, Relevant / All and the window, once the calendar is in its first place
        // (urlReady). Written a moment after the last change, replacing the entry (no history step per scroll).
        let urlReady = false, urlTimer = null;
        function queueUrl() {
            if (!OWN_URL || !urlReady) return;
            clearTimeout(urlTimer);
            urlTimer = setTimeout(writeUrl, 300);
        }
        function writeUrl() {
            const w = head.clientWidth;
            if (!w) return;
            const next = new URLSearchParams(location.search);
            for (const key of ["view", "events", "days", "start", "end"]) next.delete(key);
            if (!showing) {
                next.set("view", view);
                if (RELEVANT[view]) next.set("events", onlyRelevant ? "relevant" : "all");
            }
            // today where Today puts it: only how many days, so the link keeps following today
            if (!showing && Math.abs(head.scrollLeft - (x(today) - todayOffset())) <= 1) next.set("days", String(Math.round(w / px)));
            else {
                next.set("start", isoOf(Math.floor(visibleDay(0))));
                next.set("end", isoOf(Math.floor(visibleDay(w) - 1e-6)));
            }
            const query = next.toString().replace(/%3A/gi, ":").replace(/%2C/gi, ",");   // show=project:12,pool:3 stays readable
            if (query !== location.search.slice(1)) history.replaceState(history.state, "", `${location.pathname}?${query}${location.hash}`);
        }

        // the window the address asks for: days (today at its usual place) or start..end, zoomed to fit (when closer
        // than the closest zoom, in the middle; when not all fit, from start). Returns whether it asked for one.
        function applyUrlWindow() {
            const w = head.clientWidth;
            if (!w) return false;
            const days = Number(params.get("days"));
            if (Number.isInteger(days) && days > 0) {
                px = clampPx(w / days);
                render();
                scrollToDay(today, todayOffset());
                return true;
            }
            const iso = /^\d{4}-\d{2}-\d{2}$/;
            if (!iso.test(params.get("start") || "") || !iso.test(params.get("end") || "")) return false;
            const a = dayOf(params.get("start")), b = dayOf(params.get("end"));
            if (!(a <= b)) return false;   // also an impossible date (NaN)
            px = clampPx(w / (b - a + 1));
            from = Math.min(from, mondayOf(Math.min(a, today)) - CHUNK);
            to = Math.max(to, Math.max(Math.ceil(a + w / px), today) + CHUNK);
            render();
            const width = (b - a + 1) * px;
            scrollToDay(a, width < w ? (w - width) / 2 : 0);
            return true;
        }

        // dragging: the window moves the view; its edges zoom (the other edge's day stays put); a press beside the
        // window centres it there first. Days are absolute, so a load finishing meanwhile does not shift them.
        let drag = null;
        let resizeFrame = null;
        brush.addEventListener("pointerdown", (event) => {
            if (event.button !== 0) return;
            event.preventDefault();
            const rect = brush.getBoundingClientRect();
            const perDay = rect.width / (to - from + 1);
            const days = head.clientWidth / px;
            if (!brushWin.contains(event.target)) {
                head.scrollLeft = ((event.clientX - rect.left) / perDay - days / 2) * px;
                syncHead();
            }
            const start = from + head.scrollLeft / px;
            drag = { mode: event.target.closest("[data-edge]")?.dataset.edge || "move", x0: event.clientX, x: event.clientX, perDay, start, end: start + days, dd: 0 };
            brush.setPointerCapture(event.pointerId);
            brush.classList.add("dragging", `dragging-${drag.mode}`);
            hover?.hide();
        });
        brush.addEventListener("pointermove", (event) => {
            if (!drag) return;
            drag.x = event.clientX;
            drag.dd = (event.clientX - drag.x0) / drag.perDay;   // days moved
            if (drag.mode === "move") {
                head.scrollLeft = (drag.start + drag.dd - from) * px;
                syncHead();
                if (pinnedSide()) holdAtEdge();
            } else if (!resizeFrame) {
                resizeFrame = requestAnimationFrame(resizeTo);
            }
        });
        function resizeTo() {
            resizeFrame = null;
            if (!drag) return;
            const view = head.clientWidth;
            let start = drag.start, end = drag.end;
            if (drag.mode === "left") start = Math.min(drag.start + drag.dd, end - view / MAX_PX);
            else end = Math.max(drag.end + drag.dd, start + view / MAX_PX);
            px = clampPx(view / (end - start));
            if (drag.mode === "left") start = end - view / px;
            render();
            head.scrollLeft = (start - from) * px;
            syncHead();
        }
        // the window pushed against an end of the weeks loaded (where the pointer would put it is beyond): "left",
        // "right" or null
        function pinnedSide() {
            if (!drag || drag.mode !== "move") return null;
            const wanted = (drag.start + drag.dd - from) * px;
            if (wanted <= 0) return "left";
            if (wanted >= head.scrollWidth - head.clientWidth - 1) return "right";
            return null;
        }

        // while the window is held against an end, keep loading weeks there and moving the view along with them (a
        // chunk at a time, HOLD_PAUSE apart), until it is released or pulled back
        const HOLD_PAUSE = 1000;    // ms between chunks while held, so one can follow and let go in time
        let holding = false;
        async function holdAtEdge() {
            if (holding) return;
            holding = true;
            try {
                let side;
                while ((side = pinnedSide())) {
                    await grow(side);
                    if (!drag) break;
                    // the view to the new end, and the drag starting afresh from there and from where the pointer is
                    head.scrollLeft = side === "left" ? 0 : head.scrollWidth - head.clientWidth;
                    syncHead();
                    drag.start = from + head.scrollLeft / px;
                    drag.end = drag.start + head.clientWidth / px;
                    drag.perDay = brush.getBoundingClientRect().width / (to - from + 1);
                    drag.x0 = drag.x;
                    drag.dd = 0;
                    await new Promise((resolve) => setTimeout(resolve, HOLD_PAUSE));
                }
            } finally {
                holding = false;
            }
        }

        function endDrag() {
            if (!drag) return;
            const resized = drag.mode !== "move";
            brush.classList.remove("dragging", `dragging-${drag.mode}`);
            drag = null;
            if (resized) {
                if (!showing) localStorage.setItem(STORE, String(px));
                render();   // the zoom buttons' state
            }
            extend();
        }
        brush.addEventListener("pointerup", endDrag);
        brush.addEventListener("pointercancel", endDrag);

        // keyboard: arrows move a week, + and - zoom, Home goes to today
        brushWin.addEventListener("keydown", (event) => {
            if (event.key === "ArrowLeft" || event.key === "ArrowRight") head.scrollLeft += (event.key === "ArrowLeft" ? -7 : 7) * px;
            else if (event.key === "+" || event.key === "=") stepZoom(1);
            else if (event.key === "-") stepZoom(-1);
            else if (event.key === "Home") scrollToDay(today, todayOffset());
            else return;
            event.preventDefault();
        });

        // keep `day` at `offset` px from the left edge of the tracks
        function scrollToDay(day, offset) {
            head.scrollLeft = Math.max(0, x(day) - offset);
            syncHead();
        }

        function visibleDay(offset) {
            return from + (head.scrollLeft + offset) / px;
        }

        // add a chunk of weeks on one side
        async function grow(side) {
            if (side === "left") {
                await fill(view, from - CHUNK, from - 1, "left");
                // the weeks go in front: shift by exactly their width from where the view is now (not where it was
                // when loading started, since one may keep scrolling meanwhile), so what is on screen stays put
                const before = head.scrollLeft;
                from -= CHUNK;
                render();
                head.scrollLeft = before + CHUNK * px;
                syncHead();
            } else {
                await fill(view, to + 1, to + CHUNK, "right");
                to += CHUNK;
                render();
            }
            ensureView("middle");   // the view may have changed while the weeks loaded
        }

        async function extend() {
            if (loading || drag) return;    // not while the window is dragged (see holdAtEdge)
            if (head.scrollLeft < EDGE) await grow("left");
            else if (head.scrollLeft + head.clientWidth > head.scrollWidth - EDGE) await grow("right");
        }

        // zoom to next px a day, keeping the day at pointerX (px from the left of the dates; default: the middle)
        function setPx(next, pointerX) {
            next = clampPx(next);
            if (Math.abs(next - px) < 0.01) return;
            const offset = pointerX ?? head.clientWidth / 2;
            const day = visibleDay(offset);
            px = next;
            if (!showing) localStorage.setItem(STORE, String(px));   // a record's own zoom (fit) is not kept
            render();
            scrollToDay(day, offset);
            extend();
        }

        // the reset button: the default zoom, scrolled to today; the view stays (not with records shown, which have
        // their own zoom: fit)
        function reset() {
            if (showing) return;
            px = DEFAULT_PX;
            localStorage.removeItem(STORE);
            render();
            scrollToDay(today, todayOffset());
            extend();
        }

        // the buttons and the wheel: to the next step in or out
        function stepZoom(direction, pointerX) {
            const next = direction > 0 ? ZOOMS.find((z) => z > px + 0.01) : [...ZOOMS].reverse().find((z) => z < px - 0.01);
            if (next !== undefined) setPx(next, pointerX);
        }

        root.addEventListener("click", (event) => {
            const button = event.target.closest("[data-tlc]");
            // a header bar's links open and its events show their cards, rather than folding the group
            if (!button || (button.dataset.tlc === "toggle" && event.target.closest("a, [data-hc]"))) return;
            const action = button.dataset.tlc;
            if (action === "zoom-in") stepZoom(1);
            else if (action === "zoom-out") stepZoom(-1);
            else if (action === "today") scrollToDay(today, todayOffset());
            else if (action === "fit") fit();
            else if (action === "reset") reset();
            else if (action === "toggle") toggleCollapsed(button.dataset.key);

        });

        // assigning or unassigning yourself (a project's row): the row changes in every view that has it
        canvas.addEventListener("click", async (event) => {
            const button = event.target.closest("[data-tl-assign]");
            if (!button || button.disabled) return;
            const adding = button.dataset.tlAssign === "add";
            button.disabled = true;
            try {
                const response = await fetch(button.dataset.url, { method: adding ? "POST" : "DELETE", headers: { "X-CSRF-Token": window.csrfToken?.() || "", "HX-Request": "true" } });
                if (!response.ok) throw new Error(response.statusText || `error ${response.status}`);
                for (const s of Object.values(stores)) {
                    for (const g of s.groups.values()) {
                        for (const r of g.rows) {
                            if (r.id !== button.dataset.row || !r.assignees) continue;
                            r.assignees = r.assignees.filter((a) => a.id !== ME.id);
                            if (adding) r.assignees.push({ id: ME.id, name: ME.name, initials: ME.initials });
                        }
                    }
                }
                setStatus("");
                render();
            } catch (error) {
                button.disabled = false;
                setStatus(`Could not ${adding ? "assign" : "unassign"} you: ${error.message}`);
            }
        });

        // links on the page (names, cards, search results) open in a new tab, so the timeline stays as it is; but the
        // way back from shown records (data-same-tab)
        const page = root.closest(".timeline-page") || root;
        page.addEventListener("click", (event) => {
            const link = event.target.closest("a[href]");
            if (!link || link.hasAttribute("data-same-tab") || link.target) return;
            link.target = "_blank";
            link.rel = "noopener";
        }, true);

        root.addEventListener("change", (event) => {
            if (event.target.matches("select[data-tlc='view']")) setView(event.target.value);
        });

        // Ctrl/⌘ + wheel, and trackpad pinch (which browsers report as a wheel event with ctrlKey)
        let wheelSum = 0;
        root.addEventListener("wheel", (event) => {
            if (!(event.ctrlKey || event.metaKey)) {
                // sideways (trackpad, or Shift + wheel) moves the header, which the rows follow; up and down over the
                // header scrolls the rows; plain up and down over the rows is left to them
                const dx = event.shiftKey && !event.deltaX ? event.deltaY : event.deltaX;
                const dy = event.shiftKey ? 0 : event.deltaY;
                const overHead = headBox.contains(event.target);
                if (!dx && !overHead) return;
                event.preventDefault();
                head.scrollLeft += dx;
                scroller.scrollTop += dy;
                return;
            }
            event.preventDefault();
            wheelSum += event.deltaY;
            if (Math.abs(wheelSum) < 40) return;
            const rect = scroller.getBoundingClientRect();
            stepZoom(wheelSum < 0 ? 1 : -1, event.clientX - rect.left - LABEL_W);
            wheelSum = 0;
        }, { passive: false });

        let pending = null;
        // where the dates were scrolled to: moving the calendar in the page (the dashboard's layout does, when tabs
        // move) or hiding it (an inactive dashboard tab) resets that, so it is put back when it shows again
        let lastLeft = 0;
        head.addEventListener("scroll", () => {
            if (head.clientWidth) lastLeft = head.scrollLeft;
            scroller.scrollLeft = head.scrollLeft;
            updateBrush();
            if (pending) return;
            pending = requestAnimationFrame(() => { pending = null; extend(); });
        });

        new ResizeObserver(() => {
            if (head.clientWidth && head.scrollLeft === 0 && lastLeft > 0) head.scrollLeft = lastLeft;
            syncHead();
        }).observe(scroller);
        new ResizeObserver(updateBrush).observe(brush);

        // hover cards: what the event is, when (and how long ago or how soon), what it belongs to, its details
        const WEEKDAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
        const long = (day) => { const d = dateOf(day); return `${WEEKDAYS[d.getUTCDay()]} ${d.getUTCDate()} ${MONTHS[d.getUTCMonth()]} ${d.getUTCFullYear()}`; };

        function relative(e) {
            const a = dayOf(e.start), b = e.end ? dayOf(e.end) : a;
            if (e.ongoing) return a === today ? "started today" : `under way, started ${plural(today - a, "day")} ago`;
            if (a > today) return `in ${plural(a - today, "day")}`;
            if (b >= today) return a === today && b === today ? "today" : "under way";
            return b === today - 1 ? "yesterday" : `${plural(today - b, "day")} ago`;
        }

        // a row's name (projects, pools): its card lists what the server sent (r.card) and, for projects, who is assigned
        function rowCardHtml(r) {
            const details = [...r.card];
            const names = r.assignees ? r.assignees.map((a) => a.name + (ME && a.id === ME.id ? " (you)" : "")).join(", ") || "nobody yet" : null;
            if (names !== null) details.splice(Math.max(0, ...["Status", "Owner", "Group"].map((k) => details.findIndex(([key]) => key === k))) + 1, 0, ["Assigned", names]);
            const status = details[0]?.[0] === "Status" ? details.shift()[1] : null;
            const rows = details.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`);
            // its libraries' types and multiplexing: the library tables' pills ("type │ mux"), with how many
            if (r.library_types?.length) {
                const chips = r.library_types.map((t) => `<span class="lt-chip" title="${esc(t.type_label)}${t.mux ? ` · multiplexed: ${esc(t.mux_label)}` : ""} · ${plural(t.n, "library").replace(/ys$/, "ies")}"><span class="lt-type">${esc(t.type)}</span>${t.mux ? `<span class="lt-mux">${esc(t.mux)}</span>` : ""}<span class="lt-flag">×${t.n}</span></span>`).join("");
                const at = details.findIndex(([k]) => k === "Libraries");
                rows.splice(at < 0 ? rows.length : at + 1, 0, `<dt>Library types</dt><dd class="hc-chips">${chips}</dd>`);
            }
            // the status pill of the tables (server-rendered, components/status_badge.jinja2), else the plain chip
            const chip = r.status || (status ? `<span class="hc-chip">${esc(status)}</span>` : "");
            return `<div class="hc-head hc-row"><span class="hc-title">${nameHtml(r)}</span>${chip}</div>
                <div class="hc-body">
                    <dl class="hc-details">${rows.join("")}</dl>
                    <a class="hc-link" href="${esc(r.url)}">Open ${esc(r.id.split("-")[0])} →</a>
                </div>`;
        }

        function cardHtml(element) {
            const info = cards[Number(element.dataset.hc)];
            if (!info) return null;
            if (info.row) return rowCardHtml(info.row);
            const { e, subject, group } = info;
            const a = dayOf(e.start), b = e.end ? dayOf(e.end) : a;
            const state = e.kind === "active" ? (e.ongoing ? ["ongoing", "Open"] : ["done", "Closed"])
                : e.ongoing ? ["ongoing", "Under way"] : e.done ? ["done", "Happened"] : ["planned", a > today ? "Ahead" : "Under way"];
            const when = e.end ? `${long(a)} – ${long(b)}<small>${plural(b - a + 1, "day")}</small>` : long(a);
            const progress = e.done_fraction != null ? `<div class="hc-progress" title="${Math.round(e.done_fraction * 100)}% done"><i style="width:${e.done_fraction * 100}%"></i></div>` : "";
            const details = e.details?.length
                ? `<dl class="hc-details ${e.small ? "hc-notes" : ""}">${e.details.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join("")}</dl>` : "";
            const link = e.url ? `<a class="hc-link" href="${esc(e.url)}">${esc(e.link || "Open")} →</a>` : "";
            return `<div class="hc-head ${e.kind}">${e.kind === "active" ? `<i class="tl-active tl-legend-active"></i>` : `<i class="tl-ev ${e.end ? "tl-range" : "tl-point"} ${e.small ? "tl-small" : ""} tl-legend-ev ${e.kind}"></i>`}<span class="hc-title">${esc(e.label)}</span><span class="hc-chip ${state[0]}">${state[1]}</span></div>
                <div class="hc-body">
                    <div class="hc-when">${when}</div>
                    <div class="hc-sub">${esc(relative(e))} · ${esc(subject)}${group ? ` <span class="text-muted">in ${esc(group)}</span>` : ""}</div>
                    ${progress}${details}${link}
                </div>`;
        }

        hover = new window.HoverCard(scroller, { selector: "[data-hc]", render: cardHtml, mount: root.closest(".timeline-page") || document.body });

        // showing: zoom so the days the records span fit in view with a little room on both sides (not closer than
        // FIT_MAX px a day); if they do not fit even zoomed out all the way, show their latest part. The calendar covers
        // them and today, with a chunk of weeks to spare at both ends.
        const FIT_MAX = ZOOMS[6];
        const mondayOf = (day) => day - ((dateOf(day).getUTCDay() + 6) % 7);
        function fit() {
            if (!shown?.span) return;
            const a = dayOf(shown.span[0]), b = dayOf(shown.span[1]);
            const pad = Math.max(3, Math.round((b - a + 1) * 0.04));
            const start = a - pad, end = b + pad + 1;   // end: the day after
            const w = head.clientWidth;
            px = clampPx(Math.min(FIT_MAX, w / (end - start)));
            from = Math.min(from, mondayOf(Math.min(start, today)) - CHUNK);
            to = Math.max(to, Math.max(end, today) + CHUNK);
            render();
            const width = (end - start) * px;
            if (width <= w) scrollToDay(start, (w - width) / 2);
            else scrollToDay(end, w);
        }

        showLegend();
        render();
        if (showing) {
            fill("show", from, to).then((loaded) => {
                render();
                if (loaded && !applyUrlWindow()) fit();
                urlReady = true;
                queueUrl();
            });
        } else {
            if (!applyUrlWindow()) scrollToDay(today, todayOffset());
            urlReady = true;
            queueUrl();
            ensureView("middle");
        }
    }

    window.Timeline = { init };
    init(document.getElementById("tl-calendar"));   // Lab > Timeline
})();
