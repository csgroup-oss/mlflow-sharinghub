(() => {
  const script = document.currentScript;
  const manageUrl = script?.dataset.manageUrl;
  if (!manageUrl) {
    return;
  }

  const buttonId = "sharinghub-manage-workspaces";
  const addButton = () => {
    const existing = document.getElementById(buttonId);
    const createButton =
      document.querySelector(
        '[data-testid="mlflow.home.workspaces.create_button"]'
      ) ??
      [...document.querySelectorAll("button, [role='button'], a")].find(
        (element) => element.textContent.trim() === "Create new workspace"
      );
    if (!(createButton instanceof HTMLElement)) {
      existing?.remove();
      return;
    }
    const buttonRow = createButton.parentElement;
    const headingGroup = createButton.previousElementSibling;
    if (buttonRow instanceof HTMLElement) {
      buttonRow.style.justifyContent = "flex-end";
    }
    if (headingGroup instanceof HTMLElement) {
      headingGroup.style.marginInlineEnd = "auto";
    }
    if (existing && createButton.nextElementSibling === existing) {
      return;
    }
    existing?.remove();

    const manageButton = createButton.cloneNode(false);
    manageButton.id = buttonId;
    if (manageButton instanceof HTMLButtonElement) {
      manageButton.type = "button";
    }
    manageButton.removeAttribute("data-testid");
    manageButton.setAttribute("aria-label", "Manage workspaces");
    manageButton.textContent = "Manage workspaces";
    if (manageButton instanceof HTMLAnchorElement) {
      manageButton.href = manageUrl;
    } else {
      manageButton.addEventListener("click", () => {
        window.location.assign(manageUrl);
      });
    }
    createButton.after(manageButton);
  };

  addButton();
  new MutationObserver(addButton).observe(document.body, {
    childList: true,
    subtree: true,
  });
  window.addEventListener("popstate", addButton);
})();
