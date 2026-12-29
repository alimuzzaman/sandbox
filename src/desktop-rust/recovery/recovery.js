const reason = document.querySelector("#reason");
const retry = document.querySelector("#retry");
const endpoint = document.querySelector("#endpoint");
const params = new URL(location.href).searchParams;
reason.textContent = params.get("reason") ?? "Connecting to the local dashboard…";
endpoint.textContent = params.get("endpoint") ?? "Unavailable";
if (params.get("managed") === "1") {
  document.querySelector(".summary").textContent = "Reconnect to start the managed Sandbox dashboard again.";
}

retry.addEventListener("click", async () => {
  retry.disabled = true;
  retry.textContent = "Connecting…";
  try {
    if (!window.sandboxDesktop) throw new Error("Restart Sandbox Desktop to restore the reconnect button.");
    const status = await window.sandboxDesktop.retryBackend();
    if (status) reason.textContent = status;
  } catch (error) {
    reason.textContent = error instanceof Error ? error.message : String(error);
  } finally {
    retry.disabled = false;
    retry.textContent = "Reconnect";
  }
});
