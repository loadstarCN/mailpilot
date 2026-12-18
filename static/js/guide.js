"use strict";

for (const pre of document.querySelectorAll(".guide pre")) {
    const button = document.createElement("button");
    button.className = "btn small";
    button.type = "button";
    button.textContent = "复制代码";
    button.addEventListener("click", () => MP.copy(pre.querySelector("code").textContent));
    pre.prepend(button);
}
for (const table of document.querySelectorAll(".guide table")) {
    const headers = Array.from(table.querySelectorAll("th"), th => th.textContent);
    for (const row of table.querySelectorAll("tbody tr")) {
        Array.from(row.cells).forEach((cell,index) => { cell.dataset.label = headers[index]; });
    }
}
const links = document.querySelectorAll(".guide-toc a");
function highlightSection() {
    for (const link of links) {
        if (link.hash === (location.hash || "#section-1")) link.setAttribute("aria-current","location");
        else link.removeAttribute("aria-current");
    }
}
highlightSection();
window.addEventListener("hashchange", highlightSection);
