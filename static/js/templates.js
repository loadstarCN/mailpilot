"use strict";

const frame = document.querySelector("#preview");
const editor = document.querySelector("#template-editor");
if (editor) {
    const message = document.querySelector("#draft-status");
    const result = document.querySelector("#rendered-draft");
    const plain = document.querySelector("#draft-plain");
    const example = document.querySelector("#example-vars");
    const {subject, body_html: html, body_text: text} = editor.elements;
    let timer;
    let current;
    function showStatus(value, warn = false) {
        message.textContent = value;
        message.classList.toggle("warning-text", warn);
    }
    async function render() {
        clearTimeout(timer);
        current?.abort();
        if (!subject.value.trim() || !html.value.trim()) {
            result.hidden = true;
            showStatus("填写主题和 HTML 正文后自动预览。");
            return;
        }
        const controller = new AbortController();
        current = controller;
        showStatus("正在渲染…");
        try {
            const data = await MP.request("/admin/templates/preview-draft", {
                ...MP.post({subject: subject.value, body_html: html.value, body_text: text.value, variables: example.value}),
                signal: controller.signal,
            });
            if (controller.signal.aborted) return;
            document.querySelector("#draft-subject").textContent = data.subject;
            MP.preview(frame, data.body_html);
            plain.textContent = data.body_text || "未填写纯文本正文";
            result.hidden = false;
            if (data.missing.length) showStatus("示例未提供变量 " + data.missing.join("、") + "，请核对是否可选。", true);
            else showStatus("已按当前草稿渲染");
        } catch (error) {
            if (controller.signal.aborted) return;
            result.hidden = true;
            showStatus(error.message, true);
        }
    }
    for (const input of [subject, html, text, example]) {
        input.addEventListener("input", () => {
            current?.abort();
            clearTimeout(timer);
            showStatus("草稿已修改，等待预览…");
            timer = setTimeout(render, 550);
        });
    }
    document.querySelector("#render-draft").addEventListener("click", render);
    const choices = editor.querySelectorAll("[data-view]");
    for (const button of choices) {
        button.addEventListener("click", () => {
            for (const item of choices) item.setAttribute("aria-pressed", String(item === button));
            frame.hidden = button.dataset.view !== "html";
            plain.hidden = !frame.hidden;
        });
    }
    render();
}

const templateDialog = document.querySelector("#template-modal");
if (templateDialog) {
    let controller;
    templateDialog.addEventListener("close", () => {
        controller?.abort();
        frame.removeAttribute("srcdoc");
    });
    for (const button of document.querySelectorAll("[data-preview]")) {
        button.addEventListener("click", async () => {
            const status = templateDialog.querySelector("[role=status]");
            templateDialog.querySelector("h2").textContent = button.dataset.title;
            status.textContent = "正在加载…";
            frame.hidden = true;
            MP.openModal(templateDialog, button);
            controller = new AbortController();
            const {signal} = controller;
            try {
                const html = await MP.request(button.dataset.preview, {signal}, "text");
                if (signal.aborted) return;
                status.textContent = "模板原文 · 进入编辑页可使用示例变量试渲染";
                MP.preview(frame, html);
                frame.hidden = false;
            } catch (error) {
                if (!signal.aborted) status.textContent = error.message;
            }
        });
    }
}
