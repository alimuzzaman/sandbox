import { test } from "node:test";
import assert from "node:assert/strict";
import { detailWriteMode, morphChildren, patchHtml } from "../src/ui/morph.ts";
import { remoteBusyVisible, routeLoads } from "../src/ui/refresh-policy.ts";
import { parse } from "../src/router.ts";

// A stand-in for the few DOM members the morph uses, counting every write.
class FakeNode {
  nodeType: number;
  nodeName: string;
  nodeValue: string | null;
  parentNode: FakeNode | null = null;
  childNodes: FakeNode[] = [];
  writes = 0;
  attrs = new Map<string, string>();
  html = "";
  constructor(nodeType: number, nodeName: string, nodeValue: string | null = null) {
    this.nodeType = nodeType; this.nodeName = nodeName; this.nodeValue = nodeValue;
  }
  get firstChild(): FakeNode | null { return this.childNodes[0] || null; }
  get nextSibling(): FakeNode | null {
    const siblings = this.parentNode?.childNodes || [];
    return siblings[siblings.indexOf(this) + 1] || null;
  }
  get attributes(): Array<{ name: string; value: string }> {
    return [...this.attrs].map(([name, value]) => ({ name, value }));
  }
  getAttribute(name: string): string | null { return this.attrs.has(name) ? this.attrs.get(name)! : null; }
  hasAttribute(name: string): boolean { return this.attrs.has(name); }
  setAttribute(name: string, value: string): void { this.writes++; this.attrs.set(name, value); }
  removeAttribute(name: string): void { this.writes++; this.attrs.delete(name); }
  insertBefore(node: FakeNode, before: FakeNode | null): FakeNode {
    node.parentNode?.childNodes.splice(node.parentNode.childNodes.indexOf(node), 1);
    const at = before ? this.childNodes.indexOf(before) : this.childNodes.length;
    this.childNodes.splice(at, 0, node);
    node.parentNode = this;
    this.writes++;
    return node;
  }
  removeChild(node: FakeNode): FakeNode {
    this.childNodes.splice(this.childNodes.indexOf(node), 1);
    node.parentNode = null;
    this.writes++;
    return node;
  }
  set innerHTML(value: string) { this.html = value; this.writes++; }
  get innerHTML(): string { return this.html; }
}

function h(tag: string, attrs: Record<string, string> = {}, ...children: Array<FakeNode | string>): FakeNode {
  const el = new FakeNode(1, tag.toUpperCase());
  for (const [name, value] of Object.entries(attrs)) el.attrs.set(name, value);
  for (const child of children) el.insertBefore(typeof child === "string" ? new FakeNode(3, "#text", child) : child, null);
  el.writes = 0;
  return el;
}

const morph = (from: FakeNode, to: FakeNode): void => morphChildren(from as unknown as Node, to as unknown as Node);

test("identical markup skips every DOM write", () => {
  const target = h("main");
  assert.equal(patchHtml(target as unknown as Element, "<p>3 running</p>"), true);
  assert.equal(target.writes, 1);
  assert.equal(patchHtml(target as unknown as Element, "<p>3 running</p>"), false);
  assert.equal(target.writes, 1);
  assert.equal(patchHtml(target as unknown as Element, "<p>3 running</p>", true), true, "a route change always rebuilds");
  assert.equal(target.writes, 2);
});

test("changed text updates in place without replacing its parents", () => {
  const title = h("h1", {}, "Hosts");
  const count = h("p", { class: "count" }, "3 running");
  const text = count.firstChild!;
  const root = h("main", {}, h("section", { id: "summary" }, title, count));
  const section = root.firstChild!;
  morph(root, h("main", {}, h("section", { id: "summary" }, h("h1", {}, "Hosts"), h("p", { class: "count" }, "4 running"))));
  assert.equal(root.firstChild, section);
  assert.equal(section.childNodes[0], title);
  assert.equal(section.childNodes[1], count);
  assert.equal(count.firstChild, text);
  assert.equal(text.nodeValue, "4 running");
  assert.equal(root.writes + section.writes + title.writes + count.writes, 0, "only the text node changed");
});

test("attributes follow the new markup", () => {
  const button = h("button", { class: "a", disabled: "" }, "Refresh");
  const root = h("div", {}, button);
  morph(root, h("div", {}, h("button", { class: "b", title: "Refresh now" }, "Refresh")));
  assert.equal(root.firstChild, button);
  assert.deepEqual(button.attributes, [{ name: "class", value: "b" }, { name: "title", value: "Refresh now" }]);
});

test("an open <details> stays open and a closed one stays closed", () => {
  const open = h("details", { open: "" }, h("summary", {}, "Processes"));
  const closed = h("details", {}, h("summary", {}, "Containers"));
  const root = h("div", {}, open, closed);
  morph(root, h("div", {}, h("details", {}, h("summary", {}, "Processes")), h("details", { open: "" }, h("summary", {}, "Containers"))));
  assert.equal(open.hasAttribute("open"), true);
  assert.equal(closed.hasAttribute("open"), false);
});

test("an open dropdown keeps its open state while its other classes update", () => {
  const pop = h("div", { "data-csel-pop": "", class: "absolute mt-1" });
  const root = h("div", {}, pop);
  morph(root, h("div", {}, h("div", { "data-csel-pop": "", class: "hidden absolute mt-2" })));
  assert.equal(pop.getAttribute("class"), "absolute mt-2");
  const menu = h("div", { "data-rowmenu-pop": "", class: "hidden absolute" });
  const list = h("nav", {}, menu);
  morph(list, h("nav", {}, h("div", { "data-rowmenu-pop": "", class: "absolute" })));
  assert.equal(menu.getAttribute("class"), "absolute hidden");
});

test("plugin search results filled by their handler survive a redraw", () => {
  const result = h("div", {}, "akismet");
  const box = h("div", { id: "plugResults", "data-morph-preserve": "" }, result);
  const root = h("div", {}, box);
  morph(root, h("div", {}, h("div", { id: "plugResults", "data-morph-preserve": "" })));
  assert.deepEqual(box.childNodes, [result]);
});

test("different nodes are replaced, extra ones removed, new ones appended", () => {
  const keep = h("p", {}, "a");
  const root = h("div", {}, keep, h("span", {}, "b"), h("em", {}, "c"));
  const incoming = h("ul", {}, "list");
  morph(root, h("div", {}, h("p", {}, "a"), incoming));
  assert.equal(root.childNodes.length, 2);
  assert.equal(root.childNodes[0], keep);
  assert.equal(root.childNodes[1], incoming);
});

test("nodes with a different id are never reused for each other", () => {
  const first = h("section", { id: "stack-a" }, "a");
  const root = h("div", {}, first);
  morph(root, h("div", {}, h("section", { id: "stack-b" }, "b")));
  assert.notEqual(root.firstChild, first);
  assert.equal(root.firstChild!.getAttribute("id"), "stack-b");
});

test("only a route change rebuilds the panel; polls patch in place", () => {
  assert.equal(detailWriteMode(null, "/hosting"), "replace");
  assert.equal(detailWriteMode("/", "/hosting"), "replace");
  assert.equal(detailWriteMode("/hosting", "/hosting"), "morph");
});

test("a background poll never shows a loaded host as busy", () => {
  assert.equal(remoteBusyVisible(false, true), false);
  assert.equal(remoteBusyVisible(false, false), true);
  assert.equal(remoteBusyVisible(true, true), true);
});

test("a typed /usage URL or back/forward loads usage like the sidebar link", () => {
  assert.deepEqual(routeLoads(parse("/usage")), { usage: true, hosting: false, inventory: false });
  assert.deepEqual(routeLoads(parse("/hosting")), { usage: false, hosting: true, inventory: false });
  assert.deepEqual(routeLoads(parse("/hosting/this-server/demo")), { usage: false, hosting: true, inventory: false });
  assert.deepEqual(routeLoads(parse("/")), { usage: false, hosting: false, inventory: true });
  assert.equal(parse("/no/such/page").page, "notfound");
});
