/* Pure navigation and progress rules, also exercised with node --test. */
(function (root) {
  "use strict";
  const key = item => `${item.doc.id}/p${item.page.number}`;
  function queue(index, filters) {
    const result = [];
    for (const doc of index.documents || []) {
      for (const page of doc.pages || []) {
        const review = page.review || {};
        if (filters.high && page.priority < 90) continue;
        if (filters.status === "pending" && review.complete) continue;
        if (filters.status === "follow_up" && !(review.complete && review.needs_follow_up)) continue;
        if (filters.category && !page.categories.includes(filters.category)) continue;
        result.push({doc, page});
      }
    }
    return result.sort((a, b) => b.page.priority - a.page.priority || a.doc.source.localeCompare(b.doc.source) || a.page.number - b.page.number);
  }
  function nextKey(before, after, currentKey, wrapPending=false) {
    const position = before.findIndex(item => key(item) === currentKey);
    const available = new Set(after.map(key));
    for (const item of before.slice(position + 1)) {
      if (available.has(key(item))) return key(item);
    }
    // An item may disappear from the pending queue after its final decision.
    if (wrapPending) for (const item of after) {
      if (key(item) !== currentKey) return key(item);
    }
    return null;
  }
  function totals(index) {
    const result = {pages: 0, checked: 0, followUp: 0};
    for (const doc of index.documents || []) {
      for (const page of doc.pages || []) {
        result.pages++;
        if (page.review?.complete) result.checked++;
        if (page.review?.complete && page.review?.needs_follow_up) result.followUp++;
      }
    }
    return result;
  }
  const api = {key, queue, nextKey, totals};
  root.ReviewWorkflow = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(globalThis);
