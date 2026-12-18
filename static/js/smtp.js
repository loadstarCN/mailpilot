"use strict";

const smtpForm = document.querySelector("#smtp-editor");
if (smtpForm) {
    const {port, transport, is_default: preferred, is_active: active} = smtpForm.elements;
    const defaults = {tls: "587", ssl: "465"};
    let suggested = defaults[transport.value];
    function syncMode() {
        const next = defaults[transport.value];
        if (next && (!port.value || port.value === suggested)) port.value = next;
        if (next) suggested = next;
        document.querySelector("#mode-hint").textContent = next
            ? (port.value !== next ? "保留自定义端口，请确认服务商支持此组合。" : "")
            : "密码和邮件将以明文传输。仅在受控网络且端点已受信时使用。";
    }
    function syncDefault() {
        const conflict = preferred.checked && active && !active.checked;
        const unset = preferred.defaultChecked && !preferred.checked;
        const hint = document.querySelector("#default-hint");
        preferred.setCustomValidity(conflict ? "请启用通道或取消默认" : "");
        hint.textContent = conflict ? "停用的通道不能设为默认，请取消默认或重新启用。"
            : unset ? "取消后项目将没有默认通道。未指定通道的任务可能失败。"
            : "未指定通道的任务使用项目默认通道。设为默认后会替换原有选择。";
        hint.classList.toggle("warning-text", Boolean(unset || conflict));
        if (unset) {
            smtpForm.dataset.confirm = hint.textContent;
            smtpForm.dataset.action = "仍然保存";
        } else delete smtpForm.dataset.confirm;
    }
    for (const input of transport) input.addEventListener("change", syncMode);
    port.addEventListener("change", syncMode);
    preferred.addEventListener("change", syncDefault);
    active?.addEventListener("change", syncDefault);
    syncMode();
    syncDefault();
}
