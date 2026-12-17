"use strict";
function setupCalendar({ connected, animateIn }) {
  const $ = q => document.querySelector(q);
  const box = $("#calendar"), button = $("#calendar-button"), panel = $("#calendar-panel");
  const grid = $("#month-days"), prev = $("#prev-month"), next = $("#next-month");
  const day = document.body.dataset.day;
  const key = "qq-digest-read-days" + (document.body.dataset.sample === "1" ? "-sample" : "");
  let dates = JSON.parse(box.dataset.issues), seen = new Set(), marking = false;
  let omnibusState = { active: false, preset: "today", label: "", days: [] };
  let omnibusHandlers = new Set();
  const defaultBtnLabel = button.querySelector("span")?.textContent || "";
  const presetsWrap = $("#cal-omnibus-box");
  const presetBtns = Array.from(document.querySelectorAll("[data-cal-preset]"));
  const customDatesRow = $("#cal-custom-dates");
  const startInput = $("#cal-start-date");
  const endInput = $("#cal-end-date");
  const previewEl = $("#cal-range-preview");
  const goBtn = $("#cal-omnibus-go");
  const exitBtn = $("#cal-exit-omnibus");
  let selectedPreset = "3d";
  const monthFor = d => new Date(d.slice(0, 7) + "-01T12:00:00");
  const pad = n => String(n).padStart(2, "0");
  const dayHref = date => date === day && !connected ? "#cover" : date + ".html";
  let month = monthFor(day);
  function draw() {
    const y = month.getFullYear(), m = month.getMonth();
    const start = (month.getDay() + 6) % 7, size = new Date(y, m + 1, 0).getDate();
    const available = new Set(dates);
    const pending = dates.filter(d => !seen.has(d));
    const unread = pending.length, unreadLink = $("#next-unread");
    unreadLink.hidden = !unread;
    $("#all-read").hidden = !!unread;
    if (unread) {
      unreadLink.href = dayHref(pending[0]);
      unreadLink.title = "从最早的未读日报开始 · " + pending[0];
      unreadLink.setAttribute("aria-label", "共 " + unread + " 期未读，查看 " + pending[0]);
    }
    $("#unread-dot").hidden = !unread;
    $("#unread-count").textContent = unread;
    const btnSpan = button.querySelector("span");
    if (btnSpan) {
      btnSpan.textContent = omnibusState.active && omnibusState.label ? omnibusState.label : defaultBtnLabel;
    }
    button.classList.toggle("is-omnibus", !!omnibusState.active);
    if (exitBtn) exitBtn.hidden = !omnibusState.active;
    button.title = omnibusState.active
      ? "合刊模式 · " + (omnibusState.label || "")
      : (unread ? "切换日报 · " + unread + " 期未读" : "按日期切换日报");
    button.setAttribute("aria-label", "按日历切换日报 · " + (unread ? unread + " 期未读" : "全部已读"));
    $("#month-name").textContent = y + " 年 " + (m + 1) + " 月";
    $("#latest-day").href = dayHref(dates[dates.length - 1]);
    prev.disabled = month <= monthFor(dates[0]);
    next.disabled = month >= monthFor(dates[dates.length - 1]);
    updateOmnibusPreview();
    grid.replaceChildren();
    for (let i = 1; i <= size; i++) {
      const date = y + "-" + pad(m + 1) + "-" + pad(i);
      const published = available.has(date), fresh = published && !seen.has(date);
      const el = document.createElement(published ? "a" : "span");
      el.textContent = i;
      if (i === 1) el.style.gridColumnStart = start + 1;
      if (published) {
        el.href = dayHref(date);
        el.dataset.date = date;
        el.title = date + (fresh ? " · 未读" : " · 已读");
        el.setAttribute("aria-label", el.title);
        if (date === day) el.setAttribute("aria-current", "date");
        if (fresh) el.classList.add("unread");
      } else el.title = "当日没有日报";
      grid.append(el);
    }
  }
  function warning(message) {
    $("#calendar-note").hidden = false;
    $("#calendar-note").textContent = message;
  }
  async function refresh() {
    if (marking) return;
    marking = true;
    try {
      if (connected) {
        const response = await fetch("calendar", { cache: "no-store" });
        if (!response.ok) throw new Error();
        const info = await response.json();
        dates = Array.from(new Set([...info.days, day])).sort();
        seen = new Set(info.read);
        if (!document.hidden && !seen.has(day)) {
          const mark = await fetch("read", {
            method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(day)
          });
          if (!mark.ok) throw new Error();
          seen.add(day);
        }
        $("#calendar-note").hidden = true;
      } else {
        seen = new Set(JSON.parse(localStorage.getItem(key) || "[]"));
        if (!document.hidden) {
          seen.add(day);
          localStorage.setItem(key, JSON.stringify(Array.from(seen)));
        }
        warning("离线目录为生成时的快照。通过本机阅读器查看全部日期并同步已读。");
      }
    } catch {
      warning("未能同步阅读记录，当前显示本页可用的日期。");
    } finally {
      marking = false;
      draw();
    }
  }
  function toggle(open) {
    button.setAttribute("aria-expanded", String(open));
    panel.hidden = !open;
    if (open) {
      month = monthFor(day);
      draw();
      refresh();
      animateIn(panel, {opacity: 0, transform: "translateY(-5px) scale(.97)"}, 200);
    }
  }
  button.addEventListener("click", () => toggle(panel.hidden));
  panel.addEventListener("click", e => {
    if (e.target.closest('a[href="#cover"]')) {
      e.preventDefault();
      toggle(false);
      $("#home").click();
    }
  });
  [prev, next].forEach((b, i) => b.addEventListener("click", () => {
    month.setMonth(month.getMonth() + (i ? 1 : -1));
    draw();
    animateIn(grid, { opacity: .45, transform: "translateX(" + (i ? 7 : -7) + "px)" }, 175);
  }));
  document.addEventListener("pointerdown", e => {
    if (!panel.hidden && !box.contains(e.target)) toggle(false);
  });
  document.addEventListener("focusin", e => {
    if (!panel.hidden && !box.contains(e.target)) toggle(false);
  });
  document.addEventListener("keydown", e => {
    if (!panel.hidden && e.key === "Escape") { toggle(false); button.focus(); }
  });
  document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
  window.addEventListener("pageshow", e => { if (e.persisted) refresh(); });
  refresh();
  function resolvePresetRange(preset) {
    const sorted = dates.slice().sort();
    if (!sorted.length) return { days: [], label: "" };
    if (preset === "today") return { days: [day], label: "今日日报" };
    if (preset === "3d") {
      const sub = sorted.slice(-3);
      return { days: sub, label: sub.length > 1 ? sub[0].slice(5).replace("-", ".") + " — " + sub[sub.length - 1].slice(5).replace("-", ".") + " 三日合刊" : "今日日报" };
    }
    if (preset === "7d") {
      const sub = sorted.slice(-7);
      return { days: sub, label: sub.length > 1 ? sub[0].slice(5).replace("-", ".") + " — " + sub[sub.length - 1].slice(5).replace("-", ".") + " 七日合刊" : "今日日报" };
    }
    if (preset === "unread") {
      const sub = sorted.filter(d => !seen.has(d));
      return { days: sub, label: sub.length ? "未读 " + sub.length + " 期合刊" : "暂无未读" };
    }
    const s = startInput?.value || sorted[0];
    const e = endInput?.value || sorted[sorted.length - 1];
    const lo = s <= e ? s : e;
    const hi = s <= e ? e : s;
    const sub = sorted.filter(d => d >= lo && d <= hi);
    return { days: sub, label: sub.length ? lo.slice(5).replace("-", ".") + " — " + hi.slice(5).replace("-", ".") + " 合刊" : "所选范围无日报" };
  }
  function updateOmnibusPreview() {
    if (!presetsWrap) return;
    presetsWrap.hidden = !connected;
    if (!connected) return;
    presetBtns.forEach(b => b.setAttribute("aria-pressed", String(b.dataset.calPreset === selectedPreset)));
    if (customDatesRow) customDatesRow.hidden = selectedPreset !== "custom";
    if (startInput && !startInput.value && dates.length) startInput.value = dates[Math.max(0, dates.length - 3)];
    if (endInput && !endInput.value && dates.length) endInput.value = dates[dates.length - 1];
    const info = resolvePresetRange(selectedPreset);
    if (previewEl) {
      previewEl.textContent = info.days.length
        ? "已选 " + info.days.length + " 期：" + info.days[0] + (info.days.length > 1 ? " 至 " + info.days[info.days.length - 1] : "")
        : "所选范围暂无可用日报";
    }
    if (goBtn) goBtn.disabled = !info.days.length;
  }
  presetBtns.forEach(b => b.addEventListener("click", () => {
    selectedPreset = b.dataset.calPreset;
    updateOmnibusPreview();
  }));
  [startInput, endInput].forEach(inp => inp?.addEventListener("change", updateOmnibusPreview));
  goBtn?.addEventListener("click", () => {
    const req = {
      preset: selectedPreset,
      start: startInput?.value || "",
      end: endInput?.value || ""
    };
    toggle(false);
    if (selectedPreset === "today") {
      omnibusHandlers.forEach(fn => fn({ preset: "today", exit: true }));
    } else {
      omnibusHandlers.forEach(fn => fn(req));
    }
  });
  exitBtn?.addEventListener("click", () => {
    toggle(false);
    omnibusHandlers.forEach(fn => fn({ preset: "today", exit: true }));
  });

  function stepDay(delta) {
    const idx = dates.indexOf(day);
    if (idx === -1) return false;
    const target = dates[idx + delta];
    if (!target) return false;
    location.href = dayHref(target);
    return true;
  }
  return {
    prevDay: () => stepDay(-1),
    nextDay: () => stepDay(1),
    getDates: () => dates.slice(),
    onOmnibusRequest: fn => { if (typeof fn === "function") omnibusHandlers.add(fn); },
    setOmnibusState: nextState => {
      omnibusState = { ...omnibusState, ...nextState };
      draw();
    },
    markDaysRead: marked => {
      (marked || []).forEach(d => seen.add(d));
      draw();
    }
  };
}

