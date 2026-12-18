"use strict";

const $ = selector => document.querySelector(selector);
const zone = document.documentElement.dataset.zone;
const requests = new Map();
const ranges = {day: 24, week: 7, month: 30};
const series = ["total", "success", "exceptions"];
let range = "day";
let chart = null;
let expired = false;

function validCount(value) {
    return Number.isSafeInteger(value) && value >= 0;
}

function assertSnapshot(ok) {
    if (!ok) throw new Error("返回数据不完整");
}

function badge(node, label, state) {
    node.textContent = label;
    node.className = "badge " + state;
}

function worker(data) {
    assertSnapshot(typeof data?.running === "boolean" && validCount(data.active_tasks) &&
        validCount(data.concurrency) && Number.isFinite(data.uptime_seconds) && data.uptime_seconds >= 0);
    assertSnapshot(typeof data.poll_healthy === "boolean" &&
        (data.poll_age === null || Number.isFinite(data.poll_age)));
    const cb = data.callbacks;
    assertSnapshot(typeof cb?.healthy === "boolean" && validCount(cb.errors) &&
        validCount(cb.oldest_due) && (cb.scan_age === null || Number.isFinite(cb.scan_age)));
    const callbackState = $("#callback-state");
    const scan = cb.scan_age === null ? "暂无成功扫描" : Math.floor(cb.scan_age) + " 秒前扫描";
    const waiting = cb.oldest_due ? "最长超期 " + cb.oldest_due + " 秒" : "无超期回调";
    callbackState.textContent = [cb.healthy ? "回调调度正常" : "回调调度未就绪",
        scan, cb.errors ? "连续异常 " + cb.errors + " 次" : null, waiting].filter(Boolean).join(" · ");
    callbackState.classList.toggle("warning-text", !cb.healthy || cb.errors > 0 || cb.oldest_due > 60);
    const minutes = Math.floor(data.uptime_seconds / 60);
    const ready = data.poll_healthy && cb.healthy;
    const status = !data.running ? "已停止" : data.poll_age === null ? "启动中" :
        !data.poll_healthy ? "轮询超时" : !cb.healthy ? "回调未就绪" : "运行中";
    badge($("#ws-running"), status, ready ? "sent" : "failed");
    $("#ws-concurrency").textContent = data.concurrency;
    $("#ws-active").textContent = data.active_tasks;
    $("#ws-uptime").textContent = Math.floor(minutes / 60) + "h " + minutes % 60 + "m";
}

function queue(data) {
    const keys = ["pending", "processing", "retry"];
    assertSnapshot([...keys, "delayed", "scheduled"].every(key => validCount(data?.[key])));
    for (const key of keys) $("#depth-" + key).textContent = data[key];
    $("#delay").textContent = "到期超 5 分钟 " + data.delayed + " · 未到期 " + data.scheduled;
    $("#delay").classList.toggle("warning-text", data.delayed > 0);
}

// 图表与数据表共享同一快照，绘制失败时仍能读取各时间段的值。
const plot = $("#plot");
const table = $("#trend-data");
const dates = new Intl.DateTimeFormat("zh-CN", {timeZone: zone, month: "2-digit", day: "2-digit"});
function trend(data) {
    assertSnapshot(Array.isArray(data) && data.length === ranges[range] &&
        data.every(row => Number.isFinite(Date.parse(row.time_bucket)) &&
            series.every(key => validCount(row[key]))));
    chart = data;
    const rows = document.createDocumentFragment();
    for (const row of data) {
        const tr = document.createElement("tr");
        const day = dates.format(new Date(row.time_bucket));
        const label = range === "day" ? day + " " + MP.time(row.time_bucket).slice(0,5) : day;
        for (const value of [label, ...series.map(key => row[key])]) {
            const td = document.createElement("td");
            td.textContent = value;
            tr.append(td);
        }
        rows.append(tr);
    }
    table.querySelector("tbody").replaceChildren(rows);
    for (const key of series) $("#sum-" + key).textContent = data.reduce((sum, row) => sum + row[key], 0);
    table.hidden = false;
    plot.hidden = false;
    $("#chart-hint").textContent = "";
    try {
        draw();
    } catch {
        plot.hidden = true;
        table.open = true;
        $("#chart-hint").textContent = "图表不可用，已切换至数据表";
    }
}

function svg(name, attrs, content) {
    const node = document.createElementNS("http://www.w3.org/2000/svg", name);
    for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, String(value));
    if (content !== undefined) node.textContent = content;
    return node;
}

function draw() {
    if (!chart || plot.hidden || !plot.clientWidth) return;
    const width = plot.clientWidth;
    const height = 232;
    const max = Math.max(1, ...chart.map(row => row.total));
    const step = Math.ceil(max / 4);
    const left = 14 + String(step * 4).length * 7;
    const right = width - 20;
    const x = i => left + (right - left) * i / (chart.length - 1);
    const y = value => 199 - 178 * value / (step * 4);
    const canvas = svg("svg", {viewBox: "0 0 " + width + " " + height, width, height,
        role: "img", "aria-label": "按创建时间统计的投递趋势，具体数值可查看下方数据表"});
    for (let i = 0; i <= 4; i++) {
        const value = step * i;
        canvas.append(svg("line", {x1: left, x2: right, y1: y(value), y2: y(value), class: "gridline"}));
        canvas.append(svg("text", {x: left - 8, y: y(value) + 4, "text-anchor": "end"}, value));
    }
    const ticks = Math.min(chart.length, Math.max(3, Math.floor((right-left)/84)+1));
    for (let i = 0; i < ticks; i++) {
        const index = Math.round(i * (chart.length - 1) / (ticks - 1));
        const date = new Date(chart[index].time_bucket);
        const label = range === "day" ? MP.time(date).slice(0, 5) : dates.format(date);
        canvas.append(svg("text", {x: x(index), y: 222, "text-anchor": "middle"}, label));
    }
    for (const key of series) {
        const points = chart.map((row, i) => x(i) + "," + y(row[key])).join(" ");
        if (key === "total") {
            canvas.append(svg("polygon", {points: left + ",199 " + points + " " + right + ",199",
                fill: "var(--blue)", opacity: .075}));
        }
        const group = svg("g", {class: "series-" + key});
        group.append(svg("polyline", {points, fill: "none", stroke: "currentColor",
            "stroke-width": 2.3, "stroke-linejoin": "round", "stroke-dasharray": key === "exceptions" ? "5 4" : "none"}));
        chart.forEach((row,i) => {
            if (row[key]) group.append(svg("circle", {cx:x(i), cy:y(row[key]), r:3, fill:"currentColor"}));
        });
        canvas.append(group);
    }
    const gap = x(1) - left;
    chart.forEach((row,i) => {
        const hit = svg("rect", {x: x(i)-gap/2, y: 8, width:gap, height:200, class:"hit"});
        const time = dates.format(new Date(row.time_bucket)) + (range === "day" ? " " + MP.time(row.time_bucket).slice(0,5) : "");
        hit.addEventListener("pointerenter", () => {
            $("#chart-hint").textContent = time + " · 新建 " + row.total + " · 全部接收 " + row.success + " · 异常 " + row.exceptions;
        });
        canvas.append(hit);
    });
    plot.replaceChildren(canvas);
}
if ("ResizeObserver" in window) new ResizeObserver(draw).observe(plot);
else window.addEventListener("resize", draw);

async function load(id, endpoint, render) {
    if (expired || document.hidden) return;
    const status = $("#" + id + " .snapshot");
    requests.get(id)?.abort();
    const controller = new AbortController();
    requests.set(id, controller);
    const timer = setTimeout(() => controller.abort(), 8500);
    try {
        const {data, at} = await MP.request("/admin/monitoring/api/" + endpoint,
            {signal: controller.signal}, "snapshot");
        if (requests.get(id) !== controller) return;
        const time = MP.time(at);
        render(data);
        status.dataset.last = time;
        status.textContent = "更新于 " + time;
        status.classList.remove("warning-text");
    } catch (error) {
        if (requests.get(id) !== controller || document.hidden) return;
        if (error.message.includes("会话已失效")) {
            expired = true;
            $("#session-expired").hidden = false;
            stopStream("会话已失效");
        }
        const message = error.name === "AbortError" ? "请求超时" : error.message;
        status.textContent = message + (status.dataset.last ? " · 上次成功 " + status.dataset.last : " · 暂无可用数据");
        status.classList.add("warning-text");
        if (id === "worker" && !status.dataset.last) {
            badge($("#ws-running"), "状态未知", "warning");
            $("#callback-state").textContent = "无法读取回调调度状态";
        }
    } finally {
        clearTimeout(timer);
    }
}
function refreshSummary() {
    load("worker", "worker-status", worker);
    load("queue", "queue-depth", queue);
}
function refreshTrend() {
    load("trend", "trend?period=" + range, trend);
}
function refresh() {
    refreshSummary();
    refreshTrend();
}
for (const button of document.querySelectorAll("[data-range]")) {
    button.addEventListener("click", () => {
        if (range === button.dataset.range) return;
        range = button.dataset.range;
        for (const choice of document.querySelectorAll("[data-range]")) {
            choice.setAttribute("aria-pressed", String(button === choice));
        }
        chart = null;
        plot.hidden = table.hidden = true;
        $("#chart-hint").textContent = "";
        for (const key of series) $("#sum-" + key).textContent = "—";
        const status = $("#trend .snapshot");
        delete status.dataset.last;
        status.textContent = "正在读取趋势…";
        refreshTrend();
    });
}

let source;
let reconnect;
const streamBadge = $("#stream-state");
const feed = $("#activity-feed");
function stopStream(message) {
    clearTimeout(reconnect);
    source?.close();
    source = null;
    badge(streamBadge, message, "warning");
}

function startStream() {
    if (expired || document.hidden || source) return;
    if (!("EventSource" in window)) {
        badge(streamBadge, "浏览器不支持事件流", "warning");
        return;
    }
    clearTimeout(reconnect);
    badge(streamBadge, "正在连接", "pending");
    const stream = new EventSource("/admin/monitoring/sse");
    source = stream;
    stream.onopen = () => {
        if (stream !== source) return;
        badge(streamBadge, "已连接", "sent");
        feed.replaceChildren();
        $("#no-events").hidden = false;
        document.querySelectorAll(".live-totals b").forEach(el => { el.textContent = "0"; });
        refresh();
    };
    stream.onerror = () => {
        if (stream !== source) return;
        stopStream("连接中断，5 秒后重连");
        reconnect = setTimeout(startStream, 5000);
    };
    stream.addEventListener("send_event", event => {
        if (stream !== source) return;
        let record;
        try { record = JSON.parse(event.data); }
        catch { return; }
        const counter = document.getElementById("rt-" + record?.status);
        if (!counter?.dataset.label || !record.task_id || !Number.isFinite(Date.parse(record.timestamp))) return;
        counter.textContent = String(Number(counter.textContent) + 1);
        const item = document.createElement("a");
        item.className = "exception";
        item.href = "/admin/tasks?task_id=" + encodeURIComponent(record.task_id);
        const state = document.createElement("span");
        badge(state, counter.dataset.label, record.status);
        const content = document.createElement("div");
        const title = document.createElement("strong");
        title.className = "clip";
        title.textContent = record.subject;
        const note = document.createElement("small");
        note.className = "clip";
        note.textContent = [record.project,record.to,record.error].filter(Boolean).join(" · ");
        content.append(title, note);
        const time = document.createElement("time");
        time.textContent = MP.time(record.timestamp);
        item.append(state, content, time);
        feed.prepend(item);
        if (feed.childElementCount > 50) feed.lastElementChild.remove();
        $("#no-events").hidden = true;
    });
}
function resume() {
    refresh();
    startStream();
}
function pause() {
    for (const controller of requests.values()) controller.abort();
    requests.clear();
    stopStream("已暂停");
}
document.addEventListener("visibilitychange", () => document.hidden ? pause() : resume());
window.addEventListener("pagehide", pause);
window.addEventListener("pageshow", event => { if (event.persisted) resume(); });
window.addEventListener("online", resume);
window.addEventListener("offline", () => {
    stopStream("网络已断开");
    refresh();
});
$("#refresh").addEventListener("click", resume);
setInterval(refreshSummary, 10000);
setInterval(refreshTrend, 60000);
resume();
