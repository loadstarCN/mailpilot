"use strict";

const MP = (() => {
    const root = document.documentElement;
    const themeButton = document.querySelector("#theme-toggle");
    themeButton.addEventListener("click", () => {
        const theme = root.dataset.theme === "light" ? "dark" : "light";
        root.dataset.theme = theme;
        try { localStorage.setItem("mailpilot-theme", theme); } catch {}
    });

    const sidebar = document.querySelector("#sidebar");
    if (sidebar) {
        const opener = document.querySelector("#open-nav");
        const closer = sidebar.querySelector("[data-close-nav]");
        const scrim = document.querySelector("#scrim");
        const narrow = matchMedia("(max-width: 1023px)");
        function menu(open) {
            const expanded = narrow.matches && open;
            sidebar.toggleAttribute("data-open", expanded);
            sidebar.inert = narrow.matches && !expanded;
            scrim.hidden = !expanded;
            document.querySelector(".workspace").inert = expanded;
            document.querySelector(".skip").inert = expanded;
            document.body.classList.toggle("menu-open", expanded);
            opener.setAttribute("aria-expanded", String(expanded));
            if (expanded) closer.focus();
            else if (narrow.matches && sidebar.contains(document.activeElement)) opener.focus();
        }
        menu(false);
        narrow.addEventListener("change", () => menu(false));
        opener.addEventListener("click", () => menu(true));
        for (const node of [scrim, closer]) node.addEventListener("click", () => menu(false));
        document.addEventListener("keydown", event => {
            if (event.key === "Escape" && !scrim.hidden && !document.querySelector("dialog[open]")) {
                menu(false);
                opener.focus();
            }
        });
    }

    let toastTimer;
    function notify(message) {
        const toast = document.querySelector(".toast");
        const parent = document.querySelector("dialog[open]") || document.body;
        parent.append(toast);
        toast.textContent = message;
        toast.hidden = false;
        clearTimeout(toastTimer);
        toastTimer = setTimeout(() => { toast.hidden = true; }, 3500);
    }

    async function copy(value) {
        try {
            await navigator.clipboard.writeText(value);
            notify("已复制到剪贴板");
        } catch {
            notify("浏览器未允许复制，请选择文字后手动复制");
        }
    }

    document.addEventListener("click", event => {
        const target = event.target.closest("button");
        if (!target) return;
        if (target.hasAttribute("data-copy")) copy(target.dataset.copy);
        if (target.hasAttribute("data-dismiss")) target.closest(".notice").remove();
        if (target.hasAttribute("data-close")) target.closest("dialog").close();
        if (target.dataset.password) {
            const input = document.getElementById(target.dataset.password);
            input.type = input.type === "password" ? "text" : "password";
            target.setAttribute("aria-pressed", String(input.type === "text"));
        }
    });

    function openModal(modal, trigger) {
        // WebKit 鼠标点击按钮时可能不聚焦，原生 dialog 关闭时会回到更早的控件。
        trigger?.focus({preventScroll: true});
        modal.showModal();
        modal.addEventListener("close", () => {
            if (trigger?.isConnected && !document.querySelector("dialog[open]") &&
                document.activeElement === document.body) {
                trigger.focus({preventScroll: true});
            }
        }, {once: true});
    }

    const dialog = document.querySelector("#confirmation");
    const confirmButton = dialog.querySelector("[data-confirmed]");
    let pending;
    dialog.addEventListener("close", () => { pending = null; });
    confirmButton.addEventListener("click", () => {
        if (!pending) return;
        const {form, button, token} = pending;
        dialog.close();
        const ticket = document.createElement("input");
        ticket.type = "hidden";
        ticket.name = "_confirmation";
        ticket.value = token;
        form.append(ticket);
        form.dataset.confirmed = "yes";
        try { form.requestSubmit(button || undefined); }
        finally {
            delete form.dataset.confirmed;
            ticket.remove();
        }
    });
    document.addEventListener("submit", async event => {
        const form = event.target;
        if (event.defaultPrevented || form.method !== "post") return;
        if (form.hasAttribute("data-confirm") && !form.dataset.confirmed) {
            event.preventDefault();
            if (form.hasAttribute("aria-busy") || pending) return;
            form.setAttribute("aria-busy", "true");
            const button = event.submitter;
            const controller = new AbortController();
            const timer = setTimeout(() => controller.abort(), 10000);
            try {
                const body = new URLSearchParams(new FormData(form));
                if (button?.name) body.set(button.name, button.value);
                const info = await request(form.getAttribute("action") || location.href, {
                    method: "POST", body, signal: controller.signal,
                    headers: {"X-Mailpilot-Confirm": "1"},
                });
                if (!info.confirmation || !form.isConnected || dialog.open) return;
                dialog.querySelector("#confirm-message").textContent = info.message;
                dialog.querySelector("[autofocus]").textContent = info.dismiss_label || "取消";
                confirmButton.textContent = info.label;
                pending = {form, button, token: info.confirmation};
                openModal(dialog, button);
            } catch (error) {
                notify(error.name === "AbortError" ? "确认请求超时，请重试" : error.message);
            } finally {
                clearTimeout(timer);
                form.removeAttribute("aria-busy");
            }
            return;
        }
        if (form.getAttribute("aria-busy") === "true") event.preventDefault();
        else form.setAttribute("aria-busy", "true");
    });
    window.addEventListener("pageshow", () => {
        document.querySelectorAll("form[aria-busy]").forEach(form => form.removeAttribute("aria-busy"));
    });

    const firstError = document.querySelector('[aria-invalid="true"]');
    if (firstError) {
        const details = firstError.closest("details");
        if (details) details.open = true;
        firstError.focus();
    }

    function post(fields) {
        const body = new URLSearchParams(fields);
        body.set("_csrf_token", document.querySelector('meta[name="csrf-token"]').content);
        return {method: "POST", body};
    }

    async function request(url, options = {}, format = "json") {
        let response;
        try {
            response = await fetch(url, {cache: "no-store", ...options});
        } catch (err) {
            if (err.name === "AbortError") throw err;
            throw new Error("网络连接失败，请检查网络后重试");
        }
        if (response.redirected || [401, 403].includes(response.status)) {
            throw new Error("会话已失效，请重新登录");
        }
        const isJSON = response.headers.get("content-type")?.includes("application/json");
        if ([409, 422, 429].includes(response.status) && isJSON) {
            const info = await response.json();
            const missing = info.missing?.length ? "，请检查变量 " + info.missing.join("、") : "";
            throw new Error((info.error || info.detail || "输入格式有误") + missing);
        }
        if (!response.ok) throw new Error("暂时无法获取数据（HTTP " + response.status + "）");
        if (format === "text" && response.headers.get("content-type")?.startsWith("text/plain")) {
            return response.text();
        }
        if (format === "snapshot" && isJSON) {
            return {data: await response.json(), at: response.headers.get("X-Snapshot-At") || Date.now()};
        }
        if (!isJSON || format !== "json") throw new Error("返回格式异常，请刷新页面");
        return response.json();
    }

    function preview(frame, html) {
        // 无脚本、无同源权限，不加载邮件中的外部资源。
        frame.srcdoc = '<meta http-equiv="Content-Security-Policy" content="' + frame.dataset.policy +
            '"><meta name="referrer" content="no-referrer"><style>body{overflow-wrap:anywhere}img{max-width:100%}</style>' +
            (html || "");
    }

    const clock = new Intl.DateTimeFormat("zh-CN", {
        timeZone: root.dataset.zone, hour12: false, hour: "2-digit", minute: "2-digit", second: "2-digit",
    });
    return {post, request, preview, notify, copy, openModal, time: value => clock.format(new Date(value))};
})();
