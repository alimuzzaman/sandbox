(() => {
  if (window !== window.top || !window.ipc) return;
  const send = window.ipc.postMessage.bind(window.ipc);
  const stringify = JSON.stringify;
  const invokeKey = __INVOKE_KEY__;
  const internals = window.__TAURI_INTERNALS__;
  Object.defineProperty(internals, "postMessage", {
    value(message) {
      const { cmd, callback, error, payload } = message;
      if (!(cmd === "choose_project_directory" || cmd === "desktop_appearance" || cmd === "retry_backend") ||
          typeof payload?.key !== "string" || payload.key.length !== 43) {
        internals.runCallback(error, "Unauthorized desktop IPC call.");
        return;
      }
      const data = { key: payload.key };
      if (cmd === "desktop_appearance" && payload.change != null) {
        const { name, value } = payload.change;
        if ((name !== "layout" && name !== "color") ||
            typeof value !== "string" || value.length > 14 || Object.keys(payload.change).length !== 2) {
          internals.runCallback(error, "Invalid desktop appearance preference.");
          return;
        }
        data.change = { name, value };
      }
      send(stringify({
        cmd, callback, error, payload: data,
        options: { customProtocolIpcBlocked: true },
        __TAURI_INVOKE_KEY__: invokeKey,
      }));
    },
  });
})();
