(() => {
  "use strict";

  const API = "/api/v1";
  const STATUS_LABELS = {
    collecting: "补充材料中",
    awaiting_confirmation: "待买家确认",
    pending_review: "待客服审核",
    approved: "已批准",
    rejected: "已驳回",
    escalated: "已转人工",
  };
  const STATUS_HINTS = {
    collecting: "继续补充缺失材料，或切换售后诉求。",
    awaiting_confirmation: "请买家核对草稿并确认，确认后进入客服审核。",
    pending_review: "等待客服按当前 revision 审核。",
    approved: "审批通过，内部工单已创建。",
    rejected: "客服已驳回，申请结束。",
    escalated: "已转人工处理，申请结束。",
  };
  const SKILL_LABELS = {
    return: "无理由退货",
    exchange: "故障换货",
  };
  const FIELD_LABELS = {
    sealed_state: "商品状态",
    return_reason: "退货原因",
    fault_description: "故障描述",
    evidence_id: "凭证编号",
  };
  const OPEN_STATUSES = new Set(["collecting", "awaiting_confirmation", "pending_review"]);

  const $ = (id) => document.getElementById(id);
  const els = {
    buyerToken: $("buyer-token"),
    reviewerToken: $("reviewer-token"),
    refreshBtn: $("refresh-btn"),
    globalMessage: $("global-message"),
    healthChip: $("health-chip"),
    orderDetail: $("order-detail"),
    orderGrid: $("order-grid"),
    orderCount: $("order-count"),
    chatContext: $("chat-context"),
    turnStatus: $("turn-status"),
    messageList: $("message-list"),
    messageInput: $("message-input"),
    sendBtn: $("send-btn"),
    stopBtn: $("stop-btn"),
    evidencePanel: $("evidence-panel"),
    evidenceFile: $("evidence-file"),
    uploadBtn: $("upload-btn"),
    evidenceResult: $("evidence-result"),
    stateBadge: $("state-badge"),
    stateContent: $("state-content"),
    confirmBtn: $("confirm-btn"),
    confirmHint: $("confirm-hint"),
    clearTraceBtn: $("clear-trace-btn"),
    traceList: $("trace-list"),
    refreshQueueBtn: $("refresh-queue-btn"),
    reviewList: $("review-list"),
  };

  const state = {
    orders: [],
    currentApplication: null,
    messages: [],
    reviewQueue: [],
    streaming: false,
    controller: null,
    liveBubble: null,
    liveTextStarted: false,
    lastTurnError: null,
    lastTurnCompleted: false,
  };

  class ApiError extends Error {
    constructor(status, payload, headers) {
      const message =
        payload && typeof payload === "object" && payload.message
          ? payload.message
          : `请求失败 (${status})`;
      super(message);
      this.name = "ApiError";
      this.status = status;
      this.payload = payload;
      this.headers = headers;
    }
  }

  function el(tag, className = "", text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function buyerToken() {
    return els.buyerToken.value.trim();
  }

  function reviewerToken() {
    return els.reviewerToken.value.trim();
  }

  function statusLabel(status) {
    return STATUS_LABELS[status] || status || "未知";
  }

  function skillLabel(skill) {
    return skill ? SKILL_LABELS[skill] || skill : "未选择";
  }

  function fieldLabel(name) {
    return FIELD_LABELS[name] || name;
  }

  function timeText(iso) {
    if (!iso) return "";
    const value = new Date(iso);
    if (Number.isNaN(value.getTime())) return "";
    return value.toLocaleTimeString("zh-CN", {
      hour: "2-digit",
      minute: "2-digit",
    });
  }

  function readableSize(bytes) {
    if (!Number.isFinite(bytes)) return "";
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
    return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
  }

  function randomKey(prefix) {
    const random =
      globalThis.crypto && typeof globalThis.crypto.randomUUID === "function"
        ? globalThis.crypto.randomUUID()
        : `${Date.now()}-${Math.random().toString(16).slice(2)}`;
    return `${prefix}-${random}`;
  }

  async function request(path, options = {}) {
    const { token, headers: extraHeaders, json, body, method = "GET" } = options;
    const headers = { ...(extraHeaders || {}) };
    if (token) headers.Authorization = `Bearer ${token}`;
    let payload = body;
    if (json !== undefined) {
      headers["Content-Type"] = "application/json";
      payload = JSON.stringify(json);
    }
    let response;
    try {
      response = await fetch(`${API}${path}`, {
        method,
        headers,
        body: payload,
      });
    } catch {
      throw new ApiError(0, { message: "无法连接服务，请确认 uvicorn 正在运行。" }, new Headers());
    }
    const contentType = response.headers.get("content-type") || "";
    let data = null;
    if (contentType.includes("application/json")) {
      data = await response.json();
    } else {
      data = await response.text();
    }
    if (!response.ok) throw new ApiError(response.status, data, response.headers);
    return { data, headers: response.headers };
  }

  function formatError(error) {
    if (error instanceof ApiError) {
      const payload = error.payload && typeof error.payload === "object" ? error.payload : {};
      let text = error.message;
      if (payload.code) text += ` [${payload.code}]`;
      if (payload.retry_after_seconds) text += ` · 约 ${payload.retry_after_seconds} 秒后可重试`;
      return text;
    }
    return error && error.message ? error.message : String(error);
  }

  let toastTimer = null;
  function toast(message, kind = "info") {
    els.globalMessage.textContent = message;
    els.globalMessage.className = `toast ${kind}`;
    window.clearTimeout(toastTimer);
    toastTimer = window.setTimeout(() => {
      els.globalMessage.classList.add("hidden");
    }, 7000);
  }

  function setTurnStatus(text, kind = "subtle") {
    const classes = {
      subtle: "pill subtle",
      thinking: "pill",
      ok: "pill status-approved",
      error: "pill status-rejected",
      queue: "pill status-pending_review",
      retry: "pill status-collecting",
    };
    els.turnStatus.className = classes[kind] || classes.subtle;
    els.turnStatus.textContent = text;
  }

  function resetTrace() {
    els.traceList.replaceChildren();
    els.traceList.append(
      el("div", "trace-empty", "发送消息后，这里会显示 Agent 的流式处理轨迹。"),
    );
  }

  function addTrace(message, kind = "") {
    const placeholder = els.traceList.querySelector(".trace-empty");
    if (placeholder) placeholder.remove();
    const item = el("div", `trace-item ${kind}`.trim());
    const time = el(
      "span",
      "trace-time",
      new Date().toLocaleTimeString("zh-CN", { hour12: false }),
    );
    item.append(time, el("span", "", message));
    els.traceList.append(item);
    while (els.traceList.children.length > 200) {
      els.traceList.firstElementChild.remove();
    }
    els.traceList.scrollTop = els.traceList.scrollHeight;
  }

  async function refreshHealth() {
    try {
      const { data } = await request("/health");
      els.healthChip.textContent =
        `${data.database} · 模型 ${data.model_in_flight}/${data.model_max_concurrency}` +
        ` · 排队 ${data.model_queued}/${data.model_max_queue}`;
      els.healthChip.classList.remove("offline");
    } catch {
      els.healthChip.textContent = "服务不可用";
      els.healthChip.classList.add("offline");
    }
  }

  function appendMeta(list, label, value) {
    list.append(el("dt", "", label), el("dd", "", value));
  }

  function renderOrders() {
    els.orderCount.textContent = `${state.orders.length} 个订单`;
    els.orderGrid.replaceChildren();
    if (!state.orders.length) {
      els.orderGrid.append(
        el("div", "review-empty", "当前账号没有可查询的订单。请检查买家 Token 后刷新。"),
      );
      return;
    }
    for (const order of state.orders) {
      els.orderGrid.append(buildOrderCard(order));
    }
  }

  function buildOrderCard(order) {
    const card = el("article", "order-card");
    if (
      state.currentApplication &&
      state.currentApplication.order.order_id === order.order_id
    ) {
      card.classList.add("selected");
    }
    card.append(el("h3", "order-name", order.item_name));

    const meta = el("dl", "order-meta");
    appendMeta(meta, "订单号", order.order_id);
    appendMeta(meta, "品类", order.category);
    appendMeta(meta, "下单", order.ordered_at);
    appendMeta(meta, "签收", order.delivered_at);
    if (order.open_application) {
      appendMeta(
        meta,
        "在办",
        `${statusLabel(order.open_application.status)} · ${order.open_application.id}`,
      );
    }
    card.append(meta);

    const actions = el("div", "order-actions");
    const lookupBtn = el("button", "btn secondary", "查单");
    lookupBtn.type = "button";
    lookupBtn.addEventListener("click", () => {
      lookupOrder(order.order_id);
    });
    const actionBtn = el(
      "button",
      "btn primary",
      order.open_application ? "继续办理" : "发起售后",
    );
    actionBtn.type = "button";
    actionBtn.addEventListener("click", () => {
      openOrderApplication(order, actionBtn);
    });
    actions.append(lookupBtn, actionBtn);
    card.append(actions);
    return card;
  }

  async function loadOrders() {
    const token = buyerToken();
    if (!token) {
      state.orders = [];
      renderOrders();
      toast("请输入买家 Token", "error");
      return;
    }
    try {
      const { data } = await request("/orders", { token });
      state.orders = data;
      renderOrders();
    } catch (error) {
      state.orders = [];
      renderOrders();
      toast(formatError(error), "error");
    }
  }

  async function lookupOrder(orderId) {
    if (!buyerToken()) {
      toast("请输入买家 Token", "error");
      return;
    }
    try {
      const { data } = await request(`/orders/${encodeURIComponent(orderId)}`, {
        token: buyerToken(),
      });
      const detail = els.orderDetail;
      detail.replaceChildren();
      detail.append(
        el("strong", "", `${data.item_name} · ${data.order_id}`),
        el(
          "div",
          "",
          `${data.category} · 下单 ${data.ordered_at} · 签收 ${data.delivered_at}`,
        ),
      );
      const line = el("div", "");
      line.textContent = data.open_application
        ? `在办申请 ${data.open_application.id} · ${statusLabel(data.open_application.status)}`
        : "当前没有在办申请";
      detail.append(line);
      const tags = el("div", "tag-row");
      tags.append(el("span", "tag teal", "订单直查 · 未调用模型"));
      detail.append(tags);
      detail.classList.remove("hidden");
      addTrace(`订单卡片直查 ${data.order_id}（不占模型队列）`, "tool");
    } catch (error) {
      toast(formatError(error), "error");
    }
  }

  async function openOrderApplication(order, button) {
    if (order.open_application) {
      await selectApplication(order.open_application.id);
      return;
    }
    if (!buyerToken()) {
      toast("请输入买家 Token", "error");
      return;
    }
    button.disabled = true;
    try {
      const { data } = await request("/applications", {
        method: "POST",
        token: buyerToken(),
        headers: { "Idempotency-Key": randomKey("create") },
        json: { order_id: order.order_id },
      });
      await selectApplication(data.id);
      await refreshHealth();
    } catch (error) {
      toast(formatError(error), "error");
    } finally {
      button.disabled = false;
    }
  }

  function updateChatContext() {
    const app = state.currentApplication;
    if (!app) {
      els.chatContext.textContent = "先选择一张订单卡片发起或继续售后。";
      return;
    }
    els.chatContext.textContent =
      `${app.order.item_name} · ${app.order.order_id} · ` +
      `${statusLabel(app.status)} · revision ${app.revision}`;
  }

  function updateComposerState() {
    const app = state.currentApplication;
    const open = Boolean(app && OPEN_STATUSES.has(app.status));
    els.messageInput.disabled = !open || state.streaming;
    els.sendBtn.disabled = !open || state.streaming;
    els.stopBtn.classList.toggle("hidden", !state.streaming);
    els.confirmBtn.classList.toggle(
      "hidden",
      !(app && app.status === "awaiting_confirmation" && app.draft),
    );
    els.confirmBtn.disabled = state.streaming;
    els.confirmHint.textContent = app
      ? app.status === "awaiting_confirmation"
        ? `当前 revision ${app.revision} · 确认后进入客服审核`
        : statusLabel(app.status)
      : "";
  }

  function appendStateBlock(title, child) {
    const block = el("div", "state-block");
    block.append(el("div", "state-block-title", title), child);
    els.stateContent.append(block);
  }

  function kvList(entries) {
    const list = el("dl", "kv");
    for (const [label, value] of entries) {
      list.append(el("dt", "", label), el("dd", "", value));
    }
    return list;
  }

  function renderState() {
    const app = state.currentApplication;
    if (!app) {
      els.stateBadge.textContent = "未选择";
      els.stateBadge.className = "pill";
      els.stateContent.className = "state-content empty";
      els.stateContent.textContent = "选择订单后显示申请详情。";
      els.confirmBtn.classList.add("hidden");
      els.confirmHint.textContent = "";
      updateComposerState();
      return;
    }
    els.stateBadge.textContent = statusLabel(app.status);
    els.stateBadge.className = `pill status-${app.status}`;
    els.stateContent.className = "state-content";
    els.stateContent.replaceChildren();

    const hint = el(
      "div",
      "state-line muted",
      STATUS_HINTS[app.status] || `当前状态：${app.status}`,
    );
    els.stateContent.append(hint);

    appendStateBlock(
      "订单",
      kvList([
        ["商品", app.order.item_name],
        ["订单号", app.order.order_id],
        ["品类", app.order.category],
        ["签收", app.order.delivered_at],
      ]),
    );
    appendStateBlock(
      "诉求与版本",
      kvList([
        ["售后类型", skillLabel(app.active_skill)],
        ["当前修订", String(app.revision)],
        ["买家确认", app.confirmed_revision == null ? "未确认" : String(app.confirmed_revision)],
        ["客服审核", app.reviewed_revision == null ? "未审核" : String(app.reviewed_revision)],
      ]),
    );

    const fieldEntries = Object.entries(app.fields || {});
    if (fieldEntries.length) {
      const fieldList = el("dl", "kv");
      for (const [name, value] of fieldEntries) {
        appendMeta(fieldList, fieldLabel(name), String(value));
      }
      appendStateBlock("已收集字段", fieldList);
    } else {
      appendStateBlock("已收集字段", el("div", "state-line muted", "尚未收集字段。"));
    }

    if (app.missing_fields.length) {
      const tags = el("div", "tag-row");
      for (const name of app.missing_fields) {
        tags.append(el("span", "tag warn", `待补 · ${fieldLabel(name)}`));
      }
      appendStateBlock("缺失材料", tags);
    } else {
      appendStateBlock("缺失材料", el("div", "state-line muted", "无缺失材料。"));
    }

    if (app.risk_flags.length) {
      const tags = el("div", "tag-row");
      for (const flag of app.risk_flags) {
        tags.append(el("span", "tag danger", flag));
      }
      appendStateBlock("风险标记", tags);
    } else {
      appendStateBlock("风险标记", el("div", "state-line muted", "未命中风险标记。"));
    }

    if (app.policy_sources && app.policy_sources.length) {
      const list = el("div", "state-block");
      for (const policy of app.policy_sources) {
        const label = policy.source || policy.id || "条款";
        const window = policy.window_days ? ` · 时限 ${policy.window_days} 天` : "";
        list.append(el("div", "state-line muted", `${label}${window}`));
      }
      appendStateBlock("适用条款", list);
    }

    if (app.evidence && app.evidence.length) {
      const evidence = el("div", "state-block");
      for (const item of app.evidence) {
        evidence.append(
          el(
            "div",
            "state-line",
            `${item.evidence_id} · ${item.filename} · ${readableSize(item.size)}`,
          ),
        );
      }
      appendStateBlock("凭证", evidence);
    }

    if (app.ticket_id) {
      appendStateBlock("内部工单", el("div", "state-line", app.ticket_id));
    }

    updateComposerState();
  }

  function scrollMessages() {
    els.messageList.scrollTop = els.messageList.scrollHeight;
  }

  function appendMessage(role, content, createdAt = null, live = false) {
    const placeholder = els.messageList.querySelector(".empty-message");
    if (placeholder) placeholder.remove();
    const wrapper = el("div", `message ${role}`);
    const bubble = el("div", "message-bubble", content);
    if (live) bubble.classList.add("streaming");
    wrapper.append(
      el("span", "message-role", role === "user" ? "买家" : "Agent"),
      bubble,
    );
    if (createdAt) wrapper.append(el("span", "message-time", timeText(createdAt)));
    els.messageList.append(wrapper);
    scrollMessages();
    return bubble;
  }

  function renderMessages() {
    state.liveBubble = null;
    els.messageList.replaceChildren();
    if (!state.currentApplication) {
      els.messageList.append(
        el(
          "div",
          "empty-message",
          "选择订单后，发送第一条消息。\nAgent 会按需加载 Skill 和条款，再把可确认的草稿交给买家。",
        ),
      );
      return;
    }
    if (!state.messages.length) {
      els.messageList.append(
        el(
          "div",
          "empty-message",
          "还没有对话。\n试试：我想无理由退货，耳机还没拆封，买错了。",
        ),
      );
      return;
    }
    for (const message of state.messages) {
      appendMessage(message.role, message.content, message.created_at);
    }
  }

  async function loadMessages(applicationId) {
    try {
      const { data } = await request(
        `/applications/${encodeURIComponent(applicationId)}/messages`,
        { token: buyerToken() },
      );
      state.messages = data;
      renderMessages();
    } catch (error) {
      state.messages = [];
      renderMessages();
      toast(formatError(error), "error");
    }
  }

  async function refreshCurrentApplication() {
    const current = state.currentApplication;
    if (!current) return;
    try {
      const { data } = await request(
        `/applications/${encodeURIComponent(current.id)}`,
        { token: buyerToken() },
      );
      state.currentApplication = data;
      renderState();
      renderOrders();
      updateChatContext();
      renderEvidencePanel();
      await loadMessages(data.id);
    } catch (error) {
      toast(formatError(error), "error");
    }
  }

  function renderEvidencePanel() {
    const app = state.currentApplication;
    const show = Boolean(
      app && app.active_skill === "exchange" && OPEN_STATUSES.has(app.status),
    );
    els.evidencePanel.classList.toggle("hidden", !show);
    if (!show) {
      els.evidenceFile.value = "";
      els.evidenceResult.textContent = "";
    }
  }

  async function selectApplication(applicationId) {
    if (state.streaming) {
      toast("当前对话仍在生成，请先停止或等待完成。", "info");
      return;
    }
    if (!buyerToken()) {
      toast("请输入买家 Token", "error");
      return;
    }
    if (state.controller) state.controller.abort();
    try {
      const { data } = await request(
        `/applications/${encodeURIComponent(applicationId)}`,
        { token: buyerToken() },
      );
      state.currentApplication = data;
      state.messages = [];
      state.lastTurnError = null;
      state.lastTurnCompleted = false;
      els.orderDetail.classList.add("hidden");
      resetTrace();
      setTurnStatus("空闲");
      renderOrders();
      renderState();
      renderMessages();
      renderEvidencePanel();
      updateChatContext();
      await loadMessages(data.id);
      els.messageInput.focus();
    } catch (error) {
      toast(formatError(error), "error");
    }
  }

  function appendDelta(text) {
    if (!text) return;
    if (!state.liveBubble) {
      state.liveBubble = appendMessage("assistant", "", null, true);
      state.liveTextStarted = false;
    }
    if (!state.liveTextStarted) {
      state.liveBubble.textContent = "";
      state.liveTextStarted = true;
    }
    state.liveBubble.textContent += text;
    scrollMessages();
  }

  function handleSseEvent(name, data) {
    switch (name) {
      case "turn.started":
        setTurnStatus("处理中", "thinking");
        addTrace(`回合开始 ${data.turn_id}`, "");
        break;
      case "turn.status":
        if (data.stage === "queued") {
          setTurnStatus(`排队中 · 第 ${data.queue_position} 位`, "queue");
          addTrace(
            `模型并发已满：排队第 ${data.queue_position} 位（并发上限 ${data.max_concurrent}）`,
            "queue",
          );
        } else if (data.stage === "rate_limit_waiting") {
          const waitMs = Number(data.wait_ms || 0);
          setTurnStatus(`等待配额 · ${Math.max(1, Math.ceil(waitMs / 1000))}s`, "queue");
          addTrace(`用户级令牌桶柔性等待 ${waitMs} ms 后继续`, "queue");
        } else if (data.stage === "loading_context") {
          setTurnStatus("加载上下文", "thinking");
          addTrace("加载 Skill 与最新申请快照", "");
        } else if (data.stage === "calling_model") {
          setTurnStatus("等待模型", "thinking");
          addTrace("调用 Codex / DeepSeek", "");
        } else if (data.stage === "validating") {
          setTurnStatus("校验提案", "thinking");
          addTrace("校验 AgentTurnProposal", "");
        } else if (data.stage === "committing") {
          setTurnStatus("提交状态", "thinking");
          addTrace("提交状态机事务", "");
        }
        break;
      case "tool.started":
        setTurnStatus(`工具 ${data.name}`, "thinking");
        addTrace(`工具开始：${data.name}`, "tool");
        break;
      case "tool.completed":
        addTrace(`工具完成：${data.name}（${data.status}）`, "tool");
        break;
      case "turn.retrying":
        setTurnStatus(`重试 ${data.attempt}/${data.max_retries}`, "retry");
        addTrace(
          `模型重试：${data.reason} · 第 ${data.attempt}/${data.max_retries} 次 · ` +
            `等待 ${data.delay_ms ?? 0} ms`,
          "retry",
        );
        break;
      case "application.updated":
        if (data.application) {
          state.currentApplication = data.application;
        }
        renderState();
        renderOrders();
        updateChatContext();
        renderEvidencePanel();
        addTrace(
          `状态已提交：revision ${data.revision} · ${statusLabel(data.status)}`,
          "",
        );
        break;
      case "message.delta":
        appendDelta(data.text || "");
        break;
      case "turn.completed":
        state.lastTurnCompleted = true;
        setTurnStatus("完成", "ok");
        addTrace(
          `回合完成：revision ${data.revision} · ${statusLabel(data.status)}`,
          "tool",
        );
        break;
      case "turn.error":
        state.lastTurnError = data;
        setTurnStatus("失败", "error");
        addTrace(`回合失败：${data.code} · ${data.message}`, "error");
        toast(data.message || "对话失败", "error");
        break;
      default:
        addTrace(`事件 ${name}`, "");
    }
  }

  async function responseError(response) {
    const contentType = response.headers.get("content-type") || "";
    let payload = "";
    if (contentType.includes("application/json")) {
      payload = await response.json();
    } else {
      payload = await response.text();
    }
    return new ApiError(response.status, payload, response.headers);
  }

  async function readEventStream(response) {
    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    let eventName = null;
    let dataLines = [];

    function dispatch() {
      if (!eventName || !dataLines.length) {
        eventName = null;
        dataLines = [];
        return;
      }
      let payload = {};
      const raw = dataLines.join("\n");
      if (raw) {
        try {
          payload = JSON.parse(raw);
        } catch {
          payload = { raw };
        }
      }
      const name = eventName;
      eventName = null;
      dataLines = [];
      handleSseEvent(name, payload);
    }

    function handleLine(rawLine) {
      const line = rawLine.endsWith("\r") ? rawLine.slice(0, -1) : rawLine;
      if (line === "") {
        dispatch();
        return;
      }
      if (line.startsWith("event:")) {
        eventName = line.slice(6).trim();
      } else if (line.startsWith("data:")) {
        dataLines.push(line.slice(5).trimStart());
      }
    }

    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      let index = buffer.indexOf("\n");
      while (index >= 0) {
        const line = buffer.slice(0, index);
        buffer = buffer.slice(index + 1);
        handleLine(line);
        index = buffer.indexOf("\n");
      }
    }
    buffer += decoder.decode();
    if (buffer) {
      let index = buffer.indexOf("\n");
      while (index >= 0) {
        handleLine(buffer.slice(0, index));
        buffer = buffer.slice(index + 1);
        index = buffer.indexOf("\n");
      }
      if (buffer) handleLine(buffer);
    }
    handleLine("");
  }

  async function sendMessage() {
    const app = state.currentApplication;
    const message = els.messageInput.value.trim();
    if (!app) {
      toast("请先选择订单并发起售后。", "error");
      return;
    }
    if (!OPEN_STATUSES.has(app.status)) {
      toast("申请已结束，不能继续对话。", "error");
      return;
    }
    if (!message || state.streaming) return;
    if (!buyerToken()) {
      toast("请输入买家 Token", "error");
      return;
    }

    state.streaming = true;
    state.lastTurnError = null;
    state.lastTurnCompleted = false;
    state.liveBubble = null;
    state.liveTextStarted = false;
    state.controller = new AbortController();
    els.messageInput.value = "";
    updateComposerState();
    setTurnStatus("处理中", "thinking");
    appendMessage("user", message, new Date().toISOString());
    let aborted = false;

    try {
      const response = await fetch(
        `${API}/applications/${encodeURIComponent(app.id)}/messages/stream`,
        {
          method: "POST",
          headers: {
            Authorization: `Bearer ${buyerToken()}`,
            "Content-Type": "application/json",
            Accept: "text/event-stream",
          },
          body: JSON.stringify({ message }),
          signal: state.controller.signal,
        },
      );
      if (!response.ok) throw await responseError(response);
      state.liveBubble = appendMessage("assistant", "…", null, true);
      state.liveTextStarted = false;
      await readEventStream(response);
    } catch (error) {
      if (error && error.name === "AbortError") {
        aborted = true;
        setTurnStatus("已停止", "subtle");
        addTrace("已停止本次生成", "");
        toast("已停止本次生成", "info");
      } else {
        addTrace(`请求失败：${formatError(error)}`, "error");
        toast(formatError(error), "error");
        setTurnStatus("失败", "error");
      }
    } finally {
      state.streaming = false;
      state.controller = null;
      state.liveBubble = null;
      updateComposerState();
      await refreshCurrentApplication();
      if (aborted) {
        setTurnStatus("已停止", "subtle");
      } else if (state.lastTurnError) {
        setTurnStatus("失败", "error");
      } else if (state.lastTurnCompleted) {
        setTurnStatus("完成", "ok");
      } else {
        setTurnStatus("连接中断", "error");
        addTrace("SSE 连接中断，已刷新持久化状态", "error");
      }
      await refreshHealth();
      els.messageInput.focus();
    }
  }

  async function confirmDraft() {
    const app = state.currentApplication;
    if (!app || app.status !== "awaiting_confirmation") return;
    els.confirmBtn.disabled = true;
    try {
      const { data } = await request(
        `/applications/${encodeURIComponent(app.id)}/confirm`,
        {
          method: "POST",
          token: buyerToken(),
          headers: { "Idempotency-Key": randomKey("confirm") },
          json: { revision: app.revision },
        },
      );
      state.currentApplication = data;
      renderState();
      renderOrders();
      updateChatContext();
      toast(`已确认 revision ${app.revision}，进入客服审核。`, "success");
      setTurnStatus("待客服审核", "queue");
      await Promise.all([loadReviewQueue(), refreshHealth()]);
    } catch (error) {
      toast(formatError(error), "error");
      await refreshCurrentApplication();
      await loadOrders();
    } finally {
      updateComposerState();
      els.confirmBtn.disabled = false;
    }
  }

  async function uploadEvidence() {
    const app = state.currentApplication;
    if (!app) return;
    const file = els.evidenceFile.files && els.evidenceFile.files[0];
    if (!file) {
      toast("请选择故障视频文件。", "error");
      return;
    }
    els.uploadBtn.disabled = true;
    try {
      const form = new FormData();
      form.append("file", file);
      const { data } = await request(
        `/applications/${encodeURIComponent(app.id)}/evidence`,
        { method: "POST", token: buyerToken(), body: form },
      );
      const sentence = `已上传故障视频，凭证编号是 ${data.evidence_id}。`;
      const draft = els.messageInput.value.trim();
      els.messageInput.value = draft ? `${draft}\n${sentence}` : sentence;
      els.messageInput.focus();
      els.evidenceResult.textContent = `已上传并绑定凭证 ${data.evidence_id}。`;
      els.evidenceFile.value = "";
      addTrace(`上传凭证 ${data.evidence_id}`, "tool");
      toast(`凭证 ${data.evidence_id} 已上传，可直接发送给 Agent。`, "success");
      await refreshCurrentApplication();
    } catch (error) {
      toast(formatError(error), "error");
    } finally {
      els.uploadBtn.disabled = false;
    }
  }

  async function loadReviewQueue() {
    if (!reviewerToken()) {
      state.reviewQueue = [];
      renderReviewQueueError("请输入客服 Token");
      return;
    }
    try {
      const { data } = await request("/review/queue", { token: reviewerToken() });
      state.reviewQueue = data;
      renderReviewQueue();
    } catch (error) {
      state.reviewQueue = [];
      renderReviewQueueError(formatError(error));
    }
  }

  function renderReviewQueueError(message) {
    els.reviewList.replaceChildren(el("div", "review-empty", message));
  }

  function renderReviewQueue() {
    els.reviewList.replaceChildren();
    if (!state.reviewQueue.length) {
      els.reviewList.append(el("div", "review-empty", "当前没有待审核申请。"));
      return;
    }
    for (const app of state.reviewQueue) {
      els.reviewList.append(buildReviewCard(app));
    }
  }

  function buildReviewCard(app) {
    const card = el("article", "review-card");
    card.append(el("h3", "review-title", app.order.item_name));
    card.append(
      el(
        "div",
        "review-meta",
        `申请 ${app.id} · 订单 ${app.order.order_id} · 买家 ${app.user_id}`,
      ),
    );
    card.append(
      el(
        "div",
        "review-meta",
        `状态 ${statusLabel(app.status)} · 当前 revision ${app.revision}`,
      ),
    );
    const fields = Object.entries(app.fields || {});
    if (fields.length) {
      const fieldList = el("dl", "kv");
      for (const [name, value] of fields) {
        appendMeta(fieldList, fieldLabel(name), String(value));
      }
      card.append(fieldList);
    }
    if (app.risk_flags.length) {
      const tags = el("div", "tag-row");
      for (const flag of app.risk_flags) {
        tags.append(el("span", "tag danger", flag));
      }
      card.append(tags);
    }
    const note = el("textarea", "review-note");
    note.rows = 2;
    note.maxLength = 1000;
    note.placeholder = "审核备注（可选）";
    card.append(note);
    const actions = el("div", "review-actions");
    const approveBtn = el("button", "btn primary", "批准并建单");
    approveBtn.type = "button";
    const rejectBtn = el("button", "btn danger", "驳回");
    rejectBtn.type = "button";
    approveBtn.addEventListener("click", () => {
      submitReview(app, "approve", note.value, approveBtn, rejectBtn);
    });
    rejectBtn.addEventListener("click", () => {
      submitReview(app, "reject", note.value, approveBtn, rejectBtn);
    });
    actions.append(approveBtn, rejectBtn);
    card.append(actions);
    return card;
  }

  async function submitReview(app, decision, note, approveBtn, rejectBtn) {
    if (!reviewerToken()) {
      toast("请输入客服 Token", "error");
      return;
    }
    approveBtn.disabled = true;
    rejectBtn.disabled = true;
    try {
      const { data } = await request(
        `/applications/${encodeURIComponent(app.id)}/review`,
        {
          method: "POST",
          token: reviewerToken(),
          headers: { "Idempotency-Key": randomKey("review") },
          json: {
            revision: app.revision,
            decision,
            note: note.trim() || null,
          },
        },
      );
      const action = decision === "approve" ? "批准" : "驳回";
      const ticket = data.ticket ? `，工单 ${data.ticket.id}` : "";
      toast(`已${action}申请 ${app.id}${ticket}。`, "success");
      await Promise.all([loadReviewQueue(), loadOrders(), refreshHealth()]);
      if (state.currentApplication && state.currentApplication.id === app.id) {
        state.currentApplication = data.application;
        renderState();
        updateChatContext();
      }
    } catch (error) {
      toast(formatError(error), "error");
      await loadReviewQueue();
      await loadOrders();
    } finally {
      approveBtn.disabled = false;
      rejectBtn.disabled = false;
    }
  }

  function resetCurrentSelection() {
    if (state.controller) state.controller.abort();
    state.controller = null;
    state.streaming = false;
    state.currentApplication = null;
    state.messages = [];
    state.liveBubble = null;
    state.lastTurnError = null;
    state.lastTurnCompleted = false;
    els.orderDetail.classList.add("hidden");
    els.orderDetail.replaceChildren();
    els.evidenceResult.textContent = "";
    resetTrace();
    setTurnStatus("空闲");
    renderState();
    renderMessages();
    renderEvidencePanel();
    updateChatContext();
    renderOrders();
  }

  async function refreshAll() {
    if (state.streaming) {
      toast("当前对话仍在生成，请先停止或等待完成。", "info");
      return;
    }
    resetCurrentSelection();
    await Promise.all([loadOrders(), loadReviewQueue(), refreshHealth()]);
    const firstOpen = state.orders.find((order) => order.open_application);
    if (firstOpen) {
      await selectApplication(firstOpen.open_application.id);
    }
  }

  function init() {
    resetTrace();
    renderMessages();
    renderOrders();
    renderReviewQueue();
    els.refreshBtn.addEventListener("click", () => {
      refreshAll();
    });
    els.refreshQueueBtn.addEventListener("click", () => {
      loadReviewQueue();
    });
    els.sendBtn.addEventListener("click", () => {
      sendMessage();
    });
    els.stopBtn.addEventListener("click", () => {
      if (state.controller) state.controller.abort();
    });
    els.confirmBtn.addEventListener("click", () => {
      confirmDraft();
    });
    els.uploadBtn.addEventListener("click", () => {
      uploadEvidence();
    });
    els.clearTraceBtn.addEventListener("click", () => {
      resetTrace();
    });
    els.messageInput.addEventListener("keydown", (event) => {
      if ((event.metaKey || event.ctrlKey) && event.key === "Enter") {
        event.preventDefault();
        sendMessage();
      }
    });
    window.setInterval(refreshHealth, 10000);
    refreshAll();
  }

  document.addEventListener("DOMContentLoaded", init);
})();
