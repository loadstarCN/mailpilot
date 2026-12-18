"use strict";

const taskModal = document.querySelector("#task-modal");
const taskData = document.querySelector("#task-data");
const taskStatus = document.querySelector("#task-status");
const taskFrame = document.querySelector("#preview");
let taskRequest;

function element(tag, text) {
    const node = document.createElement(tag);
    node.textContent = text;
    return node;
}

function fact(list, name, value, copy = false) {
    if (!value) return;
    const entry = element("dd", value);
    if (copy) {
        const button = element("button", "复制");
        button.type = "button";
        button.className = "btn ghost small";
        button.dataset.copy = value;
        button.setAttribute("aria-label", "复制" + name);
        entry.append(button);
    }
    list.append(element("dt", name), entry);
}

function timeline(list, label, time) {
    const li = document.createElement("li");
    li.append(element("time", time), element("span", label));
    list.append(li);
}

const moreCallbacks = document.querySelector("#more-callbacks");
const callbackFilter = document.querySelector("#callbacks").dataset.state;
function renderCallbacks(data, append = false) {
    const callbacks = document.querySelector("#callbacks ol");
    if (!append) callbacks.replaceChildren();
    for (const item of data.callbacks) {
        const info = ["第 " + item.round + " 轮", item.status, item.state, "尝试 " + item.attempts + " 次",
            item.last_error, item.next_at && "下次 " + item.next_at, item.event_id];
        timeline(callbacks, info.filter(Boolean).join(" · "), item.created_at);
    }
    document.querySelector("#callbacks").hidden = !callbacks.childElementCount;
    moreCallbacks.hidden = !data.before_round;
    moreCallbacks.disabled = false;
    moreCallbacks.dataset.before = data.before_round || "";
}

moreCallbacks.addEventListener("click", async () => {
    const {signal} = taskRequest;
    const params = new URLSearchParams({state: callbackFilter, before_round: moreCallbacks.dataset.before});
    moreCallbacks.disabled = true;
    try {
        const result = await MP.request("/admin/tasks/" + moreCallbacks.dataset.task + "/callbacks?" + params, {signal});
        if (!signal.aborted) renderCallbacks(result, true);
    } catch (error) {
        if (!signal.aborted) {
            moreCallbacks.disabled = false;
            MP.notify(error.message);
        }
    }
});

function renderTask(data, project) {
    const state = document.querySelector("#task-state");
    state.className = "badge " + data.status;
    state.textContent = data.status_label;
    document.querySelector("#task-title").textContent = data.subject;
    document.querySelector("#task-project").textContent = project;
    const warning = document.querySelector("#task-warning");
    warning.textContent = [data.error, data.status === "uncertain"
        ? "请用 Message-ID 和提交时间核对 SMTP 服务商记录，确认前勿重复发送。" : null]
        .filter(Boolean).join(" · ");
    warning.hidden = !warning.textContent;

    const fields = document.querySelector("#task-fields");
    fields.replaceChildren();
    fact(fields, "任务编号", data.id, true);
    fact(fields, "收件人", data.to_addrs?.join("，") || "未公开收件人");
    fact(fields, "抄送", data.cc_addrs?.join("，"));
    fact(fields, "发送通道", data.smtp_name || (data.smtp_config_id ? "未记录名称" : "未记录"));
    fact(fields, "通道编号", data.smtp_config_id, true);
    fact(fields, "发件地址", data.smtp_from);
    fact(fields, "Message-ID", data.message_id || "未记录", Boolean(data.message_id));
    fact(fields, "投递轮次", "第 " + data.delivery_round + " 轮");
    fact(fields, "重试策略", "本轮已失败 " + data.retry_count + " 次，首次尝试后最多自动重试 " + data.max_retries + " 次");
    if (data.retry_task_id) {
        const link = element("a", data.retry_task_id);
        link.href = "/admin/tasks?task_id=" + encodeURIComponent(data.retry_task_id);
        const dd = document.createElement("dd");
        dd.append(link);
        fields.append(element("dt", "补发任务"), dd);
    }
    const refusals = document.querySelector("#refusals dl");
    refusals.replaceChildren();
    for (const [address, reply] of Object.entries(data.rejected_recipients || {})) {
        fact(refusals, address, reply.code + " " + reply.message);
    }
    document.querySelector("#refusals").hidden = !refusals.childElementCount;
    const times = document.querySelector("#timeline");
    times.replaceChildren();
    for (const [name, value] of Object.entries(data.times)) timeline(times, name, value);
    const history = document.querySelector("#attempts ol");
    history.replaceChildren();
    for (const entry of data.attempts) {
        const info = [entry.round && "第 " + entry.round + " 轮", entry.smtp, entry.error,
            entry.data_at && "提交正文 " + entry.data_at, entry.message_id];
        timeline(history, info.filter(Boolean).join(" · "), entry.at);
    }
    document.querySelector("#attempts").hidden = !history.childElementCount;
    moreCallbacks.dataset.task = data.id;
    renderCallbacks(data);
    document.querySelector("#snapshot-note").textContent = data.warning ||
        (data.type === "snapshot" ? "模板渲染快照" : "邮件正文") + " · 已阻止外部资源";
    taskFrame.hidden = !data.body_html;
    if (data.body_html) MP.preview(taskFrame, data.body_html);
    const plain = document.querySelector("#task-plain");
    plain.textContent = data.body_text || "";
    plain.hidden = !data.body_text;
}

async function openTask(button) {
    taskStatus.hidden = false;
    taskStatus.textContent = "正在读取任务…";
    taskData.hidden = true;
    MP.openModal(taskModal, button);
    taskModal.scrollTop = 0;
    taskRequest = new AbortController();
    const {signal} = taskRequest;
    try {
        const data = await MP.request("/admin/tasks/" + button.dataset.task + "/preview?state=" + encodeURIComponent(callbackFilter), {signal});
        if (signal.aborted) return;
        renderTask(data, button.dataset.project);
        taskStatus.hidden = true;
        taskData.hidden = false;
    } catch (error) {
        if (!signal.aborted) taskStatus.textContent = error.message;
    }
}
taskModal.addEventListener("close", () => {
    taskRequest?.abort();
    taskFrame.removeAttribute("srcdoc");
    document.querySelector("#task-plain").textContent = "";
});
for (const button of document.querySelectorAll("[data-task]")) {
    button.addEventListener("click", () => openTask(button));
    if (button.hasAttribute("data-open")) {
        openTask(button);
    }
}
