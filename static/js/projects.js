"use strict";

const keyDialog = document.querySelector("#key-modal");
const keyValue = document.querySelector("#key-value");
document.querySelector("#copy-key")?.addEventListener("click", () => MP.copy(keyValue.textContent));
if (keyDialog) {
    const form = document.querySelector("#verify-key");
    const password = form.elements.password;
    const error = document.querySelector("#key-error");
    const result = document.querySelector("#key-result");
    let timer, controller, url;
    function clear() {
        controller?.abort();
        clearTimeout(timer);
        keyValue.textContent = "";
        form.reset();
        password.type = "password";
        form.querySelector("[data-password]").setAttribute("aria-pressed", "false");
        form.hidden = false;
        form.querySelector("[type=submit]").disabled = false;
        error.hidden = result.hidden = true;
        url = null;
    }
    for (const button of document.querySelectorAll("[data-reveal]")) {
        button.addEventListener("click", () => {
            url = button.dataset.reveal;
            document.querySelector("#key-project").textContent = button.dataset.project;
            MP.openModal(keyDialog, button);
            password.focus();
        });
    }
    form.addEventListener("submit", async event => {
        event.preventDefault();
        const button = form.querySelector("[type=submit]");
        if (button.disabled || !url) return;
        button.disabled = true;
        error.hidden = true;
        controller = new AbortController();
        const {signal} = controller;
        try {
            const data = await MP.request(url, {...MP.post({password: password.value}),signal});
            if (signal.aborted || !keyDialog.open) return;
            keyValue.textContent = data.key;
            form.hidden = true;
            result.hidden = false;
            document.querySelector("#copy-key").focus();
            timer = setTimeout(() => keyDialog.close(), 30000);
        } catch (err) {
            if (signal.aborted) return;
            error.textContent = err.message;
            error.hidden = false;
            password.focus();
        } finally {
            password.value = "";
            button.disabled = false;
        }
    });
    keyDialog.addEventListener("close", clear);
    document.addEventListener("visibilitychange", () => {
        if (document.hidden && keyDialog.open) keyDialog.close();
    });
    window.addEventListener("pagehide", clear);
} else {
    window.addEventListener("pagehide", () => { keyValue.textContent = ""; });
}
