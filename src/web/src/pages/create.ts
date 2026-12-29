import { esc } from "../dom";
import { fetchRemotes } from "../api";
import { currentRoute, hostContext, localHostPath, navigate } from "../router";
import { act } from "../actions";
import { toast } from "../ui/toast";
import { store } from "../state";
import { patchHtml } from "../ui/morph";
import { busyHolder } from "../ui/poller";

type Location = "local" | "remote";
type Review =
  | { location: "local"; projectDir: string; label: string }
  | { location: "remote"; remote: string; template: string; slug: string };
type RemoteChoices =
  | { status: "idle" | "loading" | "unavailable" }
  | { status: "ready"; names: string[] };

const draft = { location: "local" as Location, project: "", label: "", remote: "", template: "", slug: "" };
let review: Review | null = null;
let remoteChoices: RemoteChoices = { status: "idle" };

const INPUTS = {
  project: "createProject", label: "createLabel", remote: "createRemote",
  template: "createTemplate", slug: "createSlug",
} as const;

export function captureCreateDraft(): void {
  for (const [key, id] of Object.entries(INPUTS) as [keyof typeof INPUTS, string][]) {
    const field = document.getElementById(id) as HTMLInputElement | HTMLSelectElement | null;
    if (field && !field.disabled) draft[key] = field.value;
  }
}

export function doCreate(): void {
  if (hostContext(currentRoute()).kind !== "local") {
    toast("New instance is available only for the local host", "err");
    return;
  }
  review = null;
  navigate("/create");
}

export function initCreateView(): void {
  // The dashboard morphs attributes in place. A native select keeps its live
  // selection separately from the selected attributes after user interaction.
  const select = document.querySelector<HTMLSelectElement>("#createRemote");
  if (select && !select.disabled) select.value = draft.remote;
}

function repaint(workflow: HTMLElement, focus?: string): void {
  patchHtml(workflow, workflowView());
  initCreateView();
  if (focus) workflow.querySelector<HTMLElement>(focus)?.focus();
}

async function chooseProjectDirectory(form: HTMLFormElement): Promise<void> {
  const input = form.querySelector<HTMLInputElement>("#createProject");
  if (!input) return;
  try {
    const selected = await window.sandboxDesktop?.chooseProjectDirectory();
    if (!selected || !input.isConnected) return;
    input.value = selected;
    captureCreateDraft();
    clearError(form);
    input.focus();
  } catch {
    if (input.isConnected) showError(form, INPUTS.project, "Could not open the folder picker. Enter the path directly.");
  }
}

async function loadRemoteChoices(workflow: HTMLElement): Promise<void> {
  if (remoteChoices.status === "loading") return;
  remoteChoices = { status: "loading" };
  repaint(workflow);
  try {
    const { remotes } = await fetchRemotes();
    const names = remotes.filter(remote => !remote.local).map(remote => remote.name);
    remoteChoices = { status: "ready", names };
    if (!names.includes(draft.remote)) draft.remote = "";
  } catch {
    remoteChoices = { status: "unavailable" };
  }
  const current = document.querySelector<HTMLElement>("[data-create-workflow]");
  if (current && draft.location === "remote" && !review) {
    const retry = current.querySelector('[data-create-action="load-remotes"]');
    const focus = document.activeElement === retry && remoteChoices.status === "ready" && remoteChoices.names.length
      ? "#createRemote" : undefined;
    captureCreateDraft();
    repaint(current, focus);
  }
}

function clearError(form: HTMLFormElement): void {
  form.querySelector("[aria-invalid]")?.removeAttribute("aria-invalid");
  form.querySelector("[aria-errormessage]")?.removeAttribute("aria-errormessage");
  form.querySelector<HTMLElement>("#createError")?.replaceChildren();
}

function showError(form: HTMLFormElement, fieldId: string, message: string): void {
  clearError(form);
  const error = form.querySelector<HTMLElement>("#createError");
  if (error) error.textContent = message;
  const field = form.querySelector<HTMLElement>(`#${fieldId}`);
  field?.setAttribute("aria-invalid", "true");
  field?.setAttribute("aria-errormessage", "createError");
  field?.focus();
}

function validateCreate(form: HTMLFormElement): Review | null {
  if (draft.location === "local") {
    const projectDir = draft.project.trim();
    const label = draft.label.trim().toLowerCase();
    if (!projectDir.startsWith("/")) {
      showError(form, INPUTS.project, "Enter an absolute local project path.");
    } else if (label && !/^[a-z0-9][a-z0-9_-]{0,30}$/.test(label)) {
      showError(form, INPUTS.label, "Use up to 31 letters, digits, underscores or hyphens. Start with a letter or digit.");
    } else {
      return { location: "local", projectDir, label };
    }
    return null;
  }

  const template = draft.template.trim();
  const slug = draft.slug.trim();
  if (!template.startsWith("/") || /[\u0000-\u001f\u007f]/.test(template)) {
    showError(form, INPUTS.template, "Enter the absolute path to the committed hosting template.");
  } else if (remoteChoices.status !== "ready" || !remoteChoices.names.includes(draft.remote)) {
    showError(form, INPUTS.remote, "Choose a registered remote.");
  } else if (!/^[a-z0-9][a-z0-9-]{0,62}$/.test(slug)) {
    showError(form, INPUTS.slug, "Use up to 63 lowercase letters, digits or hyphens. Start with a letter or digit.");
  } else {
    return { location: "remote", remote: draft.remote, template, slug };
  }
  return null;
}

function shellQuote(value: string): string {
  return "'" + value.replace(/'/g, "'\\''") + "'";
}

export function hostingPlanCommand(remote: string, template: string, slug: string): string {
  return `sb host stack up --remote=${shellQuote(remote)} --template=${shellQuote(template)} --name=${shellQuote(slug)} --plan --json`;
}

async function copyPlan(workflow: HTMLElement): Promise<void> {
  const code = workflow.querySelector<HTMLElement>("#createPlan");
  if (!code?.textContent) return;
  try {
    await navigator.clipboard.writeText(code.textContent);
    toast("Plan command copied.", "ok");
  } catch {
    if (!code.isConnected) return;
    code.focus();
    const range = document.createRange();
    range.selectNodeContents(code);
    const selection = window.getSelection();
    selection?.removeAllRanges();
    selection?.addRange(range);
    toast("Command selected. Press Ctrl+C or Command+C to copy.", "info");
  }
}

export function initCreateForm(detail: HTMLElement): void {
  detail.addEventListener("submit", event => {
    const form = event.target;
    if (!(form instanceof HTMLFormElement) || !form.hasAttribute("data-create-form")) return;
    event.preventDefault();
    const route = currentRoute();
    if (route.page !== "create" || hostContext(route).kind !== "local") return;

    const workflow = form.closest<HTMLElement>("[data-create-workflow]");
    if (!workflow) return;
    if (review) {
      if (review.location === "local" && form.dataset.createForm === "review" && busyHolder(store.busy, "*") === null) {
        void act(review.label || "new instance", "create", { project_dir: review.projectDir, label: review.label });
      }
      return;
    }
    if (form.dataset.createForm !== "configure") return;
    captureCreateDraft();
    review = validateCreate(form);
    if (review) repaint(workflow, "#createReview");
  });

  detail.addEventListener("input", event => {
    const target = event.target;
    if (!(target instanceof HTMLInputElement || target instanceof HTMLSelectElement)) return;
    if (target.form?.dataset.createForm === "configure") clearError(target.form);
  });

  detail.addEventListener("change", event => {
    const target = event.target;
    if (!(target instanceof HTMLInputElement) || target.name !== "createLocation" || !target.checked) return;
    const workflow = target.closest<HTMLElement>("[data-create-workflow]");
    if (!workflow || review) return;
    captureCreateDraft();
    draft.location = target.value === "remote" ? "remote" : "local";
    repaint(workflow, `#createLocation-${draft.location}`);
    if (draft.location === "remote") void loadRemoteChoices(workflow);
  });

  detail.addEventListener("click", event => {
    if (!(event.target instanceof Element)) return;
    const button = event.target.closest<HTMLButtonElement>("button[data-create-action]");
    const workflow = button?.closest<HTMLElement>("[data-create-workflow]");
    if (!button || !workflow) return;
    switch (button.dataset.createAction) {
      case "folder":
        if (button.form) void chooseProjectDirectory(button.form);
        break;
      case "configure":
        review = null;
        repaint(workflow, draft.location === "local" ? "#createProject" : "#createTemplate");
        break;
      case "load-remotes":
        void loadRemoteChoices(workflow);
        break;
      case "copy-plan":
        if (review?.location === "remote") void copyPlan(workflow);
        break;
    }
  });
}

const icons = {
  folder: '<path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2Z"/>',
  local: '<rect x="4" y="4" width="16" height="12" rx="2"/><path d="M2 20h20"/>',
  remote: '<path d="M6 18a4 4 0 0 1-.8-7.9 6 6 0 0 1 11.3-1.1A4.5 4.5 0 1 1 18 18Z"/>',
  more: '<path d="M5 12h.01M12 12h.01M19 12h.01" stroke-width="3"/>',
  arrow: '<path d="M4 12h16m-6-6 6 6-6 6"/>',
  chevron: '<path d="m9 6 6 6-6 6"/>',
  check: '<path d="m5 12 4 4L19 6"/>',
};

function icon(name: keyof typeof icons): string {
  return `<svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor"
    stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">${icons[name]}</svg>`;
}

function locationOption(location: Location, title: string, description: string): string {
  return `<label class="create-location">
    <input type="radio" id="createLocation-${location}" name="createLocation" value="${location}"
      aria-labelledby="createLocationTitle-${location}" aria-describedby="createLocationHint-${location}"
      ${draft.location === location ? "checked" : ""}>
    ${icon(location)}
    <span><strong id="createLocationTitle-${location}">${title}</strong><small id="createLocationHint-${location}">${description}</small></span>
  </label>`;
}

function remoteField(): string {
  const names = remoteChoices.status === "ready" ? remoteChoices.names : [];
  const unavailable = remoteChoices.status === "unavailable";
  const placeholder = unavailable ? "Remote list unavailable"
    : remoteChoices.status !== "ready" ? "Loading registered remotes…"
    : names.length ? "Choose a remote" : "No registered remotes";
  return `<div class="create-field">
    <label for="createRemote">Registered remote</label>
    <select id="createRemote" ${names.length ? "" : "disabled"}>
      <option value="">${placeholder}</option>
      ${names.map(name => `<option value="${esc(name)}" ${name === draft.remote ? "selected" : ""}>${esc(name)}</option>`).join("")}
    </select>
    ${names.length ? "" : `<button type="button" class="create-text-button" data-create-action="load-remotes"
      aria-disabled="${remoteChoices.status === "idle" || remoteChoices.status === "loading"}">Refresh remotes</button>`}
  </div>`;
}

function configFields(): string {
  if (draft.location === "remote") return `
    <div class="create-field">
      <label for="createTemplate">Committed hosting template</label>
      <input id="createTemplate" type="text" value="${esc(draft.template)}" placeholder="/path/to/sandbox.hosting.yml"
        autocomplete="off" spellcheck="false" aria-describedby="createTemplateHint">
      <p id="createTemplateHint" class="create-hint">Use an absolute path on the machine where you’ll run Sandbox.</p>
    </div>
    <div class="create-columns">
      ${remoteField()}
      <div class="create-field">
        <label for="createSlug">Stack name</label>
        <input id="createSlug" type="text" value="${esc(draft.slug)}" placeholder="preview" maxlength="63"
          autocomplete="off" spellcheck="false">
      </div>
    </div>`;

  return `<div class="create-field">
      <label for="createProject">Project folder</label>
      <div class="create-folder">
        ${icon("folder")}
        <input id="createProject" type="text" value="${esc(draft.project)}" placeholder="/path/to/project"
          autocomplete="off" spellcheck="false">
        ${window.sandboxDesktop ? `<button id="chooseProject" type="button" data-create-action="folder"
          aria-label="Choose folder" title="Choose folder">${icon("more")}</button>` : ""}
      </div>
    </div>
    <dl class="create-columns">
      <div><dt>Runtime</dt><dd class="create-setting">From project settings</dd></div>
      <div><dt>PHP version</dt><dd class="create-setting">From project settings</dd></div>
    </dl>`;
}

function configureView(): string {
  const localLabel = `<div class="create-field">
    <label for="createLabel">Instance label <span class="create-hint">(optional)</span></label>
    <input id="createLabel" type="text" value="${esc(draft.label)}" placeholder="review" maxlength="31"
      autocomplete="off" spellcheck="false">
  </div>`;

  return `<form data-create-form="configure" data-key="create-configure" class="create-form">
    ${configFields()}
    <fieldset>
      <legend>Location</legend>
      <div class="create-columns">
        ${locationOption("local", "Local", "Run on this machine")}
        ${locationOption("remote", "Remote", "Build a hosted stack plan")}
      </div>
    </fieldset>
    ${draft.location === "local" ? localLabel : ""}
    <p id="createError" role="alert" class="create-error"></p>
    <div class="create-actions">
      <a class="create-button" href="${localHostPath()}" data-link>Cancel</a>
      <button class="create-button create-primary" type="submit"
        ${draft.location === "remote" && (remoteChoices.status !== "ready" || !remoteChoices.names.length) ? "disabled" : ""}>
        Continue ${icon("arrow")}
      </button>
    </div>
  </form>`;
}

function reviewFacts(rows: [string, string][]): string {
  return `<dl class="create-summary">${rows.map(([label, value]) =>
    `<div><dt>${label}</dt><dd>${esc(value)}</dd></div>`).join("")}</dl>`;
}

function reviewView(selection: Review): string {
  const heading = '<h2 id="createReview" tabindex="-1">Review &amp; create</h2>';
  const back = '<button class="create-button" type="button" data-create-action="configure">Back</button>';
  if (selection.location === "remote") {
    const command = hostingPlanCommand(selection.remote, selection.template, selection.slug);
    return `<section data-key="create-review-remote" class="create-form" aria-labelledby="createReview">
      ${heading}
      ${reviewFacts([["Location", "Remote hosted stack"], ["Remote", selection.remote],
        ["Template", selection.template], ["Stack name", selection.slug]])}
      <div class="create-plan">
        <h3 id="createPlanHeading">CLI plan</h3>
        <p class="create-hint">Run this command in a terminal with Sandbox to preview the stack.</p>
        <pre id="createPlan" tabindex="0" aria-labelledby="createPlanHeading"><code>${esc(command)}</code></pre>
      </div>
      <div class="create-actions">${back}
        <button type="button" class="create-button create-primary" data-create-action="copy-plan">Copy plan command</button>
      </div>
    </section>`;
  }
  const busy = busyHolder(store.busy, "*") !== null;
  return `<form data-create-form="review" data-key="create-review-local" class="create-form" aria-labelledby="createReview">
    ${heading}
    ${reviewFacts([["Project folder", selection.projectDir], ["Location", "Local"],
      ["Instance label", selection.label || "Default"]])}
    <p class="create-hint">Creation runs in the background. Follow progress in the activity panel.</p>
    <div class="create-actions">${back}
      <button class="create-button create-primary" type="submit" ${busy ? "disabled" : ""}>
        ${busy ? "Action pending · see activity" : "Create environment"}
      </button>
    </div>
  </form>`;
}

function workflowView(): string {
  return `<ol class="create-steps" aria-label="Create environment steps">
    <li ${review ? "" : 'aria-current="step"'}><span aria-hidden="true">${review ? icon("check") : "1"}</span>Configure</li>
    <li ${review ? 'aria-current="step"' : ""}><span aria-hidden="true">2</span>Review &amp; create</li>
  </ol>${review ? reviewView(review) : configureView()}`;
}

export function createView(): string {
  return `<div class="create-page">
    <nav aria-label="Breadcrumb" class="create-breadcrumb">
      <a href="/" data-link>Workspace</a>${icon("chevron")}<span aria-current="page">Create environment</span>
    </nav>
    <h1>Create environment</h1>
    <p class="create-intro">Set up an isolated environment for development or testing.</p>
    <div data-create-workflow>${workflowView()}</div>
  </div>`;
}
