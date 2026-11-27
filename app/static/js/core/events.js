/* Cross-view notifications.

   Tabs stay mounted, so a change made in one screen (a new category, a new
   department) must tell the other open screens that their catalog is stale. */

export const CATALOG_CHANGED = "pos:catalog-changed";

export function announceCatalogChange(type = "catalog") {
  window.dispatchEvent(new CustomEvent(CATALOG_CHANGED, { detail: { type } }));
}
