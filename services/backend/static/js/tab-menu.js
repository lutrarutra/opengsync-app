// Right-click menu and reset confirmation shared by the customizable tab bars of insiders: the dashboard dock
// (dashboard-layout.js) and the tab bars of the main pages (page-tabs.js). Styled as a Bootstrap .dropdown-menu.
(function () {
    "use strict";

    let menu = null;

    function close() {
        if (menu) menu.remove();
        menu = null;
    }

    // items: {icon, label, onSelect, disabled} or "divider"
    function open(event, items) {
        event.preventDefault();
        close();
        menu = document.createElement("ul");
        menu.className = "dropdown-menu show tab-context-menu";
        menu.setAttribute("role", "menu");
        items.forEach((item) => {
            const li = document.createElement("li");
            if (item === "divider") {
                li.innerHTML = '<hr class="dropdown-divider">';
            } else {
                const button = document.createElement("button");
                button.type = "button";
                button.className = "dropdown-item";
                button.disabled = !!item.disabled;
                const icon = document.createElement("i");
                icon.className = `bi ${item.icon} me-2`;
                icon.setAttribute("aria-hidden", "true");
                button.append(icon, document.createTextNode(item.label));
                button.addEventListener("click", () => { close(); item.onSelect(); });
                li.appendChild(button);
            }
            menu.appendChild(li);
        });
        document.body.appendChild(menu);
        // keep the menu inside the viewport
        const r = menu.getBoundingClientRect();
        menu.style.left = `${Math.min(event.clientX, window.innerWidth - r.width - 4)}px`;
        menu.style.top = `${Math.min(event.clientY, window.innerHeight - r.height - 4)}px`;
        const first = menu.querySelector("button:not(:disabled)");
        if (first) first.focus();
    }

    function confirmReset(title, text, onConfirm) {
        Swal.fire({
            titleText: title,
            text: text,
            icon: "warning",
            showCancelButton: true,
            confirmButtonText: "Reset",
        }).then((result) => { if (result.isConfirmed) onConfirm(); });
    }

    document.addEventListener("pointerdown", (e) => { if (menu && !menu.contains(e.target)) close(); });
    document.addEventListener("keydown", (e) => { if (e.key === "Escape") close(); });
    window.addEventListener("blur", close);
    window.addEventListener("resize", close);

    window.TabMenu = { open, close, confirmReset };
})();
