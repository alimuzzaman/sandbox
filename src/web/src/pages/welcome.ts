import { store } from "../state";
import { infoCard } from "../components";

export function welcome(): string {
  const n = store.data.instances.length;
  return `<div class="max-w-2xl mx-auto px-6 py-12">
    <h1 class="text-[22px] font-semibold text-neutral-900 dark:text-neutral-50">Give your coding agent a real WordPress</h1>
    <p class="mt-2 text-[14px] text-neutral-600 dark:text-neutral-300 leading-relaxed">
      The sandbox hands Codex, Claude, or another connected agent a <b>live, disposable WordPress environment</b> to work in — so it
      stops guessing and starts proving. Through the connected tools your agent can run WP-CLI, hit the
      REST API and database, open pages in a real browser, read and edit your plugin's actual code,
      and watch the logs. Each item on the left is one isolated environment the agent can fully control.</p>

    <div class="mt-7 grid grid-cols-3 gap-3">
      ${infoCard("Build", "Your agent implements features against a running install and verifies them live — not from memory.")}
      ${infoCard("Reproduce", "Hand your agent the environment and it reproduces the bug on a real stack — confirmed, not assumed.")}
      ${infoCard("Fix &amp; prove", "Reproduce → fix the real code → re-verify in the same environment. Fast, and proven.")}
    </div>

    <div class="mt-7 rounded-lg border border-blue-200 dark:border-blue-500/30 bg-blue-50 dark:bg-blue-500/10 p-4">
      <div class="text-[13px] font-medium text-neutral-800 dark:text-neutral-100">How connected agents work here</div>
      <p class="mt-1 text-[13px] text-neutral-600 dark:text-neutral-300 leading-relaxed">
        Just tell your agent <code class="px-1 rounded bg-neutral-200 dark:bg-neutral-800">focus &lt;plugin&gt;</code>
        in chat — it picks the right environment, loads your plugin's code + context, and can build,
        debug, and fix it end-to-end. Every environment also exposes its own tools
        (<code class="px-1 rounded bg-neutral-200 dark:bg-neutral-800">mcp__sandbox-&lt;name&gt;__*</code>)
        so multiple Codex or Claude sessions can work in parallel without colliding.</p>
      <button data-page-action="show-help" class="mt-2 text-[13px] text-accent dark:text-blue-400 hover:underline">How it works →</button>
    </div>

    <p class="mt-5 text-[12.5px] text-neutral-400">
      It's a real WordPress under the hood — break it, migrate it, throw it away. Snapshot or delete
      anytime; nothing here is precious.</p>

    ${n
      ? `<p class="mt-6 text-[13px] text-neutral-400">${n} environment${n === 1 ? "" : "s"} ready — pick one on the left, or hand one to your agent.</p>`
      : `<button data-page-action="new-instance" class="mt-6 px-4 py-2 rounded-full bg-accent text-white text-[13px] font-medium hover:bg-blue-700">Create your first environment</button>`}
  </div>`;
}
