/** Pure helpers for the "附近新店" panel: split detected shops by watch area. */

export const ALL_AREAS = "all";
export const OTHER_AREA = "_other";

/**
 * Group shops by watch area, in the order the areas are listed.
 * Each group: { id, name, shops: [{ shop, idx }], unread }.
 * `idx` is the shop's position in the original list (used by the analyse buttons).
 * Shops whose area no longer exists go to a trailing "其他" group.
 * Areas with no shops are kept (count 0) so every watch area gets a chip.
 */
export function groupShopsByArea(areas, shops, seenAt = 0) {
  const groups = new Map();
  for (const a of areas || []) {
    groups.set(a.id, { id: a.id, name: a.name, shops: [], unread: 0 });
  }
  (shops || []).forEach((shop, idx) => {
    let g = groups.get(shop.area_id);
    if (!g) {
      g = groups.get(OTHER_AREA);
      if (!g) {
        g = { id: OTHER_AREA, name: "其他", shops: [], unread: 0 };
        groups.set(OTHER_AREA, g);
      }
    }
    g.shops.push({ shop, idx });
    if ((shop.first_seen || 0) > seenAt) g.unread += 1;
  });
  // Keep "其他" last even if it was created before later areas (it never is, but be explicit)
  const list = [...groups.values()];
  return [...list.filter((g) => g.id !== OTHER_AREA), ...list.filter((g) => g.id === OTHER_AREA)];
}

/** Fall back to "all" when the remembered area was removed. */
export function validAreaFilter(filter, groups) {
  if (!filter || filter === ALL_AREAS) return ALL_AREAS;
  return groups.some((g) => g.id === filter) ? filter : ALL_AREAS;
}
