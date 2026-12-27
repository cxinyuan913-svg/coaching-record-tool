// Google 行事曆同步狀態（收入統計頁下方）：模式、上次成功、失敗筆數、最近紀錄、立即同步
// 學生姓名等內容一律用 textContent 放進畫面，不用 innerHTML 拼字串

const SYNC_MODE_LABEL = { off: "關閉", dry_run: "試跑（不寫入）", live: "同步中", error: "設定錯誤" };
const SYNC_KIND_LABEL = { trigger: "課程變動", periodic: "定期", nightly: "每晚對帳", manual: "手動", adopt: "接手" };

function formatSyncTime(value) {
  if (!value) return "—";
  return value.replace("T", " ").slice(0, 16);
}

function syncEl(tag, text, className) {
  const el = document.createElement(tag);
  if (text !== undefined) el.textContent = text;
  if (className) el.className = className;
  return el;
}

async function loadCalendarSyncStatus() {
  const box = document.getElementById("calendar-sync-body");
  const runBtn = document.getElementById("calendar-sync-run");
  let data;
  try {
    data = await api.get("/api/calendar-sync/status");
  } catch (e) {
    box.textContent = `讀取同步狀態失敗：${e.message}`;
    return;
  }
  box.replaceChildren();

  const lines = [
    `模式：${SYNC_MODE_LABEL[data.mode] || data.mode}` + (data.calendar_label ? `（${data.calendar_label}）` : ""),
  ];
  if (data.config_error) lines.push(`設定錯誤：${data.config_error}`);
  if (data.mode !== "off" && data.mode !== "error") {
    lines.push(`背景同步：${data.worker_running ? "執行中" : "未啟動"}`);
    lines.push(`上次成功：${formatSyncTime(data.last_success_at)}`);
    lines.push(`已對應事件：${data.links_total} 筆，寫入失敗等待重試：${data.links_error} 筆`);
    if (data.paused_until) lines.push(`暫停到 ${formatSyncTime(data.paused_until)}：${data.pause_reason || ""}`);
  }
  lines.forEach((text) => box.appendChild(syncEl("div", text)));

  if (data.errors && data.errors.length) {
    box.appendChild(syncEl("div", "寫入失敗的課程：", "calendar-sync-subtitle"));
    const ul = syncEl("ul");
    data.errors.forEach((err) => {
      const when = err.date ? `${err.date} ${(err.start_time || "").slice(0, 5)}` : "（課程已刪除）";
      ul.appendChild(syncEl("li", `${when} ${err.student_name || ""}：${err.last_error || ""}（第 ${err.attempts} 次）`));
    });
    box.appendChild(ul);
  }

  if (data.runs && data.runs.length) {
    box.appendChild(syncEl("div", "最近紀錄：", "calendar-sync-subtitle"));
    const table = syncEl("table", undefined, "chart-table");
    const head = syncEl("tr");
    ["時間", "種類", "結果", "摘要"].forEach((h) => head.appendChild(syncEl("th", h)));
    table.appendChild(head);
    data.runs.forEach((run) => {
      const tr = syncEl("tr");
      tr.appendChild(syncEl("td", formatSyncTime(run.started_at)));
      const kind = (SYNC_KIND_LABEL[run.kind] || run.kind) + (run.deep ? "・深層" : "") + (run.mode === "dry_run" ? "・試跑" : "");
      tr.appendChild(syncEl("td", kind));
      tr.appendChild(syncEl("td", run.ok ? "成功" : "失敗"));
      tr.appendChild(syncEl("td", run.summary));
      table.appendChild(tr);
    });
    box.appendChild(table);
  }

  runBtn.style.display = data.worker_running ? "" : "none";
}

async function runCalendarSyncNow() {
  const btn = document.getElementById("calendar-sync-run");
  btn.disabled = true;
  try {
    await api.post("/api/calendar-sync/run");
    setTimeout(loadCalendarSyncStatus, 8000);
  } catch (e) {
    alert(`無法同步：${e.message}`);
  } finally {
    setTimeout(() => (btn.disabled = false), 8000);
  }
}

document.addEventListener("DOMContentLoaded", () => {
  loadCalendarSyncStatus();
  document.getElementById("calendar-sync-run").addEventListener("click", runCalendarSyncNow);
});
