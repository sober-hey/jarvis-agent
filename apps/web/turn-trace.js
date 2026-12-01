"use strict";
(() => {
  const list = document.querySelector("#turn-trace-list");
  const detail = document.querySelector("#turn-trace-detail");
  const notice = document.querySelector("#turn-trace-notice");
  const status = document.querySelector("#trace-status");
  const phaseSelect = document.querySelector("#trace-phase");
  const limitInput = document.querySelector("#trace-limit");
  const refreshButton = document.querySelector("#trace-refresh");

  const ROLE_LABELS = {system: "系统", user: "用户", assistant: "助手", reasoning: "推理"};

  function clear(element) {
    element.replaceChildren();
  }

  // Role-colored-by-markup: <mark> gets the browser's own highlight style
  // (no CSS file is added for this page), everything else is a plain
  // labeled paragraph -- enough to tell "who said what" apart at a glance,
  // which is the entire point of this page.
  function roleNode(role, text) {
    const paragraph = document.createElement("p");
    const label = document.createElement("strong");
    label.textContent = `[${ROLE_LABELS[role] || role || "?"}] `;
    paragraph.append(label);
    const body = document.createElement(role === "assistant" ? "mark" : "span");
    body.textContent = text;
    paragraph.append(body);
    return paragraph;
  }

  async function fetchJSON(url) {
    const response = await fetch(url, {cache: "no-store"});
    if (!response.ok) {
      let message = `HTTP ${response.status}`;
      try {
        const body = await response.json();
        if (body && body.error) message = body.error;
      } catch (_) {
        // Ignore a non-JSON error body; the HTTP status is informative enough.
      }
      throw new Error(message);
    }
    return response.json();
  }

  function listQuery() {
    const params = new URLSearchParams();
    if (phaseSelect.value) params.set("phase", phaseSelect.value);
    if (limitInput.value) params.set("limit", limitInput.value);
    const query = params.toString();
    return query ? `/api/turn-trace?${query}` : "/api/turn-trace";
  }

  function renderList(traces) {
    clear(list);
    if (!traces.length) {
      list.textContent = "暂无记录。";
      return;
    }
    for (const item of traces) {
      const article = document.createElement("article");
      const button = document.createElement("button");
      button.type = "button";
      const state = item.result_state || item.model_request_state || "unknown";
      const elapsed = item.elapsed_ms != null ? `${item.elapsed_ms}ms` : "-";
      button.textContent =
        `${item.ts || ""} · ${item.phase || "?"} · ${item.model || item.requested_model || "?"} ` +
        `· ${state} · ${elapsed}`;
      button.addEventListener("click", () => loadDetail(item.attempt_id));
      const preview = document.createElement("p");
      preview.textContent = item.preview || "";
      article.append(button, preview);
      list.append(article);
    }
  }

  function renderEntry(entry) {
    const section = document.createElement("article");
    const title = document.createElement("h3");
    title.textContent =
      `${entry.phase || "?"} · ${entry.ts || ""} · ` +
      `${entry.model_request_state || entry.result_state || "?"}`;
    section.append(title);

    const meta = document.createElement("p");
    const elapsed =
      entry.timings_ms && typeof entry.timings_ms.total === "number"
        ? `${entry.timings_ms.total}ms`
        : "-";
    const usage = entry.usage ? JSON.stringify(entry.usage) : "-";
    meta.textContent =
      `模型: ${entry.model || entry.requested_model || "?"} · 用时: ${elapsed} · token: ${usage}`;
    section.append(meta);

    const messagesHeading = document.createElement("h4");
    messagesHeading.textContent = "模型实际看到的 messages";
    section.append(messagesHeading);
    for (const message of entry.messages || []) {
      section.append(roleNode(message.role, message.content || ""));
    }

    if (entry.reasoning_text) {
      const reasoningHeading = document.createElement("h4");
      reasoningHeading.textContent = "推理内容";
      section.append(reasoningHeading);
      section.append(roleNode("reasoning", entry.reasoning_text));
    }

    const replyHeading = document.createElement("h4");
    replyHeading.textContent = "返回";
    section.append(replyHeading);
    section.append(roleNode("assistant", entry.response_text || ""));
    return section;
  }

  async function loadDetail(attemptId) {
    detail.hidden = false;
    clear(detail);
    detail.textContent = "加载中…";
    try {
      const data = await fetchJSON(`/api/turn-trace/${encodeURIComponent(attemptId)}`);
      clear(detail);
      const heading = document.createElement("h2");
      heading.textContent = `attempt_id: ${data.attempt_id}`;
      detail.append(heading);
      for (const entry of data.entries) {
        detail.append(renderEntry(entry));
      }
    } catch (error) {
      clear(detail);
      detail.textContent = `加载详情失败：${error.message}`;
    }
  }

  async function loadList() {
    status.textContent = "正在加载…";
    try {
      const data = await fetchJSON(listQuery());
      status.textContent = `共 ${data.traces.length} 条`;
      renderList(data.traces);
      notice.textContent = "";
    } catch (error) {
      status.textContent = "加载失败";
      notice.textContent = error.message;
    }
  }

  refreshButton.addEventListener("click", loadList);
  phaseSelect.addEventListener("change", loadList);
  limitInput.addEventListener("change", loadList);
  loadList();
})();
