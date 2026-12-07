// An unknown address or a missing instance says so, with a way back.
import { esc } from "../dom";
import { theme } from "../theme";

export function notFoundView(title: string, detail: string, href = "/", action = "Back to overview"): string {
  return `<div class="${theme.page}"><div class="${theme.shell}">
    <section role="alert" class="${theme.panel} mx-auto mt-8 max-w-xl p-8 text-center">
      <div class="${theme.label}">Not found</div>
      <h1 class="mt-2 text-[20px] font-semibold">${esc(title)}</h1>
      <p class="mt-2 text-[13px] ${theme.muted}">${esc(detail)}</p>
      <div class="mt-5 flex flex-wrap justify-center gap-2"><a href="${esc(href)}" data-link class="${theme.primary}">${esc(action)}</a>${href === "/" ? "" : `<a href="/" data-link class="${theme.button}">Overview</a>`}</div>
    </section></div></div>`;
}
