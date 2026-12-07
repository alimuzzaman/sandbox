// In-place DOM patching for poll redraws. A background refresh that changes one
// number must change one text node, not rebuild the page: rebuilding replays
// CSS animations, drops focus and scroll anchors, and closes open menus.
//
// Kept free of `document` and DOM globals at import time so `node --test` can
// drive it with a small stand-in tree.

const ELEMENT = 1;

// Last markup written to each target. Identical markup skips all DOM work.
const lastHtml = new WeakMap<object, string>();

// Popovers toggle their own `hidden` class; a redraw keeps whatever the user opened.
const POPOVERS = ["data-csel-pop", "data-rowmenu-pop"];

function attr(el: Element, name: string): string {
  return el.getAttribute(name) || "";
}

// Same tag, same id and same data-key: patch in place. Anything else is replaced.
function sameKind(a: Node, b: Node): boolean {
  if (a.nodeType !== b.nodeType || a.nodeName !== b.nodeName) return false;
  if (a.nodeType !== ELEMENT) return true;
  const ea = a as Element, eb = b as Element;
  return attr(ea, "id") === attr(eb, "id") && attr(ea, "data-key") === attr(eb, "data-key");
}

function withHidden(classes: string, hidden: boolean): string {
  const tokens = classes.split(/\s+/).filter(token => token && token !== "hidden");
  if (hidden) tokens.push("hidden");
  return tokens.join(" ");
}

function syncAttributes(from: Element, to: Element): void {
  // An open <details> stays open (and a closed one closed) across redraws.
  const keepOpen = from.nodeName === "DETAILS";
  const popover = POPOVERS.some(name => from.hasAttribute(name));
  const wasHidden = popover && attr(from, "class").split(/\s+/).includes("hidden");
  for (const { name, value } of Array.from(to.attributes)) {
    if (keepOpen && name === "open") continue;
    const next = popover && name === "class" ? withHidden(value, wasHidden) : value;
    if (from.getAttribute(name) !== next) from.setAttribute(name, next);
  }
  for (const { name } of Array.from(from.attributes)) {
    if (keepOpen && name === "open") continue;
    if (!to.hasAttribute(name)) from.removeAttribute(name);
  }
}

function morphNode(from: Node, to: Node): void {
  if (from.nodeType !== ELEMENT) {
    if (from.nodeValue !== to.nodeValue) from.nodeValue = to.nodeValue;
    return;
  }
  syncAttributes(from as Element, to as Element);
  // Containers filled by their own handlers (plugin search results) keep their children.
  if ((from as Element).hasAttribute("data-morph-preserve")) return;
  morphChildren(from, to);
}

/** Make `from`'s children match `to`'s, reusing every node that still fits. `to` is consumed. */
export function morphChildren(from: Node, to: Node): void {
  let current = from.firstChild;
  let incoming = to.firstChild;
  while (incoming) {
    const following = incoming.nextSibling;
    if (current && sameKind(current, incoming)) {
      morphNode(current, incoming);
      current = current.nextSibling;
    } else {
      from.insertBefore(incoming, current);
    }
    incoming = following;
  }
  while (current) {
    const stale = current.nextSibling;
    from.removeChild(current);
    current = stale;
  }
}

/**
 * Write `html` into `target`. Returns false when the markup is unchanged and
 * nothing was touched. `replace` rebuilds the children outright (route changes).
 */
export function patchHtml(target: Element, html: string, replace = false): boolean {
  if (!replace && lastHtml.get(target) === html) return false;
  lastHtml.set(target, html);
  if (replace || !target.firstChild) {
    target.innerHTML = html;
    return true;
  }
  const template = target.ownerDocument.createElement("template");
  template.innerHTML = html;
  morphChildren(target, template.content);
  return true;
}

/** Route changes rebuild the panel; every other redraw of the same page patches it in place. */
export function detailWriteMode(previousPath: string | null, path: string): "replace" | "morph" {
  return previousPath === path ? "morph" : "replace";
}
