/* Portal chooser: pick Point of Sale or Accounting after sign-in, switch any time. */

import { h } from "../core/dom.js";
import { icon } from "../core/icons.js";
import { button, alertBox } from "../core/ui.js";
import { currentCompany, currentUser, hasPerm, moduleOn, wordmark } from "../core/store.js";

/* Each portal is a working surface with its own landing screen and way of
   working. A portal only appears when its module is on and the role can use it. */
export function availablePortals() {
  const company = currentCompany();
  if (!company) return [];
  const portals = [];
  if (moduleOn("pos") && hasPerm("pos.sell")) {
    portals.push({
      key: "pos",
      title: "Point of Sale",
      path: "/pos",
      icon: "cart",
      tone: "#5b5bd6",
      description: "The till: ring up sales, scan barcodes, take payments, hold orders and print receipts.",
      points: ["Sell & checkout", "Cart, discounts & tips", "Receipts, holds & shifts"],
      action: "Enter Point of Sale",
    });
  }
  if (moduleOn("accounting") && hasPerm("accounting.view")) {
    portals.push({
      key: "accounting",
      title: "Accounting",
      path: "/accounting",
      icon: "coins",
      tone: "#0f9d58",
      description: "The books: journals posted straight from the till, expenses, bills, banking, assets and statements.",
      points: ["Expenses, bills & invoices", "Banking & fixed assets", "P&L, balance sheet & VAT"],
      action: "Enter Accounting",
    });
  }
  return portals;
}

export default function portalView({ onEnter = () => {}, onSignOut = null } = {}) {
  const company = currentCompany();
  const user = currentUser();
  const portals = availablePortals();
  const workspace = wordmark(company) || company?.name || "Universal POS";
  const userName = user?.full_name || user?.email || "Signed in";
  const initial = userName.trim().charAt(0).toUpperCase() || "?";

  const grid = h("div", { class: "portals__grid" });
  for (const portal of portals) {
    grid.appendChild(h("button", {
      class: "portal-card",
      type: "button",
      title: portal.action,
      onClick: () => onEnter(portal),
    },
      h("span", { class: "portal-card__top" },
        h("span", {
          class: "portal-card__icon",
          style: { background: `color-mix(in srgb, ${portal.tone} 16%, transparent)`, color: portal.tone },
        }, icon(portal.icon)),
        h("span", { class: "portal-card__arrow" }, icon("arrowRight"))),
      h("span", { class: "portal-card__title" }, portal.title),
      h("span", { class: "portal-card__desc" }, portal.description),
      h("span", { class: "portal-card__points" },
        ...portal.points.map((point) => h("span", { class: "portal-card__point" }, point))),
      h("span", { class: "portal-card__cta" }, portal.action)));
  }

  return h("div", { class: "portals" },
    h("div", { class: "portals__panel" },
      h("div", { class: "portals__head" },
        h("div", { class: "portals__brand" },
          h("div", { class: "portals__mark" }, icon("logo")),
          h("div", {},
            h("div", { class: "portals__workspace" }, workspace),
            h("div", { class: "tiny dim" }, "Choose a portal to enter"))),
        h("div", { class: "portals__user" },
          h("span", { class: "portals__avatar" }, initial),
          h("div", {},
            h("div", { class: "strong small" }, userName),
            h("div", { class: "tiny dim" }, user?.role || user?.email || "")),
          onSignOut
            ? button("Sign out", { size: "sm", variant: "ghost", icon: "logout", onClick: () => onSignOut() })
            : null)),
      h("div", {},
        h("div", { class: "portals__title" }, `Welcome back${user?.full_name ? `, ${user.full_name.split(" ")[0]}` : ""}`),
        h("div", { class: "portals__lead" }, "Where would you like to work today?")),
      grid,
      portals.length
        ? h("div", { class: "portals__foot" }, "You can switch portals at any time from the top bar.")
        : alertBox("No portals are enabled for your role yet. Ask an administrator for Point of Sale or Accounting access.", "warning")));
}
