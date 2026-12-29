import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { stripTypeScriptTypes } from "node:module";
import { setImmediate } from "node:timers/promises";
import { test } from "node:test";
import { runInNewContext } from "node:vm";
import { esc } from "../src/dom.ts";
import { busyHolder } from "../src/ui/poller.ts";

const source = stripTypeScriptTypes(
  readFileSync(new URL("../src/pages/create.ts", import.meta.url), "utf8")
    .replace(/^import[\s\S]*?;$/gm, "")
    .replace(/^export /gm, ""),
  { mode: "strip" },
);

function setup() {
  let html = "";
  let focused = "";
  let validationMessage = "";
  const fields = new Map<string, { value: string }>();
  const listeners = new Map<string, (event: unknown) => void>();
  const posts: unknown[][] = [];
  const busy: Record<string, string> = {};
  const workflow = {
    querySelector: (selector: string) => ({ focus: () => { focused = selector; } }),
  };
  const detail = { addEventListener: (event: string, listener: (event: unknown) => void) => listeners.set(event, listener) };
  const error = {
    set textContent(message: string) { validationMessage = message; },
    replaceChildren: () => { validationMessage = ""; },
  };
  class Form {
    dataset: { createForm: string };
    constructor(step: string) { this.dataset = { createForm: step }; }
    hasAttribute(name: string) { return name === "data-create-form"; }
    closest() { return workflow; }
    querySelector(selector: string) { return selector === "#createError" ? error : null; }
  }
  class RemoteInput {
    name = "createLocation";
    checked = true;
    value = "remote";
    closest() { return workflow; }
  }
  const view = runInNewContext(source + "\n({ createView, initCreateForm, hostingPlanCommand })", {
    document: {
      getElementById: (id: string) => fields.get(id) ?? null,
      querySelector: (selector: string) => selector === "[data-create-workflow]" ? workflow : null,
      activeElement: null,
    },
    window: {},
    esc,
    busyHolder,
    currentRoute: () => ({ page: "create" }),
    hostContext: () => ({ kind: "local" }),
    localHostPath: () => "/host/local",
    patchHtml: (_container: unknown, markup: string) => { html = markup; },
    store: { busy },
    act: (...args: unknown[]) => { posts.push(args); busy["*"] = "create"; },
    fetchRemotes: async () => ({ remotes: [{ name: "this-server", local: true }, { name: "qa-host" }] }),
    HTMLFormElement: Form,
    HTMLInputElement: RemoteInput,
  }) as {
    createView: () => string;
    initCreateForm: (element: typeof detail) => void;
    hostingPlanCommand: (remote: string, template: string, slug: string) => string;
  };
  view.initCreateForm(detail);
  return {
    ...view, posts, fields,
    html: () => html,
    focused: () => focused,
    error: () => validationMessage,
    submit: (step: string) => {
      let prevented = false;
      listeners.get("submit")?.({ target: new Form(step), preventDefault: () => { prevented = true; } });
      assert.equal(prevented, true);
    },
    useRemote: () => listeners.get("change")?.({ target: new RemoteInput() }),
  };
}

test("local creation validates and reviews the draft before submitting the existing action once", () => {
  const page = setup();
  const initial = page.createView();
  assert.match(initial, /data-create-form="configure"/);
  assert.doesNotMatch(initial, /\son(?:submit|click|change)=|id="chooseProject"/);
  page.fields.set("createProject", { value: "relative/path" });
  page.submit("configure");
  assert.match(page.error(), /absolute local project path/);
  assert.deepEqual(page.posts, []);

  page.fields.set("createProject", { value: " /fixture/<project> " });
  page.fields.set("createLabel", { value: " Review_A " });
  page.submit("configure");
  assert.match(page.html(), /data-create-form="review"/);
  assert.match(page.html(), /\/fixture\/&lt;project&gt;/);
  assert.match(page.html(), />review_a<\/dd>/);
  assert.equal(page.focused(), "#createReview");
  assert.deepEqual(page.posts, []);

  page.submit("review");
  page.submit("review");
  assert.equal(page.posts.length, 1);
  const [name, action, data] = page.posts[0];
  assert.equal(name, "review_a");
  assert.equal(action, "create");
  assert.deepEqual({ ...(data as object) }, { project_dir: "/fixture/<project>", label: "review_a" });
});

test("remote review lists registered remote names and only renders a CLI plan", async () => {
  const page = setup();
  page.useRemote();
  await setImmediate();
  assert.match(page.html(), /<option value="qa-host"/);
  assert.doesNotMatch(page.html(), /this-server/);

  page.fields.set("createRemote", { value: "qa-host" });
  page.fields.set("createTemplate", { value: "/fixture/a & b/sandbox.hosting.yml" });
  page.fields.set("createSlug", { value: "pr-12" });
  page.submit("configure");
  assert.match(page.html(), /CLI plan/);
  assert.match(page.html(), /a &amp; b/);
  assert.match(page.html(), /--plan --json/);
  assert.doesNotMatch(page.html(), /--confirm|type="submit"/);
  page.submit("review");
  assert.deepEqual(page.posts, []);
});

test("CLI plan treats all three arguments as single shell words", () => {
  const { hostingPlanCommand } = setup();
  const command = hostingPlanCommand("qa 'host'", "/fixture/a 'quoted' \$(echo unsafe)", "pr-12");
  assert.equal(command, [
    "sb host stack up",
    String.raw`--remote='qa '\''host'\'''`,
    String.raw`--template='/fixture/a '\''quoted'\'' $(echo unsafe)'`,
    "--name='pr-12' --plan --json",
  ].join(" "));
});
