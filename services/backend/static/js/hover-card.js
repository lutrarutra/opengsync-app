// HoverCard: a rich card shown next to an element on hover or keyboard focus (static/style/hover-card.css).
//
//   new HoverCard(container, {
//       selector: ".item",                 // elements inside container that have a card
//       render: (element) => html | null,  // the card's content (null: no card)
//       mount: document.body,              // where the card element lives (inherits CSS variables from there)
//   });
//
// The card opens after a short delay, stays open while the pointer moves onto it (so its links can be clicked),
// sits below the element or above it when there is no room, and closes on leaving, Escape or scrolling.
//
// Page-wide, without any script: an element with [data-hover-card] shows the content of its own <template> child,
// e.g. <span data-hover-card tabindex="0">icon<template>card html</template></span> (works in htmx-loaded tables too).
(function () {
    class HoverCard {
        constructor(container, { selector, render, mount = document.body, showDelay = 220, hideDelay = 160 }) {
            this.container = container;
            this.selector = selector;
            this.render = render;
            this.showDelay = showDelay;
            this.hideDelay = hideDelay;
            this.target = null;
            this.timer = null;

            this.card = document.createElement("div");
            this.card.className = "hover-card";
            this.card.setAttribute("role", "tooltip");
            this.card.id = `hover-card-${Math.random().toString(36).slice(2, 9)}`;
            this.card.hidden = true;
            mount.appendChild(this.card);

            container.addEventListener("mouseover", (event) => this.enter(event.target.closest(this.selector)));
            container.addEventListener("mouseout", (event) => {
                const from = event.target.closest(this.selector);
                if (from && !from.contains(event.relatedTarget) && !this.card.contains(event.relatedTarget)) this.leave();
            });
            container.addEventListener("focusin", (event) => this.enter(event.target.closest(this.selector), 0));
            container.addEventListener("focusout", () => this.leave());
            this.card.addEventListener("mouseenter", () => clearTimeout(this.timer));
            this.card.addEventListener("mouseleave", (event) => {
                if (!this.target?.contains(event.relatedTarget)) this.leave();
            });
            document.addEventListener("keydown", (event) => { if (event.key === "Escape") this.hide(); });
            document.addEventListener("scroll", (event) => { if (!this.card.contains(event.target)) this.hide(); }, true);
        }

        enter(element, delay = this.showDelay) {
            if (!element || !this.container.contains(element)) return;
            clearTimeout(this.timer);
            if (element === this.target && !this.card.hidden) return;
            this.timer = setTimeout(() => this.show(element), this.card.hidden ? delay : 60);
        }

        leave() {
            clearTimeout(this.timer);
            this.timer = setTimeout(() => this.hide(), this.hideDelay);
        }

        show(element) {
            const html = this.render(element);
            if (!html) return this.hide();
            this.target?.removeAttribute("aria-describedby");
            this.target = element;
            element.setAttribute("aria-describedby", this.card.id);
            this.card.innerHTML = html;
            this.card.hidden = false;
            this.place(element);
        }

        hide() {
            clearTimeout(this.timer);
            this.card.hidden = true;
            this.target?.removeAttribute("aria-describedby");
            this.target = null;
        }

        // below the element, or above when it does not fit; kept inside the window
        place(element) {
            const gap = 8, margin = 8;
            const r = element.getBoundingClientRect();
            const c = this.card.getBoundingClientRect();
            let top = r.bottom + gap;
            if (top + c.height > window.innerHeight - margin && r.top - gap - c.height > margin) top = r.top - gap - c.height;
            let left = r.left + r.width / 2 - c.width / 2;
            left = Math.min(Math.max(margin, left), window.innerWidth - c.width - margin);
            this.card.style.top = `${Math.max(margin, top)}px`;
            this.card.style.left = `${left}px`;
        }
    }

    window.HoverCard = HoverCard;

    document.addEventListener("DOMContentLoaded", () => {
        new HoverCard(document.body, {
            selector: "[data-hover-card]",
            render: (element) => element.querySelector(":scope > template")?.innerHTML.trim() || null,
        });
    });
})();
