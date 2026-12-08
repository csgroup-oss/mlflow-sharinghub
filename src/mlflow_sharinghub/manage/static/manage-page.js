(() => {
  const script = document.currentScript;
  const apiBase = script?.dataset.apiBase;
  const errorMessage = document.getElementById("delete-error");
  if (!apiBase || !errorMessage) {
    return;
  }

  document.addEventListener("click", async (event) => {
    if (!(event.target instanceof Element)) {
      return;
    }
    const button = event.target.closest("[data-delete-workspace]");
    if (!(button instanceof HTMLButtonElement)) {
      return;
    }

    const name = button.dataset.deleteWorkspace;
    const mode = button.dataset.mode;
    if (!name || (mode !== "RESTRICT" && mode !== "CASCADE")) {
      errorMessage.hidden = false;
      errorMessage.textContent = "Invalid workspace deletion action.";
      return;
    }

    if (mode === "CASCADE") {
      if (!window.confirm(`CASCADE may delete MLflow resources in ${name}. Continue?`)) {
        return;
      }
      if (window.prompt(`Type ${name} to confirm cascading deletion:`) !== name) {
        return;
      }
    } else if (
      !window.confirm(
        `Delete ${name} using RESTRICT? Deletion will fail if associated resources prevent it.`
      )
    ) {
      return;
    }

    button.disabled = true;
    errorMessage.hidden = true;
    try {
      const response = await fetch(
        `${apiBase}${encodeURIComponent(name)}?mode=${mode}`,
        { method: "DELETE", credentials: "same-origin" }
      );
      if (response.status === 401) {
        window.location.assign(script?.dataset.authUrl || "/auth");
        return;
      }
      if (!response.ok) {
        const detail = await response.text();
        throw new Error(detail || `Request failed with status ${response.status}.`);
      }
      window.location.reload();
    } catch (error) {
      errorMessage.textContent =
        error instanceof Error ? error.message : "Workspace deletion failed.";
      errorMessage.hidden = false;
      button.disabled = false;
    }
  });
})();
