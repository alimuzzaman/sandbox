// Which loads a route starts, and when a refresh may show itself. No DOM and no
// imports with side effects, so `node --test` covers it.

import type { Route } from "../router";

export interface RouteLoads { usage: boolean; hosting: boolean; inventory: boolean }

/** Every way of reaching a page (link, typed URL, back/forward) starts the same loads. */
export function routeLoads(route: Route): RouteLoads {
  return {
    usage: route.page === "usage",
    hosting: route.page === "hosting" || route.page === "stack",
    inventory: route.page === "remote" || route.page === "storage" || route.page === "remote-instance" ||
      route.page === "home" || route.page === "local-host",
  };
}

/**
 * A background poll refreshes a host quietly once its inventory is on screen;
 * only a refresh the user asked for, or a first load, shows as busy.
 */
export function remoteBusyVisible(foreground: boolean, hasData: boolean): boolean {
  return foreground || !hasData;
}
