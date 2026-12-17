function setupFeedback({ cards, openView, jump, animateIn, animated, connected, onToggleTheme, onShortcutsChange }) {
  const $ = (q, root = document) => root.querySelector(q);
  const $$ = (q, root = document) => Array.from(root.querySelectorAll(q));
  const day = document.body.dataset.day;
  const sample = document.body.dataset.sample === "1";
  const endpoint = "feedback";
  const storageKey = "qq-digest-votes-v1" + (sample ? "-sample" : "");
  const triageStorageKey = "qq-digest-triage-v3" + (sample ? "-sample" : "");
  const todosStorageKey = "qq-digest-todos-v3" + (sample ? "-sample" : "");
  const settingsStorageKey = "qq-digest-settings-v3" + (sample ? "-sample" : "");
  const byId = new Map(cards.map(card => [card.dataset.key, card]));

  let meta = { default_shortcuts: {}, default_curation: {}, triage_items: {}, ics_map: {} };
  try {
    const metaNode = $("#digest-meta");
    if (metaNode) meta = { ...meta, ...JSON.parse(metaNode.textContent || "{}") };
  } catch {}

  const FALLBACK_SHORTCUTS = {
    next_item: "j", prev_item: "k", open_search: "/", prev_day: "-", next_day: "=",
    prev_section: "[", next_section: "]",
    toggle_save: "s", toggle_like: "q", toggle_dislike: "w", open_comment: "e", confirm_notice: "a", dismiss_notice: "x",
    toggle_theme: "t", open_settings: ","
  };
  const previousKeys = { prev_day: "[", next_day: "]", toggle_like: "l", confirm_notice: "e" };

  function restoreShortcuts(stored = {}, defaults = FALLBACK_SHORTCUTS) {
    const restored = {}, used = new Set();
    const legacy = !["prev_section", "next_section", "toggle_dislike", "open_comment"].some(action => Object.hasOwn(stored, action));
    function assign(action, key) {
      if (!/^[\x21-\x7e]{1,20}$/.test(key) || used.has(key.toLowerCase())) return;
      restored[action] = key.length === 1 ? key.toLowerCase() : key;
      used.add(key.toLowerCase());
    }
    for (const [action, key] of Object.entries(defaults)) {
      const value = stored[action];
      if (typeof value !== "string") continue;
      if (legacy && value.toLowerCase() === (previousKeys[action] || key)) continue;
      assign(action, value);
    }
    for (const [action, key] of Object.entries(defaults)) {
      if (!restored[action]) assign(action, key);
    }
    for (const action of Object.keys(defaults)) {
      if (restored[action]) continue;
      const choices = (previousKeys[action] || "") + "abcdefghijklmnopqrstuvwxyz0123456789";
      assign(action, Array.from(choices).find(key => !used.has(key)));
    }
    return restored;
  }

  const FALLBACK_CURATION = {
    skip_self_participated: true,
    block_carpool_ads: true,
    custom_mute_keywords: []
  };
  const SHORTCUT_ORDER = [
    ["next_item", "下一条折子"],
    ["prev_item", "上一条折子"],
    ["open_search", "聚焦搜索框"],
    ["prev_section", "上一栏目"],
    ["next_section", "下一栏目"],
    ["prev_day", "上一期日报"],
    ["next_day", "下一期日报"],
    ["toggle_save", "藏 / 取消藏"],
    ["toggle_like", "赏 / 取消赏"],
    ["toggle_dislike", "退 / 取消退"],
    ["open_comment", "写朱批评论"],
    ["confirm_notice", "朱批纳入待办"],
    ["dismiss_notice", "留中不发忽略"],
    ["toggle_theme", "切换晨批/夜批"],
    ["open_settings", "打开朝政设置"]
  ];
  const AMENDMENT_LABELS = {
    confirmed_reschedule: ["改期急件", "reschedule"],
    retracted: ["已撤回", "retracted"],
    conflict: ["待核对", "conflict"],
    coverage_incomplete: ["报备不全", "conflict"]
  };

  let defaultShortcuts = restoreShortcuts(meta.default_shortcuts || {});
  let defaultCuration = { ...FALLBACK_CURATION, ...(meta.default_curation || {}) };
  let shortcuts = { ...defaultShortcuts };
  let curation = { ...defaultCuration, custom_mute_keywords: [...(defaultCuration.custom_mute_keywords || [])] };
  let recordingAction = null;

  let records = new Map();
  let triageMap = {};
  let todosList = [];
  let todoFilter = "active";
  let activityFilter = "all";
  const pending = new Set();
  const status = $("#storage-mode"), toast = $("#feedback-toast");
  const savedList = $("#saved-list"), activityHistory = $("#activity-history");
  const settingsDialog = $("#settings-dialog");
  let timer, loadState = "loading";

  function tag(name, text, cls) {
    const el = document.createElement(name);
    if (text !== undefined) el.textContent = text;
    if (cls) el.className = cls;
    return el;
  }

  function announce(text, undoFn) {
    clearTimeout(timer);
    toast.replaceChildren();
    toast.append(tag("span", text));
    if (undoFn) {
      const btn = tag("button", "撤销", "toast-undo");
      btn.type = "button";
      btn.addEventListener("click", () => {
        clearTimeout(timer);
        toast.hidden = true;
        undoFn();
      });
      toast.append(btn);
    }
    toast.hidden = false;
    animateIn(toast, { opacity: 0, transform: "translateY(6px)" }, 170);
    timer = setTimeout(() => { toast.hidden = true; }, undoFn ? 4800 : 2600);
  }

  // ---- Pure-JS RFC 5545 .ics export ----
  function escapeIcs(text) {
    return String(text || "")
      .replace(/\\/g, "\\\\")
      .replace(/\r?\n/g, "\\n")
      .replace(/,/g, "\\,")
      .replace(/;/g, "\\;");
  }
  function pad2(n) { return String(n).padStart(2, "0"); }
  function formatYmd(dt) { return dt.getFullYear() + pad2(dt.getMonth() + 1) + pad2(dt.getDate()); }
  function parseDeadlineSpec(spec) {
    const baseDay = (spec.source_day || day || "2026-01-01").slice(0, 10);
    const parts = baseDay.split("-").map(Number);
    const base = new Date(parts[0] || 2026, (parts[1] || 1) - 1, parts[2] || 1, 9, 0, 0);
    let ymd = spec.date && /^\d{8}$/.test(spec.date) ? spec.date : "";
    let hms = spec.start_time && /^\d{6}$/.test(spec.start_time) ? spec.start_time : "";
    let allDay = spec.all_day !== undefined ? !!spec.all_day : !hms;
    const raw = String(spec.deadline_text || "");
    if (!ymd) {
      const iso = raw.match(/(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})/);
      const md = raw.match(/(\d{1,2})\s*[月./-]\s*(\d{1,2})\s*日?/);
      const target = new Date(base.getTime());
      if (iso) {
        target.setFullYear(Number(iso[1]), Number(iso[2]) - 1, Number(iso[3]));
      } else if (md) {
        const m = Number(md[1]) - 1, d = Number(md[2]);
        target.setMonth(m, d);
        if (target.getTime() < base.getTime() - 180 * 86400000) target.setFullYear(target.getFullYear() + 1);
      } else if (/后天/.test(raw)) {
        target.setDate(target.getDate() + 2);
      } else if (/明[天日早晚]/.test(raw)) {
        target.setDate(target.getDate() + 1);
      }
      ymd = formatYmd(target);
    }
    if (!hms) {
      const tm = raw.match(/(\d{1,2})\s*[:：点时]\s*(\d{1,2})?/);
      if (tm) {
        let hh = Number(tm[1]), mm = Number(tm[2] || 0);
        if (/(下午|晚|今晚|明晚)/.test(raw) && hh >= 1 && hh <= 11) hh += 12;
        if (hh <= 23 && mm <= 59) {
          hms = pad2(hh) + pad2(mm) + "00";
          allDay = false;
        }
      }
    }
    return { ymd, hms, allDay };
  }
  function downloadIcs(spec) {
    if (!spec) return;
    const { ymd, hms, allDay } = parseDeadlineSpec(spec);
    const now = new Date();
    const dtstamp = now.getUTCFullYear() + pad2(now.getUTCMonth() + 1) + pad2(now.getUTCDate()) + "T"
      + pad2(now.getUTCHours()) + pad2(now.getUTCMinutes()) + pad2(now.getUTCSeconds()) + "Z";
    const uid = escapeIcs(spec.uid || ("qq-digest-" + Date.now() + "@local"));
    const lines = [
      "BEGIN:VCALENDAR",
      "VERSION:2.0",
      "PRODID:-//QQ Group Digest//Morning Court v3//ZH",
      "CALSCALE:GREGORIAN",
      "METHOD:PUBLISH",
      "BEGIN:VEVENT",
      "UID:" + uid,
      "DTSTAMP:" + dtstamp
    ];
    if (allDay || !hms) {
      const y = Number(ymd.slice(0, 4)), m = Number(ymd.slice(4, 6)) - 1, d = Number(ymd.slice(6, 8));
      const next = new Date(y, m, d + 1);
      lines.push("DTSTART;VALUE=DATE:" + ymd);
      lines.push("DTEND;VALUE=DATE:" + formatYmd(next));
    } else {
      const y = Number(ymd.slice(0, 4)), m = Number(ymd.slice(4, 6)) - 1, d = Number(ymd.slice(6, 8));
      const hh = Number(hms.slice(0, 2)), mm = Number(hms.slice(2, 4));
      const end = new Date(y, m, d, hh, mm + 30);
      const endYmd = formatYmd(end);
      const endHms = pad2(end.getHours()) + pad2(end.getMinutes()) + "00";
      lines.push("DTSTART;TZID=Asia/Shanghai:" + ymd + "T" + hms);
      lines.push("DTEND;TZID=Asia/Shanghai:" + endYmd + "T" + endHms);
    }
    lines.push("SUMMARY:" + escapeIcs(spec.title || "群聊提醒"));
    if (spec.location) lines.push("LOCATION:" + escapeIcs(spec.location));
    const descParts = [];
    if (spec.deadline_text) descParts.push("截止时间：" + spec.deadline_text);
    if (spec.description) descParts.push(spec.description);
    if (descParts.length) lines.push("DESCRIPTION:" + escapeIcs(descParts.join("\n")));
    lines.push("END:VEVENT", "END:VCALENDAR", "");
    const blob = new Blob([lines.join("\r\n")], { type: "text/calendar;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = tag("a");
    const safeName = String(spec.title || "qq-reminder").replace(/[\\/:*?"<>|\s]+/g, "_").slice(0, 40) || "qq-reminder";
    a.download = safeName + ".ics";
    a.href = url;
    a.click();
    setTimeout(() => URL.revokeObjectURL(url), 1200);
    announce("已导出日历事件：" + a.download);
  }

  document.addEventListener("click", e => {
    const btn = e.target.closest("[data-ics-key]");
    if (!btn) return;
    const key = btn.dataset.icsKey;
    const spec = meta.ics_map?.[key];
    if (spec) {
      downloadIcs({ ...spec, source_day: day });
    } else {
      const card = byId.get(key);
      if (card) {
        downloadIcs({
          title: $("h3", card)?.textContent.trim() || "群聊提醒",
          description: $(".card-summary", card)?.textContent.trim() || "",
          location: $(".meta-group", card)?.textContent.trim() || "",
          deadline_text: $(".due", card)?.textContent.replace("截止", "").trim() || "",
          source_day: day,
          uid: key + "@qq-digest.local"
        });
      }
    }
  });

  // ---- Bookmark animation & card feedback ----
  function flyBookmark(button) {
    if (!animated() || !button.animate) return;
    const destination = $('[data-view-tab="saved"] .icon');
    if (!destination) return;
    const from = $(".icon", button).getBoundingClientRect(), to = destination.getBoundingClientRect();
    const marker = $(".icon", button).cloneNode(true);
    marker.classList.add("flying-save");
    document.body.append(marker);
    const move = (x, y, turn, size) => "translate(" + x + "px," + y + "px) rotate(" + turn + "deg) scale(" + size + ")";
    const flight = marker.animate([
      { transform: move(from.x, from.y, -8, 1), opacity: .9 },
      { transform: move(from.x + (to.x - from.x) * .36 + 35, from.y * .4, 20, 1.35), offset: .5, opacity: 1 },
      { transform: move(to.x, to.y, 0, .75), opacity: .4 }
    ], { duration: 450, easing: "cubic-bezier(.23,1,.32,1)" });
    flight.onfinish = flight.oncancel = () => marker.remove();
  }

  function snapshot(card) {
    const d = card.dataset;
    return {
      key: d.key, day, anchor: card.id, kind: d.kind, group: d.group, category: d.category,
      title: $("h3", card).textContent.trim(), name: $(".meta-group", card).textContent.trim(),
      vote: 0, saved: false, comments: [], revision: 0
    };
  }
  const active = row => row.vote || row.saved || row.comments.length;

  function renderComments(container, row) {
    container.replaceChildren();
    row.comments.forEach((comment, n) => {
      const block = tag("div", undefined, "comment");
      const line = tag("div", undefined, "comment-meta");
      const remove = tag("button", "删除");
      remove.type = "button";
      remove.setAttribute("aria-label", "删除第 " + (n + 1) + " 条朱批");
      remove.onclick = () => update({ ...row, comments: row.comments.filter((_, i) => i !== n) }, "朱批已删除");
      const stamp = new Date(comment.at).toLocaleString("zh-CN", {
        month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit"
      });
      line.append(tag("span", "朱批　" + stamp), remove);
      block.append(line, tag("p", comment.text));
      container.append(block);
    });
  }

  function renderCard(card) {
    const row = records.get(card.dataset.key) || snapshot(card);
    for (const [act, enabled, label] of [
      ["like", row.vote === 1, "赏"], ["dislike", row.vote === -1, "退"], ["save", row.saved, "藏"]
    ]) {
      const btn = $('[data-act="' + act + '"]', card);
      if (!btn) continue;
      btn.setAttribute("aria-pressed", String(enabled));
      const quick = $('.inbox-item[data-inbox-key="' + card.dataset.key + '"] [data-review="' + act + '"]');
      quick?.setAttribute("aria-pressed", String(enabled));
      $("span", btn).textContent = (enabled ? "已" : "") + label;
    }
    const cBtn = $('[data-act="comment"] span', card);
    if (cBtn) cBtn.textContent = row.comments.length ? "朱批 " + row.comments.length : "朱批";
    renderComments($(".comment-list", card), row);

    const marksNode = $('[data-master-marks="' + card.dataset.key + '"]');
    if (marksNode) {
      const parts = [];
      if (row.saved) parts.push("★已藏");
      if (row.vote === 1) parts.push("已赏");
      if (row.vote === -1) parts.push("已退");
      if (row.comments.length) parts.push("朱批" + row.comments.length);
      marksNode.textContent = parts.join(" · ");
      const foot = marksNode.closest(".master-foot");
      if (foot) {
        const hasOther = !!$(".master-due, .master-media-hint", foot);
        foot.hidden = !hasOther && !parts.length;
      }
    }
  }

  async function showPreferences() {
    const summary = $("#preference-summary");
    if (!summary) return;
    if (!connected) {
      summary.textContent = "离线模式下暂不读取远端偏好摘要，请通过本机阅读器查看。";
      return;
    }
    try {
      const res = await fetch("preferences", { cache: "no-store" });
      if (!res.ok) throw new Error();
      const prefs = await res.json();
      const ranking = prefs.signals ? "下期选材参考 " + prefs.signals + " 条互动反馈" : "下期沿用默认选材";
      summary.textContent = ranking + "　·　" + (prefs.labels.join("、") || "默认写作风格");
    } catch {
      summary.textContent = "未能读取下期偏好";
    }
  }

  // ---- Clean Saved Collection (#zone-saved ONLY saved === true!) ----
  function renderSaved() {
    const rows = Array.from(records.values());
    const savedRows = rows.filter(r => r.saved);
    $("#saved-count").textContent = savedRows.length || "";
    const zCount = $("#saved-zone-count");
    if (zCount) zCount.textContent = String(savedRows.length);
    $("#export-feedback").hidden = connected || !rows.length || sample;
    if (!savedList) return;
    savedList.replaceChildren();
    if (!savedRows.length) {
      savedList.append(tag("div", "御览藏书尚为空。点击任意折子底部的「藏」即可收入此处。", "empty"));
      return;
    }
    savedRows.forEach(row => {
      const panel = tag("article", undefined, "panel saved-card");
      const head = tag("div", undefined, "history-head");
      head.append(tag("span", row.day + "　" + row.name));
      const removeBtn = tag("button", "移出藏书");
      removeBtn.type = "button";
      removeBtn.onclick = () => update({ ...row, saved: false }, "已移出御览藏书");
      head.append(removeBtn);

      const target = byId.get(row.key);
      const missing = !target && row.day === day;
      const link = tag(missing ? "span" : "a", row.title + (missing ? " · 原折子已更新" : " ↗"), "history-link");
      if (target) {
        link.href = "#" + target.id;
        link.onclick = e => { e.preventDefault(); jump(target); };
      } else if (!missing) {
        link.href = row.day + ".html?entry=" + encodeURIComponent(row.key);
      }
      panel.append(head, link);
      savedList.append(panel);
    });
  }

  // ---- Activity History (Likes, Dislikes, Comments inside Settings Tab 3) ----
  function renderActivity() {
    if (!activityHistory) return;
    const rows = Array.from(records.values()).filter(r => r.vote !== 0 || r.comments.length > 0);
    const visible = rows.filter(r => ({
      all: true,
      like: r.vote === 1,
      dislike: r.vote === -1,
      comment: r.comments.length > 0
    })[activityFilter]);
    $$("[data-activity]").forEach(b => b.setAttribute("aria-pressed", String(activityFilter === b.dataset.activity)));
    activityHistory.replaceChildren();
    if (!visible.length) {
      activityHistory.append(tag("div", "暂无符合条件的批阅记录（赏/退/朱批）。", "empty"));
      return;
    }
    visible.forEach(row => {
      const panel = tag("article", undefined, "panel");
      const head = tag("div", undefined, "history-head");
      const badges = [];
      if (row.vote === 1) badges.push("已赏");
      if (row.vote === -1) badges.push("已退");
      if (row.comments.length) badges.push("朱批 " + row.comments.length);
      head.append(tag("span", row.day + "　" + row.name + (badges.length ? " · " + badges.join(" / ") : "")));
      if (row.vote) {
        const undo = tag("button", row.vote === 1 ? "取消赏" : "取消退");
        undo.type = "button";
        undo.onclick = () => update({ ...row, vote: 0 }, "已撤销评价");
        head.append(undo);
      }
      const target = byId.get(row.key);
      const missing = !target && row.day === day;
      const link = tag(missing ? "span" : "a", row.title + (missing ? " · 原折子已更新" : " ↗"), "history-link");
      if (target) {
        link.href = "#" + target.id;
        link.onclick = e => {
          e.preventDefault();
          settingsDialog?.close();
          jump(target);
        };
      } else if (!missing) {
        link.href = row.day + ".html?entry=" + encodeURIComponent(row.key);
      }
      const notes = tag("div");
      renderComments(notes, row);
      panel.append(head, link, notes);
      activityHistory.append(panel);
    });
  }

  const recordListeners = new Set();
  function notifyRecordListeners() {
    recordListeners.forEach(cb => {
      try { cb(records); } catch {}
    });
  }

  function renderAllViews() {
    renderSaved();
    renderActivity();
    notifyRecordListeners();
  }

  // ---- Triage Inbox & Global Todo Board ----
  function persistOfflineTodos() {
    try {
      localStorage.setItem(triageStorageKey, JSON.stringify(triageMap));
      localStorage.setItem(todosStorageKey, JSON.stringify(todosList));
    } catch {}
  }

  function renderInbox() {
    const items = $$("#inbox-list .inbox-item");
    const previous = items.findIndex(el => el.classList.contains("is-focused"));
    let visibleCount = 0;
    let firstVisible = null;
    let hasFocused = false;
    items.forEach(el => {
      const key = el.dataset.inboxKey;
      const decided = triageMap[key] === "confirmed" || triageMap[key] === "dismissed";
      el.hidden = decided;
      if (!decided) {
        visibleCount++;
        if (!firstVisible) firstVisible = el;
        if (el.classList.contains("is-focused")) hasFocused = true;
      } else {
        el.classList.remove("is-focused");
      }
    });
    if (!hasFocused && firstVisible) {
      const next = items.slice(previous + 1).find(el => !el.hidden) || items.findLast(el => !el.hidden);
      next.classList.add("is-focused");
      if (!$("#zone-inbox").hidden) next.scrollIntoView({ block: "nearest" });
    }
    const badge = $("#inbox-count");
    if (badge) badge.textContent = visibleCount || "";
    const pCount = $("#inbox-pending-count");
    if (pCount) pCount.textContent = String(visibleCount);
    const ctaLabel = $("#cover-cta-label");
    if (ctaLabel) {
      if (visibleCount > 0) ctaLabel.textContent = "批阅 " + visibleCount + " 件待批奏折";
      else if (items.length > 0) ctaLabel.textContent = "今日待批已清 · 查览待办";
      else ctaLabel.textContent = "开启今日早朝";
    }
    const zero = $("#inbox-zero");
    if (zero) zero.hidden = visibleCount > 0;
    const restoreBtn = $("#inbox-restore-all");
    if (restoreBtn) {
      const anyTriagedToday = items.some(el => triageMap[el.dataset.inboxKey]);
      restoreBtn.hidden = !anyTriagedToday;
    }
  }

  function renderTodos() {
    const listEl = $("#todo-list"), emptyEl = $("#todo-empty"), countEl = $("#todo-active-count");
    if (!listEl) return;
    const activeCount = todosList.filter(t => !t.done).length;
    if (countEl) countEl.textContent = String(activeCount);
    $$("[data-todo-filter]").forEach(b => b.setAttribute("aria-pressed", String(b.dataset.todoFilter === todoFilter)));

    const shown = todoFilter === "active" ? todosList.filter(t => !t.done) : todosList.slice();
    listEl.replaceChildren();
    if (emptyEl) emptyEl.hidden = shown.length > 0;
    if (!shown.length) return;

    shown.forEach(todo => {
      const row = tag("article", undefined, "todo-item" + (todo.done ? " is-done" : ""));
      row.dataset.todoId = todo.id;

      const checkBtn = tag("button", undefined, "todo-check");
      checkBtn.type = "button";
      checkBtn.setAttribute("aria-label", todo.done ? "标为未办 · " + todo.title : "标为已办妥 · " + todo.title);
      checkBtn.setAttribute("aria-pressed", String(!!todo.done));
      checkBtn.title = todo.done ? "标为未办" : "已办妥";
      if (todo.done) {
        const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
        svg.setAttribute("class", "icon");
        svg.setAttribute("aria-hidden", "true");
        const use = document.createElementNS("http://www.w3.org/2000/svg", "use");
        use.setAttribute("href", "#i-check-plain");
        svg.append(use);
        checkBtn.append(svg);
      }
      checkBtn.addEventListener("click", () => mutateTodo(todo.id, "toggle_done"));

      const body = tag("div", undefined, "todo-body");
      const head = tag("div", undefined, "todo-head");
      if (todo.needs_reply) head.append(tag("span", "点名待复", "badge-reply"));
      if (todo.amendment_status && AMENDMENT_LABELS[todo.amendment_status]) {
        const [label, cls] = AMENDMENT_LABELS[todo.amendment_status];
        head.append(tag("span", label, "badge-amend " + cls));
      }
      const sameDayTarget = todo.source_day === day && todo.anchor ? document.getElementById(todo.anchor) : null;
      const titleLink = tag("a", todo.title, "todo-title");
      if (sameDayTarget) {
        titleLink.href = "#" + sameDayTarget.id;
        titleLink.addEventListener("click", e => { e.preventDefault(); jump(sameDayTarget); });
      } else if (todo.source_day) {
        titleLink.href = todo.source_day + ".html" + (todo.anchor ? "#" + encodeURIComponent(todo.anchor) : "");
      } else {
        titleLink.href = "#zone-useful";
      }
      head.append(titleLink);
      body.append(head);

      const metaLine = tag("div", undefined, "todo-meta");
      if (todo.deadline_text) {
        const due = tag("span", "截止 " + todo.deadline_text, "due");
        metaLine.append(due);
      }
      if (Array.isArray(todo.previous_deadlines) && todo.previous_deadlines.length) {
        metaLine.append(tag("span", "原：" + todo.previous_deadlines.join(" / ")));
      }
      if (todo.chat_name) metaLine.append(tag("span", todo.chat_name));
      if (todo.source_day) metaLine.append(tag("span", todo.source_day));
      body.append(metaLine);

      if (todo.origin_excerpt || todo.update_excerpt) {
        const det = tag("details", undefined, "todo-evidence");
        det.append(tag("summary", todo.update_excerpt ? "查看原通知与变更依据" : "查看原通知摘要"));
        const grid = tag("div", undefined, "evidence-grid");
        if (todo.origin_excerpt) {
          const b1 = tag("div", undefined, "evidence-box");
          b1.append(tag("div", "原通知", "evidence-head"), tag("p", todo.origin_excerpt));
          grid.append(b1);
        }
        if (todo.update_excerpt) {
          const b2 = tag("div", undefined, "evidence-box");
          b2.append(tag("div", "最新变动", "evidence-head"), tag("p", todo.update_excerpt));
          grid.append(b2);
        }
        det.append(grid);
        body.append(det);
      }

      const actions = tag("div", undefined, "todo-actions");
      const icsBtn = tag("button", "入日历", "ics-btn");
      icsBtn.type = "button";
      icsBtn.title = "导出 .ics 日历提醒";
      icsBtn.setAttribute("aria-label", "导出待办到日历 · " + todo.title);
      icsBtn.addEventListener("click", () => downloadIcs({
        title: todo.title,
        description: todo.summary || todo.origin_excerpt || "",
        location: todo.chat_name || "",
        deadline_text: todo.deadline_text || "",
        source_day: todo.source_day || day,
        uid: (todo.id || todo.notice_key || "todo") + "@qq-digest.local"
      }));
      const delBtn = tag("button", "删除", "todo-del");
      delBtn.type = "button";
      delBtn.setAttribute("aria-label", "删除待办 · " + todo.title);
      delBtn.addEventListener("click", () => mutateTodo(todo.id, "delete"));
      actions.append(icsBtn, delBtn);
      body.append(actions);

      row.append(checkBtn, body);
      listEl.append(row);
    });
  }

  async function loadTodos() {
    try {
      if (connected) {
        const res = await fetch("todos", { cache: "no-store" });
        if (!res.ok) throw new Error();
        const data = await res.json();
        triageMap = data.triage || {};
        todosList = Array.isArray(data.todos) ? data.todos : [];
      } else {
        triageMap = JSON.parse(localStorage.getItem(triageStorageKey) || "{}");
        todosList = JSON.parse(localStorage.getItem(todosStorageKey) || "[]");
      }
    } catch {
      triageMap = {};
      todosList = [];
    }
    renderInbox();
    renderTodos();
  }

  async function triageNotice(key, action) {
    if (!key) return false;
    const item = meta.triage_items?.[key] || null;
    try {
      if (connected) {
        const res = await fetch("triage", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ key, action, item })
        });
        if (!res.ok) throw new Error();
        const data = await res.json();
        triageMap = data.triage || {};
        todosList = Array.isArray(data.todos) ? data.todos : [];
      } else {
        if (action === "reset") {
          delete triageMap[key];
          todosList = todosList.filter(t => t.id !== key && t.notice_key !== (item?.notice_key || key));
        } else {
          triageMap[key] = action === "confirm" ? "confirmed" : "dismissed";
          if (action === "confirm" && item) {
            const exists = todosList.find(t => t.id === key || (item.notice_key && t.notice_key === item.notice_key));
            if (!exists) {
              todosList.unshift({
                id: key,
                notice_key: item.notice_key || key,
                chat_id: item.chat_id || "",
                chat_name: item.chat_name || "",
                title: item.title || "待办提醒",
                summary: item.summary || "",
                deadline_text: item.deadline_text || "",
                previous_deadlines: item.previous_deadlines || [],
                amendment_status: item.amendment_status || "",
                origin_excerpt: item.origin_excerpt || item.summary || "",
                update_excerpt: item.update_excerpt || "",
                source_day: item.source_day || day,
                anchor: item.anchor || "",
                needs_reply: !!item.needs_reply,
                done: false
              });
            }
          } else if (action === "dismiss") {
            todosList = todosList.filter(t => t.id !== key);
          }
        }
        persistOfflineTodos();
      }
      renderInbox();
      renderTodos();
      if (action === "confirm") {
        animateIn($("#todo-active-count"), { transform: "scale(1.32)", opacity: .6 }, 230);
        announce("已朱批纳入「御批待办录」", () => triageNotice(key, "reset"));
      } else if (action === "dismiss") {
        animateIn($("#inbox-pending-count"), { transform: "translateY(-5px)", opacity: .5 }, 180);
        announce("已留中不发", () => triageNotice(key, "reset"));
      } else {
        announce("已撤销批阅，折子已退回今日待批");
      }
      return true;
    } catch {
      announce("操作失败，请稍后重试。");
      return false;
    }
  }

  async function mutateTodo(id, action) {
    if (!id) return false;
    try {
      if (connected) {
        const res = await fetch("todo", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ id, action })
        });
        if (!res.ok) throw new Error();
        const data = await res.json();
        todosList = Array.isArray(data.todos) ? data.todos : [];
      } else {
        if (action === "toggle_done") {
          todosList = todosList.map(t => t.id === id ? { ...t, done: !t.done } : t);
        } else if (action === "delete") {
          todosList = todosList.filter(t => t.id !== id);
        }
        persistOfflineTodos();
      }
      renderTodos();
      if (action === "delete") announce("已从御批待办录移除");
      return true;
    } catch {
      announce("更新待办失败，请稍后重试。");
      return false;
    }
  }

  // ---- Settings (Shortcuts + Curation + Activity) ----
  function syncShortcutHints() {
    const sk = $("#search-kbd");
    if (sk) sk.textContent = shortcuts.open_search || "/";
    const ih = $("#inbox-key-hint");
    if (ih) ih.textContent = (shortcuts.confirm_notice || "a").toUpperCase() + " 纳入 · " + (shortcuts.dismiss_notice || "x").toUpperCase() + " 留中";
    $$("[data-key-hint]").forEach(el => {
      const key = shortcuts[el.dataset.keyHint];
      if (key) el.textContent = key.toUpperCase();
    });
    onShortcutsChange?.({ ...shortcuts });
  }

  function renderShortcutsUI() {
    const list = $("#shortcut-list");
    syncShortcutHints();
    if (!list) return;
    list.replaceChildren();
    SHORTCUT_ORDER.forEach(([action, label]) => {
      const row = tag("div", undefined, "shortcut-row");
      row.append(tag("span", label, "shortcut-label"));
      const btn = tag("button", recordingAction === action ? "请按键…" : (shortcuts[action] || ""), "keycap-btn" + (recordingAction === action ? " recording" : ""));
      btn.type = "button";
      btn.dataset.shortcutAction = action;
      btn.setAttribute("aria-label", label + " 快捷键，当前为 " + (shortcuts[action] || "未设"));
      btn.addEventListener("click", () => {
        recordingAction = recordingAction === action ? null : action;
        const warn = $("#shortcut-conflict");
        if (warn) warn.hidden = true;
        renderShortcutsUI();
      });
      row.append(btn);
      list.append(row);
    });
    const hint = $("#settings-storage-hint");
    if (hint) hint.textContent = connected ? "已与本机 SQLite 实时同步" : "离线模式 · 仅保存在当前浏览器";
  }

  function renderCurationUI() {
    const skipBtn = $("#toggle-skip-self");
    const blockBtn = $("#toggle-block-ads");
    if (skipBtn) skipBtn.setAttribute("aria-checked", String(!!curation.skip_self_participated));
    if (blockBtn) blockBtn.setAttribute("aria-checked", String(!!curation.block_carpool_ads));
    const chipList = $("#mute-keyword-list");
    if (!chipList) return;
    chipList.replaceChildren();
    const keywords = Array.isArray(curation.custom_mute_keywords) ? curation.custom_mute_keywords : [];
    if (!keywords.length) {
      chipList.append(tag("span", "暂无自定义屏蔽词。", "settings-note"));
      return;
    }
    keywords.forEach(kw => {
      const chip = tag("span", undefined, "chip");
      chip.append(tag("span", kw));
      const rm = tag("button", "×");
      rm.type = "button";
      rm.setAttribute("aria-label", "移除屏蔽词 " + kw);
      rm.addEventListener("click", () => {
        curation.custom_mute_keywords = keywords.filter(k => k !== kw);
        saveSettings({ curation }, "已移除屏蔽词：" + kw);
      });
      chip.append(rm);
      chipList.append(chip);
    });
  }

  async function loadSettings() {
    try {
      if (connected) {
        const res = await fetch("settings", { cache: "no-store" });
        if (!res.ok) throw new Error();
        const data = await res.json();
        if (data.defaults?.shortcuts) defaultShortcuts = restoreShortcuts(data.defaults.shortcuts);
        if (data.defaults?.curation) defaultCuration = { ...FALLBACK_CURATION, ...data.defaults.curation };
        shortcuts = restoreShortcuts(data.shortcuts || {}, defaultShortcuts);
        curation = { ...defaultCuration, ...(data.curation || {}) };
      } else {
        const saved = JSON.parse(localStorage.getItem(settingsStorageKey) || "{}");
        shortcuts = restoreShortcuts(saved.shortcuts || {}, defaultShortcuts);
        curation = { ...defaultCuration, ...(saved.curation || {}) };
      }
    } catch {
      shortcuts = { ...defaultShortcuts };
      curation = { ...defaultCuration };
    }
    renderShortcutsUI();
    renderCurationUI();
  }

  async function saveSettings(payload, message) {
    try {
      if (connected) {
        const res = await fetch("settings", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload)
        });
        if (!res.ok) throw new Error();
        const data = await res.json();
        if (data.shortcuts) shortcuts = restoreShortcuts(data.shortcuts, defaultShortcuts);
        if (data.curation) curation = { ...defaultCuration, ...data.curation };
      } else {
        if (payload.reset === "shortcuts" || payload.action === "reset") {
          shortcuts = { ...defaultShortcuts };
        }
        if (payload.shortcuts) shortcuts = { ...defaultShortcuts, ...payload.shortcuts };
        if (payload.curation) curation = { ...defaultCuration, ...payload.curation };
        localStorage.setItem(settingsStorageKey, JSON.stringify({ shortcuts, curation }));
      }
      renderShortcutsUI();
      renderCurationUI();
      if (message) announce(message);
      return true;
    } catch {
      announce("保存设置失败，请稍后重试。");
      return false;
    }
  }

  function openSettings(tab = "shortcuts") {
    if (!settingsDialog) return;
    selectSettingsTab(tab);
    if (!settingsDialog.open) settingsDialog.showModal();
    showPreferences();
    renderActivity();
  }
  function selectSettingsTab(tab) {
    recordingAction = null;
    const warn = $("#shortcut-conflict");
    if (warn) warn.hidden = true;
    $$("[data-settings-tab]").forEach(b => b.setAttribute("aria-selected", String(b.dataset.settingsTab === tab)));
    $$("[data-settings-pane]").forEach(p => { p.hidden = p.dataset.settingsPane !== tab; });
    if (tab === "shortcuts") renderShortcutsUI();
    if (tab === "curation") { renderCurationUI(); showPreferences(); }
    if (tab === "activity") renderActivity();
  }

  $("#settings-toggle")?.addEventListener("click", () => openSettings("shortcuts"));
  $("#settings-close")?.addEventListener("click", () => settingsDialog?.close());
  settingsDialog?.addEventListener("click", e => { if (e.target === settingsDialog) settingsDialog.close(); });
  settingsDialog?.addEventListener("close", () => { recordingAction = null; });
  $$("[data-settings-tab]").forEach(b => b.addEventListener("click", () => selectSettingsTab(b.dataset.settingsTab)));
  $("#settings-theme-btn")?.addEventListener("click", () => onToggleTheme?.());

  $("#reset-shortcuts")?.addEventListener("click", () => {
    recordingAction = null;
    const warn = $("#shortcut-conflict");
    if (warn) warn.hidden = true;
    saveSettings({ reset: "shortcuts" }, "已恢复默认快捷键");
  });

  $("#toggle-skip-self")?.addEventListener("click", () => {
    curation.skip_self_participated = !curation.skip_self_participated;
    saveSettings({ curation }, "选材偏好已保存");
  });
  $("#toggle-block-ads")?.addEventListener("click", () => {
    curation.block_carpool_ads = !curation.block_carpool_ads;
    saveSettings({ curation }, "屏蔽偏好已保存");
  });
  $("#mute-keyword-form")?.addEventListener("submit", e => {
    e.preventDefault();
    const input = $("#mute-keyword-input");
    const kw = input.value.trim();
    if (!kw) return;
    const existing = Array.isArray(curation.custom_mute_keywords) ? curation.custom_mute_keywords : [];
    if (existing.includes(kw)) {
      announce("该屏蔽词已存在");
      input.value = "";
      return;
    }
    curation.custom_mute_keywords = [...existing, kw];
    input.value = "";
    saveSettings({ curation }, "已添加屏蔽词：" + kw);
  });

  // Capture key press while recording shortcut
  document.addEventListener("keydown", e => {
    if (!recordingAction) return;
    e.preventDefault();
    e.stopPropagation();
    if (e.key === "Escape") {
      recordingAction = null;
      renderShortcutsUI();
      return;
    }
    if (e.isComposing || e.ctrlKey || e.altKey || e.metaKey || !/^[\x21-\x7e]$/.test(e.key)) return;
    const key = /^[A-Z]$/.test(e.key) ? e.key.toLowerCase() : e.key;
    const conflict = SHORTCUT_ORDER.find(([act]) => act !== recordingAction && shortcuts[act].toLowerCase() === key);
    const warn = $("#shortcut-conflict");
    if (conflict) {
      if (warn) {
        warn.textContent = "按键「" + key + "」已被「" + conflict[1] + "」占用，请换一个键。";
        warn.hidden = false;
      }
      return;
    }
    if (warn) warn.hidden = true;
    const next = { ...shortcuts, [recordingAction]: key };
    recordingAction = null;
    saveSettings({ shortcuts: next }, "快捷键已更新为「" + key + "」");
  }, true);

  // Triage click handlers
  document.addEventListener("click", e => {
    const btn = e.target.closest("[data-triage-act]");
    if (!btn) return;
    const key = btn.dataset.inboxKey;
    const action = btn.dataset.triageAct;
    if (key && action) triageNotice(key, action);
  });
  $$("#inbox-list .inbox-item").forEach(el => {
    el.addEventListener("click", e => {
      $$("#inbox-list .inbox-item.is-focused").forEach(n => n.classList.remove("is-focused"));
      el.classList.add("is-focused");
      const button = e.target.closest("[data-review]");
      if (!button) return;
      const card = byId.get(el.dataset.inboxKey);
      if (!card) return;
      if (button.dataset.review === "comment") {
        jump(card);
        if ($(".comments", card).hidden) $('[data-act="comment"]', card).click();
        else $("textarea", card).focus();
      } else triggerCardAction(card, button.dataset.review, button);
    });
    el.addEventListener("focusin", () => {
      $$("#inbox-list .inbox-item.is-focused").forEach(n => n.classList.remove("is-focused"));
      el.classList.add("is-focused");
    });
  });
  $("#inbox-restore-all")?.addEventListener("click", async () => {
    const keys = $$("#inbox-list .inbox-item").map(el => el.dataset.inboxKey).filter(k => triageMap[k]);
    for (const k of keys) await triageNotice(k, "reset");
  });
  $$("[data-todo-filter]").forEach(b => b.addEventListener("click", () => {
    todoFilter = b.dataset.todoFilter;
    renderTodos();
  }));

  // ---- Feedback load/save ----
  function markDisconnected(toastMessage) {
    loadState = "error";
    status.textContent = "反馈未连接 · 重试";
    $("#storage-title").textContent = "无法读取反馈，请重新打开日报";
    $("#import-feedback").hidden = true;
    status.classList.remove("ready");
    if (toastMessage) announce(toastMessage);
  }

  async function load({ silent = false } = {}) {
    if (!silent) loadState = "loading";
    try {
      let data;
      if (connected) {
        const res = await fetch(endpoint, { cache: "no-store" });
        if (!res.ok) throw new Error();
        data = await res.json();
      } else {
        data = JSON.parse(localStorage.getItem(storageKey) || "[]");
      }
      records.clear();
      for (const row of data) records.set(row.key, row);
      cards.forEach(renderCard);
      renderAllViews();
      loadState = "ready";
      if (connected) {
        $("#storage-title").textContent = "本机偏好已连接";
        $("#import-feedback").hidden = false;
      }
      status.textContent = sample ? "样刊互动" : connected ? "已接入本机偏好" : "仅存本页";
      status.classList.toggle("ready", connected);
    } catch {
      markDisconnected(silent ? "" : "暂时无法读取反馈，日报仍可正常阅读。");
    }
  }

  async function update(row, message, defer = false) {
    if (loadState === "error") {
      announce("本机阅读器已断开，请从桌面快捷方式重新打开日报（或点击页脚重试）。");
      return false;
    }
    if (loadState !== "ready" || pending.has(row.key)) {
      announce("正在读取或保存反馈，请稍后再试。");
      return false;
    }
    pending.add(row.key);
    try {
      if (connected) {
        const res = await fetch(endpoint, {
          method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(row)
        });
        if (res.status === 409) {
          await load();
          announce("其他窗口已修改这条记录，已刷新，请重新操作。");
          return false;
        }
        if (!res.ok) throw new Error();
        row = await res.json();
      } else {
        const others = Array.from(records.values()).filter(r => r.key !== row.key);
        localStorage.setItem(storageKey, JSON.stringify(active(row) ? [row, ...others] : others));
      }
      records.delete(row.key);
      if (active(row)) records = new Map([[row.key, row], ...records]);
      const card = byId.get(row.key);
      if (card) renderCard(card);
      if (!defer) {
        renderAllViews();
        announce(message + (connected ? "" : sample ? " · 仅样刊" : " · 仅存本页"));
      }
      return true;
    } catch {
      if (connected) {
        markDisconnected("保存失败：本机阅读器已断开，请从桌面快捷方式重新打开。输入内容已保留。");
      } else {
        announce("浏览器未能保存反馈，请检查本地存储权限。");
      }
      return false;
    } finally {
      pending.delete(row.key);
    }
  }

  async function triggerCardAction(card, act, button) {
    if (!card) return;
    const row = { ...(records.get(card.dataset.key) || snapshot(card)) };
    let message;
    if (act === "save") {
      row.saved = !row.saved;
      message = row.saved ? "已收入御览藏书" : "已移出御览藏书";
    } else {
      const vote = act === "like" ? 1 : -1;
      row.vote = row.vote === vote ? 0 : vote;
      message = row.vote ? (row.vote > 0 ? "已赏" : "已退") : "已撤销评价";
    }
    if (await update(row, message) && animated() && button?.getClientRects().length) {
      if (act === "save" && row.saved) flyBookmark(button);
      if (act !== "save" && row.vote) {
        const rise = act === "like" ? "-4px" : "4px";
        $(".icon", button).animate([
          { translate: "0 0", scale: 1 }, { translate: "0 " + rise, scale: 1.24, offset: .4 },
          { translate: "0 0", scale: 1 }
        ], { duration: 260, easing: "cubic-bezier(.23,1,.32,1)" });
      }
      button.animate([{ transform: "scale(.94)" }, { transform: "scale(1.07)", offset: .46 }, { transform: "scale(1)" }],
        { duration: 230, easing: "cubic-bezier(.23,1,.32,1)" });
    }
  }

  cards.forEach(card => {
    const panel = $(".comments", card);
    const input = $("textarea", panel);
    $(".feedback", card).addEventListener("click", async e => {
      const button = e.target.closest("[data-act]");
      if (!button) return;
      const act = button.dataset.act;
      if (act === "comment") {
        panel.hidden = !panel.hidden;
        button.setAttribute("aria-expanded", String(!panel.hidden));
        if (!panel.hidden) {
          animateIn(panel, { transform: "translateY(-5px)", opacity: .3 });
          input.focus();
        }
        return;
      }
      await triggerCardAction(card, act, button);
    });
    input.addEventListener("keydown", e => {
      if (e.key === "Escape") {
        e.preventDefault();
        input.blur();
        return;
      }
      if (!e.isComposing && e.key === "Enter" && (e.ctrlKey || e.metaKey)) {
        e.preventDefault();
        input.form.requestSubmit();
      }
    });
    $("form", panel).addEventListener("submit", async e => {
      e.preventDefault();
      const text = input.value.trim();
      if (!text) { input.focus(); return; }
      const row = records.get(card.dataset.key) || snapshot(card);
      if (row.comments.length >= 100) { announce("每条最多保存 100 条朱批。"); return; }
      const comments = [...row.comments, { text, at: new Date().toISOString() }];
      if (await update({ ...row, comments }, "已落笔朱批") && input.value.trim() === text) input.value = "";
    });
  });

  status.addEventListener("click", () => {
    if (loadState !== "ready") { load(); loadTodos(); loadSettings(); return; }
    openSettings("activity");
  });
  $('[data-view-tab="saved"]')?.addEventListener("click", () => renderSaved());
  $$("[data-activity]").forEach(b => b.addEventListener("click", () => {
    activityFilter = b.dataset.activity;
    renderActivity();
  }));

  $("#storage-title").textContent = sample ? "虚构样刊 · 仅体验互动" : connected ? "正在读取本机偏好" : "离线阅读 · 反馈仅在本页保存";
  $("#storage-description").textContent = sample ? "此处的互动不会影响正式日报。"
    : connected ? "按最近 200 条互动调整相似主题的优先级，提醒和群文件会保留。朱批可写「太长了」「多讲步骤」「请给出处」等旨意，仅向模型传递固定写作要求，原话保存在本机。"
    : "要让下一期使用你的批阅偏好，请通过桌面快捷方式或下方入口打开本机阅读器。已有反馈可先导出，再在阅读器的设置页导入。";
  if ($("#start-reader")) $("#start-reader").hidden = connected;

  $("#export-feedback").onclick = () => {
    const data = JSON.stringify(Array.from(records.values()));
    const url = URL.createObjectURL(new Blob([data], { type: "application/json" }));
    const a = tag("a");
    a.download = "qq-feedback-" + day + ".json";
    a.href = url;
    a.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  };

  $("#import-feedback input").addEventListener("change", async e => {
    const file = e.target.files[0];
    e.target.value = "";
    if (!file || !connected || loadState !== "ready") return;
    try {
      if (file.size > 5 * 1024 * 1024) throw new Error();
      const rows = JSON.parse(await file.text());
      if (!Array.isArray(rows)) throw new Error();
      let imported = 0;
      for (const row of rows) {
        if (records.has(row.key)) continue;
        if (await update({ ...row, revision: 0 }, "", true)) imported++;
      }
      renderAllViews();
      announce("导入 " + imported + " 条，已有或无效记录跳过 " + (rows.length - imported) + " 条。");
    } catch { announce("无法导入，请选择日报导出的反馈 JSON。"); }
  });

  window.addEventListener("pageshow", e => { if (e.persisted) { load(); loadTodos(); loadSettings(); } });
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && !pending.size && loadState !== "loading" && document.activeElement?.type !== "file") {
      load({ silent: loadState === "ready" });
      loadTodos();
    }
  });

  Promise.all([load(), loadTodos(), loadSettings()]).then(() => {
    const requested = new URLSearchParams(location.search).get("entry");
    if (!requested) return;
    window.history.replaceState(null, "", location.pathname);
    const target = byId.get(requested);
    if (target) jump(target);
    else {
      openView("saved");
      renderAllViews();
      announce("这期日报已更新，原折子不在本期，收藏与批阅记录仍保留。");
    }
  });

  if (connected && !sample) {
    setInterval(async () => {
      if (pending.size) return;
      try {
        const res = await fetch("ping", { cache: "no-store" });
        if (res.ok) {
          if (loadState === "error") { load(); loadTodos(); }
        } else if (res.status >= 500) {
          markDisconnected();
        }
      } catch {
        markDisconnected();
      }
    }, 5 * 60 * 1000);
  }

  function getFocusedInboxKey() {
    if ($("#zone-inbox")?.hidden) return null;
    const focused = $("#inbox-list .inbox-item.is-focused:not([hidden])")
      || $("#inbox-list .inbox-item:not([hidden])");
    return focused ? focused.dataset.inboxKey : null;
  }

  function stepInbox(delta) {
    const visible = $$("#inbox-list .inbox-item:not([hidden])");
    if (!visible.length) return false;
    const cur = visible.findIndex(el => el.classList.contains("is-focused"));
    const nextIdx = cur === -1 ? 0 : (cur + delta + visible.length) % visible.length;
    visible.forEach((el, i) => el.classList.toggle("is-focused", i === nextIdx));
    if (document.activeElement?.closest(".inbox-item")) visible[nextIdx].focus({ preventScroll: true });
    visible[nextIdx].scrollIntoView({ block: "nearest", behavior: animated() ? "smooth" : "instant" });
    return true;
  }

  return {
    getShortcuts: () => ({ ...shortcuts }),
    isRecordingShortcut: () => recordingAction !== null,
    isSettingsOpen: () => !!settingsDialog?.open,
    openSettings,
    triageFocused: action => {
      const key = getFocusedInboxKey();
      if (key) return triageNotice(key, action);
      return false;
    },
    stepInbox,
    announce,
    getRecord: key => records.get(key) || null,
    isSaved: key => !!records.get(key)?.saved,
    onRecordsChange: cb => {
      if (typeof cb === "function") recordListeners.add(cb);
      return () => recordListeners.delete(cb);
    },
    async toggleSaveSnapshot(snap) {
      if (!snap?.key) return false;
      const existing = records.get(snap.key);
      const base = existing ? { ...existing } : {
        key: snap.key, day: snap.day || day, anchor: snap.anchor || ("useful-" + snap.key),
        kind: snap.kind || "useful", group: snap.group || "", category: snap.category || "tech_tool",
        title: snap.title || "", name: snap.name || "", vote: 0, saved: false, comments: [], revision: 0
      };
      base.saved = !base.saved;
      return update(base, base.saved ? "已收入御览藏书" : "已移出御览藏书");
    },
    async toggleVoteSnapshot(snap, voteVal) {
      if (!snap?.key) return false;
      const existing = records.get(snap.key);
      const base = existing ? { ...existing } : {
        key: snap.key, day: snap.day || day, anchor: snap.anchor || ("useful-" + snap.key),
        kind: snap.kind || "useful", group: snap.group || "", category: snap.category || "tech_tool",
        title: snap.title || "", name: snap.name || "", vote: 0, saved: false, comments: [], revision: 0
      };
      base.vote = base.vote === voteVal ? 0 : voteVal;
      const msg = base.vote ? (base.vote > 0 ? "已赏" : "已退") : "已撤销评价";
      return update(base, msg);
    },
    async addCommentSnapshot(snap, text) {
      if (!snap?.key || !text) return false;
      const existing = records.get(snap.key);
      const base = existing ? { ...existing } : {
        key: snap.key, day: snap.day || day, anchor: snap.anchor || ("useful-" + snap.key),
        kind: snap.kind || "useful", group: snap.group || "", category: snap.category || "tech_tool",
        title: snap.title || "", name: snap.name || "", vote: 0, saved: false, comments: [], revision: 0
      };
      if (base.comments.length >= 100) {
        announce("每条最多保存 100 条朱批。");
        return false;
      }
      const comments = [...base.comments, { text, at: new Date().toISOString() }];
      return update({ ...base, comments }, "已落笔朱批");
    },
    async deleteCommentSnapshot(snap, idx) {
      if (!snap?.key) return false;
      const existing = records.get(snap.key);
      if (!existing) return false;
      return update({ ...existing, comments: existing.comments.filter((_, i) => i !== idx) }, "朱批已删除");
    }
  };
}
