const bridge = window.AstrBotPluginView || window.AstrBotPluginPage;

const el = (id) => document.getElementById(id);
const ui = {
  refresh: el("refresh"),
  search: el("search"),
  error: el("error"),
  notice: el("notice"),
  table: el("table"),
  rows: el("rows"),
  empty: el("empty"),
  statCount: el("statCount"),
  statPending: el("statPending"),
  stamp: el("stamp"),
};

const AUTO_REFRESH_MS = 30000;

let sessions = [];
let inFlight = false;
let noticeTimer = null;

function showError(message) {
  ui.error.hidden = false;
  ui.error.textContent = message;
}

function clearError() {
  ui.error.hidden = true;
  ui.error.textContent = "";
}

function showNotice(message, ms = 6000) {
  if (!ui.notice) return;
  ui.notice.hidden = false;
  ui.notice.textContent = message;
  if (noticeTimer) clearTimeout(noticeTimer);
  noticeTimer = setTimeout(() => {
    ui.notice.hidden = true;
  }, ms);
}

function relativeTime(seconds) {
  if (!seconds) return "—";
  const diff = Date.now() / 1000 - seconds;
  if (diff < 60) return "刚刚";
  if (diff < 3600) return `${Math.floor(diff / 60)} 分钟前`;
  if (diff < 86400) return `${Math.floor(diff / 3600)} 小时前`;
  return `${Math.floor(diff / 86400)} 天前`;
}

function badge(text, variant) {
  const span = document.createElement("span");
  span.className = variant ? `badge badge--${variant}` : "badge";
  span.textContent = text;
  return span;
}

function matches(row, query) {
  if (!query) return true;
  const haystack = [row.title, row.username, row.session_id, row.provider_id, row.model]
    .filter(Boolean)
    .join(" ")
    .toLowerCase();
  return haystack.includes(query);
}

function renderRows() {
  const query = ui.search.value.trim().toLowerCase();
  const visible = sessions.filter((row) => matches(row, query));

  ui.rows.replaceChildren();

  for (const row of visible) {
    const tr = document.createElement("tr");

    const session = document.createElement("td");
    const who = document.createElement("div");
    who.textContent = row.title || row.username || "(未知会话)";
    if (row.title) who.style.fontWeight = "500";
    const sid = document.createElement("div");
    sid.className = "sid muted";
    sid.style.wordBreak = "break-all";
    sid.textContent = [row.username, row.session_id].filter(Boolean).join(" · ");
    session.append(who, sid);

    const provider = document.createElement("td");
    const pid = document.createElement("div");
    pid.className = "sid";
    pid.textContent = row.provider_id || "—";
    provider.append(pid);
    if (!row.provider_available) {
      const dead = badge("已删除", "dead");
      dead.style.marginTop = "4px";
      provider.append(dead);
    }

    const modelCell = document.createElement("td");
    const model = document.createElement("div");
    model.className = "sid";
    model.textContent = row.effective_model || row.model || "（默认模型）";
    modelCell.append(model);

    const when = document.createElement("td");
    const relative = document.createElement("div");
    relative.className = "when";
    relative.textContent = relativeTime(row.updated_at);
    const absolute = document.createElement("div");
    absolute.className = "muted";
    absolute.style.fontSize = "12px";
    absolute.textContent = row.updated_at_text || "";
    when.append(relative, absolute);

    const status = document.createElement("td");
    status.append(row.pending ? badge("待确认", "warn") : badge("已记录"));

    tr.append(session, provider, modelCell, when, status);
    ui.rows.append(tr);
  }

  ui.table.hidden = visible.length === 0;
  ui.empty.hidden = visible.length !== 0;
  if (visible.length === 0) {
    ui.empty.textContent = sessions.length
      ? "没有匹配的会话。"
      : "还没有任何会话基准。在 WebChat 里发一条消息就会被记录。";
  }
}

async function load(options = {}) {
  if (!bridge) {
    showError("找不到插件视图 SDK，请在 AstrBot 面板的插件页面中打开这个视图。");
    return;
  }
  if (inFlight) return;
  inFlight = true;
  ui.refresh.disabled = true;
  clearError();
  try {
    const params = options.prune ? { prune: 1 } : undefined;
    const response = await bridge.apiGet("baselines", params);
    const payload =
      response && !Array.isArray(response.sessions) && response.data
        ? response.data
        : response;
    sessions = Array.isArray(payload?.sessions) ? payload.sessions : [];
    ui.statCount.textContent = String(payload?.count ?? sessions.length);
    ui.statPending.textContent = String(payload?.pending_count ?? 0);
    const pruned = Number(payload?.pruned ?? 0);
    const expired = Number(payload?.expired ?? 0);
    const cleaned = pruned + expired;
    if (cleaned > 0) {
      const parts = [];
      if (expired > 0) parts.push(`${expired} 条超过保留期`);
      if (pruned > 0) parts.push(`${pruned} 条会话已删除`);
      showNotice(`已清理 ${cleaned} 条失效记录（${parts.join("、")}）`);
    }
    ui.stamp.textContent = `更新于 ${new Date().toLocaleTimeString("zh-CN")} · 每 30 秒自动刷新`;
    renderRows();
  } catch (err) {
    showError(`读取失败：${err?.message || err}`);
  } finally {
    inFlight = false;
    ui.refresh.disabled = false;
  }
}

// 手动刷新：顺带核对会话是否还在，不在的记录直接清掉
ui.refresh.addEventListener("click", () => load({ prune: true }));
ui.search.addEventListener("input", renderRows);

// 定时刷新只读列表，不触发清理
setInterval(() => {
  if (!document.hidden) load();
}, AUTO_REFRESH_MS);

document.addEventListener("visibilitychange", () => {
  if (!document.hidden) load();
});

(async function boot() {
  if (bridge) {
    try {
      await bridge.ready?.();
    } catch (err) {
      console.warn("plugin view bridge not ready", err);
    }
  }
  await load();
})();