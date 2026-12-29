((recovery, dashboardOrigin, key, bootstrapPath, platform) => {
  if (window !== window.top || !window.__TAURI_INTERNALS__) return;
  const invoke = window.__TAURI_INTERNALS__.invoke;
  const here = window.location;
  let desktop;
  if (here.protocol === recovery.protocol && here.host === recovery.host && here.pathname === recovery.pathname) {
    desktop = { retryBackend: () => invoke("retry_backend", { key }) };
  } else if (dashboardOrigin && here.origin === dashboardOrigin && here.pathname !== bootstrapPath) {
    desktop = {
      platform,
      chooseProjectDirectory: () => invoke("choose_project_directory", { key }),
      appearance: Object.freeze({
        read: () => invoke("desktop_appearance", { key, change: null }),
        write: (name, value) => invoke("desktop_appearance", { key, change: { name, value } }),
      }),
    };
  } else {
    return;
  }
  Object.defineProperty(window, "sandboxDesktop", { value: Object.freeze(desktop) });
})
