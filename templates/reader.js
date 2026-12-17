(() => {
  "use strict";
  const $ = (query, root = document) => root.querySelector(query);
  const $$ = (query, root = document) => Array.from(root.querySelectorAll(query));
  const root = document.documentElement;
  const connected = document.body.dataset.sample !== "1" && location.hostname === "127.0.0.1"
    && /^\/[a-f0-9]{48}\//.test(location.pathname);
  const reduced = matchMedia("(prefers-reduced-motion: reduce)");
  const moving = () => root.dataset.motion === "on" && !reduced.matches;
  const animated = () => moving() && !root.classList.contains("using-keys");
  const ease = getComputedStyle(root).getPropertyValue("--ease-out").trim();

  const preference = async (name, value) => {
    try { localStorage.setItem("qq-digest-" + name, value); } catch {}
    if (!connected) return;
    try {
      const response = await fetch("appearance", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name, value }), keepalive: true
      });
      if (!response.ok) throw new Error();
    } catch {
      const button = $("#" + name + "-toggle");
      if (button) button.title += " · 本次选择仅在当前窗口生效";
    }
  };
  document.addEventListener("pointerdown", () => root.classList.remove("using-keys"), true);
  document.addEventListener("keydown", () => root.classList.add("using-keys"), true);
  function animateIn(node, from, ms = 220) {
    if (!animated() || !node?.animate) return;
    node.getAnimations().filter(a => a.id === "reveal").forEach(a => a.cancel());
    node.animate([from, { opacity: 1, transform: "none" }], { duration: ms, easing: ease, id: "reveal" });
  }

  // Fly along the tangent of the route.
  const cover = $("#cover"), plane = $("#plane"), route = $("#route"), tail = $("#tail");
  const length = route ? route.getTotalLength() : 0;
  let frame = 0;
  function stopFlight() {
    cancelAnimationFrame(frame);
    if (plane) plane.setAttribute("opacity", "0");
    if (tail) tail.removeAttribute("d");
    $("#arrival")?.getAnimations().forEach(a => a.cancel());
  }
  function fly() {
    stopFlight();
    if (!route || !moving() || document.hidden || cover.hidden) return;
    const start = performance.now();
    const at = t => route.getPointAtLength(Math.max(0, Math.min(1, t)) * length);
    function step(now) {
      const t = Math.min(1, Math.max(0, (now - start) / 1850));
      const u = t * t * (3 - 2 * t);
      const p = at(u), q = at(u + .003);
      const angle = Math.atan2(q.y - p.y, q.x - p.x) * 180 / Math.PI;
      const size = .62 + .55 * Math.sin(Math.PI * t);
      plane.setAttribute("opacity", Math.min(1, t * 8, (1 - t) * 10));
      plane.setAttribute("transform", "translate(" + p.x + " " + p.y + ") rotate(" + angle + ") scale(" + size + ")");
      const path = [];
      for (let n = 0; n <= 32; n++) {
        const point = at(u - (32 - n) * .009 * Math.min(1, (1 - t) * 4));
        path.push((n ? "L" : "M") + point.x + " " + point.y);
      }
      tail.setAttribute("d", path.join(" "));
      if (t < 1) frame = requestAnimationFrame(step);
      else {
        tail.removeAttribute("d");
        $("#arrival")?.animate([
          { opacity: 0, scale: ".65" }, { opacity: 1, offset: .3 },
          { opacity: 0, scale: "1.65" }
        ], { duration: 460, easing: ease });
      }
    }
    frame = requestAnimationFrame(step);
  }

  const themeBtn = $("#theme-toggle"), motionBtn = $("#motion-toggle"), motionLabel = $("#motion-label");
  const courtCurtain = $("#court-curtain"), courtSkipBtn = $("#court-skip");
  const replayCourtBtn = $("#replay-court"), settingsReplayCourtBtn = $("#settings-replay-court");
  const courtTimers = [];
  let courtDeferVisibility = false;

  function clearCourtTimers() {
    while (courtTimers.length) clearTimeout(courtTimers.pop());
  }
  function isCourtActive() {
    return root.dataset.court === "opening" || root.dataset.court === "unlocking" || root.dataset.court === "parting";
  }
  function finalizeCourt(runFlight) {
    clearCourtTimers();
    delete root.dataset.court;
    if (courtCurtain) {
      courtCurtain.hidden = true;
      courtCurtain.setAttribute("aria-hidden", "true");
    }
    if (runFlight) fly();
  }
  function dismissCourt(instant = false) {
    if (!root.dataset.court) return;
    clearCourtTimers();
    if (instant || !moving()) {
      finalizeCourt(moving());
      return;
    }
    root.dataset.court = "skipping";
    fly();
    courtTimers.push(setTimeout(() => finalizeCourt(false), 185));
  }
  function openCourtGates() {
    if (root.dataset.court !== "opening") return;
    clearCourtTimers();
    root.dataset.court = "unlocking";
    courtTimers.push(setTimeout(() => {
      if (root.dataset.court !== "unlocking") return;
      root.dataset.court = "parting";
    }, 260));
    courtTimers.push(setTimeout(() => {
      if (root.dataset.court === "parting") fly();
    }, 480));
    courtTimers.push(setTimeout(() => {
      if (root.dataset.court === "parting") finalizeCourt(false);
    }, 1480));
  }
  function runCourtSequence() {
    clearCourtTimers();
    if (!courtCurtain || !moving()) {
      finalizeCourt(false);
      return;
    }
    courtCurtain.hidden = false;
    courtCurtain.removeAttribute("aria-hidden");
    root.dataset.court = "opening";
  }
  function playCourtIntro(forceHome = false) {
    if (!courtCurtain || !moving()) return;
    const settingsDialog = $("#settings-dialog");
    if (settingsDialog?.open) settingsDialog.close();
    if (forceHome && typeof openView === "function" && view !== "all") openView("all");
    stopFlight();
    clearCourtTimers();
    delete root.dataset.court;
    courtCurtain.hidden = false;
    void courtCurtain.offsetWidth;
    runCourtSequence();
  }

  courtSkipBtn?.addEventListener("click", e => {
    e.stopPropagation();
    dismissCourt(false);
  });
  courtCurtain?.addEventListener("click", e => {
    if (root.dataset.court === "opening" && !e.target.closest("#court-skip")) openCourtGates();
  });
  replayCourtBtn?.addEventListener("click", () => playCourtIntro(false));
  settingsReplayCourtBtn?.addEventListener("click", () => playCourtIntro(true));

  document.addEventListener("keydown", e => {
    if (!isCourtActive()) return;
    if (e.key === "Escape") {
      e.preventDefault();
      e.stopImmediatePropagation();
      dismissCourt(false);
    } else if (root.dataset.court === "opening" && (e.key === "Enter" || e.key === " ")) {
      e.preventDefault();
      e.stopImmediatePropagation();
      openCourtGates();
    }
  }, true);

  function syncTools() {
    if (themeBtn) themeBtn.title = root.dataset.theme === "dark" ? "切换到晨批宣纸" : "切换到墨玉夜批";
    if (motionBtn) {
      motionBtn.disabled = reduced.matches;
      motionBtn.title = reduced.matches ? "已跟随系统减少动态效果" : moving() ? "关闭动效" : "开启动效";
      motionBtn.setAttribute("aria-label", motionBtn.title);
      motionBtn.setAttribute("aria-pressed", String(moving()));
      if (motionLabel) motionLabel.textContent = reduced.matches ? "系统已减弱动效" : moving() ? "关闭动效" : "开启动效";
    }
    if (settingsReplayCourtBtn) settingsReplayCourtBtn.disabled = !moving();
  }
  function changeTheme() {
    root.dataset.theme = root.dataset.theme === "dark" ? "light" : "dark";
    preference("theme", root.dataset.theme);
    syncTools();
    if (themeBtn) animateIn(themeBtn, { opacity: .4, transform: "rotate(-42deg) scale(.82)" });
  }
  function triggerThemeToggle() {
    if (!animated() || !document.startViewTransition || !themeBtn) return changeTheme();
    const box = themeBtn.getBoundingClientRect();
    root.style.setProperty("--sun-x", box.left + box.width / 2 + "px");
    root.style.setProperty("--sun-y", box.top + box.height / 2 + "px");
    root.classList.add("changing-light");
    const transition = document.startViewTransition(changeTheme);
    transition.finished.finally(() => root.classList.remove("changing-light"));
  }
  themeBtn?.addEventListener("click", triggerThemeToggle);
  motionBtn?.addEventListener("click", () => {
    root.dataset.motion = moving() ? "off" : "on";
    root.dataset.motionChoice = root.dataset.motion;
    preference("motion", root.dataset.motion);
    syncTools();
    if (!moving()) {
      dismissCourt(true);
      stopFlight();
    } else if (animated()) fly();
  });
  reduced.addEventListener("change", () => {
    root.dataset.motion = reduced.matches ? "off" : root.dataset.motionChoice;
    if (reduced.matches) {
      dismissCourt(true);
      stopFlight();
    }
    syncTools();
  });
  $("#replay")?.addEventListener("click", fly);
  syncTools();
  let inView = true;
  function pauseScene() {
    const paused = document.hidden || !inView;
    cover.classList.toggle("paused", paused);
    if (paused) stopFlight();
    if (!document.hidden && courtDeferVisibility) {
      courtDeferVisibility = false;
      runCourtSequence();
    }
  }
  new IntersectionObserver(entries => { inView = entries[0].isIntersecting; pauseScene(); }).observe(cover);
  document.addEventListener("visibilitychange", pauseScene);
  if (root.dataset.court === "opening" && moving()) {
    if (document.hidden) courtDeferVisibility = true;
    else runCourtSequence();
  } else {
    finalizeCourt(false);
    fly();
  }

  // ---- Image verification helper (prevents blank gray boxes on master-detail swaps) ----
  function markImageExpired(trigger) {
    if (trigger.dataset.expiredMarked) return;
    trigger.dataset.expiredMarked = "1";
    trigger.disabled = trigger.hidden = true;
    const reason = document.createElement("span");
    reason.className = "media-missing";
    reason.textContent = "[图片不可用: 本地图片文件缺失]";
    trigger.after(reason);
  }
  function verifyImagesIn(container) {
    if (!container) return;
    $$(".media-trigger", container).forEach(trigger => {
      if (trigger.dataset.expiredMarked) return;
      const img = $("img", trigger);
      if (!img) return;
      if (img.complete) {
        if (!img.naturalWidth) markImageExpired(trigger);
      } else {
        img.decode?.().catch(() => {
          if (img.complete && !img.naturalWidth) markImageExpired(trigger);
        });
      }
    });
  }

  // ---- Navigation, Filters & Master-Detail Split-Pane ----
  const tabs = $$("[data-view-tab]"), zones = $$("[data-zone]"), cards = $$(".card");
  const masterItems = $$(".master-item");
  const masterByTarget = new Map(masterItems.map(btn => [btn.dataset.target, btn]));
  const cardById = new Map(cards.map(c => [c.id, c]));
  const shelf = $("#shared-chats"), shares = $$(".share-item");
  const cats = $$("[data-useful-cat]"), focuses = $$("[data-focus]");
  const group = $("#group-filter"), search = $("#search"), quiet = $("#quiet-details");
  const reset = $("#reset"), bar = $("#filters"), empty = $("#no-matches");
  const filterToggle = $("#filter-toggle"), steps = $(".item-steps", bar);
  const itemIndex = $("#item-index");
  filterToggle.addEventListener("click", () => {
    filterToggle.setAttribute("aria-expanded", String(filterToggle.getAttribute("aria-expanded") !== "true"));
  });
  let view = "all", category = "all", focus = "all";
  const sections = $$(".view-tabs [data-view-tab]").map(b => b.dataset.viewTab);
  const otherResults = $("#search-other");
  const stories = ["useful", "fun"];
  const activeByKind = {
    useful: cards.find(c => c.dataset.kind === "useful") || null,
    fun: cards.find(c => c.dataset.kind === "fun") || null
  };

  const fold = text => text.normalize("NFKC").toLocaleLowerCase().replace(/\s+/g, " ");
  const index = cards.map(card => ({
    card,
    master: masterByTarget.get(card.id) || null,
    text: fold($$(".meta,h3,.card-summary,.due,.actions,.resource,.punchline,figcaption,.thread", card)
      .map(n => n.textContent + " " + (n.href || "")).join(" ")),
    quote: $(".quote-drawer", card),
    hasImage: !!$(".media-trigger", card)
  }));

  function showSelection(kind) {
    const item = masterByTarget.get(activeByKind[kind]?.id);
    if (item?.getClientRects().length) item.scrollIntoView({ block: "nearest", behavior: "instant" });
  }

  function selectCard(card, { scrollList = false, focusCard = false } = {}) {
    if (!card) return;
    const kind = card.dataset.kind;
    const split = card.closest(".split-pane");
    if (!split) return;
    $$(".detail-pane > .card.is-active", split).forEach(c => c.classList.remove("is-active"));
    $$(".master-list > .master-item.is-active", split).forEach(m => {
      m.classList.remove("is-active");
      m.setAttribute("aria-selected", "false");
    });
    card.classList.add("is-active");
    activeByKind[kind] = card;

    const master = masterByTarget.get(card.id);
    if (master) {
      master.classList.add("is-active");
      master.setAttribute("aria-selected", "true");
      if (scrollList) showSelection(kind);
      if (document.activeElement?.matches(".master-item")) master.focus({ preventScroll: true });
    }
    const detailPane = $(".detail-pane", split);
    if (detailPane) detailPane.scrollTop = 0;
    updatePosition(kind);
    verifyImagesIn(card);
    if (search.value && kind === view) markSearch(fold(search.value).trim().split(" ").filter(Boolean));
    if (focusCard) card.focus({ preventScroll: true });
    animateIn(card, { opacity: .65, transform: "translateY(4px)" }, 150);
  }

  masterItems.forEach(item => {
    item.addEventListener("click", () => {
      const card = cardById.get(item.dataset.target);
      if (card) {
        selectCard(card);
        remember(card.id);
      }
    });
  });

  function getActiveCard() {
    const v4Card = v4Api?.getActiveCard?.();
    if (v4Card && !v4Card.closest("[hidden]")) return v4Card;
    const card = activeByKind[view];
    return card && !card.closest("[hidden]") ? card : null;
  }
  function visibleItems(kind) {
    return masterItems.filter(m => m.dataset.kind === kind && !m.hidden);
  }
  function updatePosition(kind) {
    const pool = visibleItems(kind);
    steps.hidden = pool.length < 2;
    itemIndex.value = activeByKind[kind]?.id || "";
    $(".item-position", steps).textContent = (pool.indexOf(masterByTarget.get(activeByKind[kind]?.id)) + 1) + " / " + pool.length;
  }
  function stepStoryCard(delta) {
    if (v4Api?.stepActiveItem?.(delta)) return;
    if (!getActiveCard()) return;
    const pool = visibleItems(view);
    if (pool.length < 2) return;
    const cur = pool.findIndex(m => m.classList.contains("is-active"));
    const target = cardById.get(pool[(cur + delta + pool.length) % pool.length].dataset.target);
    selectCard(target, { scrollList: true });
    remember(target.id);
  }
  $$("[data-item-step]").forEach(b => b.addEventListener("click", () => stepStoryCard(Number(b.dataset.itemStep))));
  itemIndex.addEventListener("change", () => {
    const card = cardById.get(itemIndex.value);
    if (!card || card.hidden || card.dataset.kind !== view) return;
    selectCard(card, { scrollList: true, focusCard: true });
    remember(card.id);
  });

  function markPressed(nodes, key, value) {
    nodes.forEach(b => b.setAttribute("aria-pressed", String(b.dataset[key] === value)));
  }
  function moveIndicator() {
    const tab = tabs.find(b => b.dataset.viewTab === view);
    $(".tab-indicator").hidden = !sections.includes(view);
    if (tab && sections.includes(view)) $(".tab-indicator").style.transform =
      "translateX(" + tab.offsetLeft + "px) scaleX(" + tab.offsetWidth / 28 + ")";
  }
  function progress() {
    const pane = $("[data-zone]:not([hidden]) .detail-pane");
    const scroller = pane && pane.clientHeight && pane.scrollHeight > pane.clientHeight ? pane : document.scrollingElement;
    const limit = scroller.scrollHeight - scroller.clientHeight;
    $("#reading-progress").style.transform = "scaleX(" + (limit > 0 ? Math.min(1, scroller.scrollTop / limit) : 0) + ")";
  }
  document.addEventListener("scroll", progress, { passive: true, capture: true });
  new ResizeObserver(() => {
    moveIndicator();
    progress();
    if (stories.includes(view)) showSelection(view);
  }).observe(document.body);
  document.fonts?.ready.then(moveIndicator);

  function clearFilters() {
    filterToggle.setAttribute("aria-expanded", "false");
    category = focus = "all";
    search.value = group.value = "";
  }

  function markSearch(words) {
    if (!window.CSS?.highlights || !window.Highlight) return;
    CSS.highlights.delete("matches");
    if (!words.length) return;
    const hits = new Highlight();
    for (const nodeRoot of [...cards, ...masterItems, ...shares]) {
      if (nodeRoot.hidden || nodeRoot.closest("[hidden]")) continue;
      if (nodeRoot.classList.contains("card") && !nodeRoot.classList.contains("is-active")) continue;
      const walker = document.createTreeWalker(nodeRoot, NodeFilter.SHOW_TEXT);
      while (walker.nextNode()) {
        const node = walker.currentNode;
        if (node.parentElement.closest(".feedback,.comments")) continue;
        const line = node.textContent.toLocaleLowerCase();
        for (const word of words) {
          let i = line.indexOf(word);
          while (i >= 0 && i + word.length <= node.length) {
            const range = new Range();
            range.setStart(node, i);
            range.setEnd(node, i + word.length);
            hits.add(range);
            i = line.indexOf(word, i + word.length);
          }
        }
      }
    }
    CSS.highlights.set("matches", hits);
  }

  function apply(autoMatch = false) {
    const words = fold(search.value).trim().split(" ").filter(Boolean);
    const narrowed = words.length || group.value || focus !== "all";
    const filtering = narrowed || category !== "all";
    const counts = { useful: 0, fun: 0 };
    for (const { card, master, text, quote, hasImage } of index) {
      const data = card.dataset;
      const matches = (!group.value || data.group === group.value)
        && (data.kind !== "useful" || category === "all" || data.category === category)
        && (focus === "all" || (focus === "image" ? hasImage : data[focus] === "1"))
        && words.every(w => text.includes(w));
      card.hidden = !matches;
      if (master) master.hidden = !matches;
      if (matches) counts[data.kind]++;
      if (quote && matches && words.length && words.some(w => fold(quote.textContent).includes(w))) {
        quote.open = true;
      }
    }

    let shareCount = 0;
    if (shelf) {
      for (const panel of shares) {
        const match = (focus === "share" || focus === "all")
          && (!group.value || panel.dataset.group === group.value) && words.every(w => fold(panel.textContent).includes(w));
        panel.hidden = !match;
        if (match) shareCount++;
        if (match && words.length && !panel.open) {
          panel.open = true;
          panel.dataset.bySearch = "1";
        } else if ((!match || !words.length) && panel.dataset.bySearch) {
          panel.open = false;
          delete panel.dataset.bySearch;
        }
      }
      const hasFootnote = !!$(".share-footnote", shelf);
      // The toolbar is the single entry point when a story is already on screen.
      shelf.hidden = shareCount ? !!counts.fun && !words.length : !hasFootnote || !!filtering;
      const countSpan = $("summary span", shelf);
      if (countSpan) countSpan.textContent = shareCount + " 份";
      if (shareCount && (words.length || !counts.fun)) {
        if (!shelf.open) shelf.dataset.bySearch = "1";
        shelf.open = true;
      } else if (shelf.dataset.bySearch) {
        shelf.open = false;
        delete shelf.dataset.bySearch;
      }
    }

    const hits = { useful: counts.useful, fun: counts.fun + shareCount };
    if (autoMatch && words.length && !hits[view]) {
      view = stories.find(kind => hits[kind]) || (stories.includes(view) ? view : "useful");
    }
    const storyView = stories.includes(view);
    const other = view === "useful" ? "fun" : "useful";
    otherResults.hidden = !storyView || !words.length || !hits[other];
    otherResults.dataset.kind = other;
    otherResults.textContent = (other === "fun" ? "趣闻" : "正事") + "另有 " + hits[other] + " 条 →";
    bar.hidden = !storyView || (!cards.length && !shares.length && !words.length);
    empty.hidden = !storyView || !filtering || !!hits[view];
    reset.hidden = !filtering;
    const total = cards.filter(card => card.dataset.kind === view).length;
    $("#result-count").textContent = storyView && filtering ? "找到 " + counts[view] + " / " + total + " 条" : "";
    if (view === "fun" && shareCount && filtering) $("#result-count").textContent =
      (counts.fun ? "找到 " + counts.fun + " 条 · " : "") + shareCount + " 份转发";

    document.body.dataset.view = view;
    cover.hidden = view !== "all";
    zones.forEach(z => {
      const name = z.dataset.zone;
      z.hidden = name !== view;
      if (z.hidden || !stories.includes(name)) return;
      const onlyShares = name === "fun" && shareCount && !counts.fun;
      const v4Split = $("[data-v4-split]", z);
      const split = $("[data-split]", z);
      if (split) split.hidden = !counts[name] || (!!v4Split && !v4Split.hidden);
      const placeholder = $(".empty", z);
      if (placeholder) placeholder.hidden = !!filtering || !!onlyShares;
      $(".zone-count", z).textContent = onlyShares ? shareCount : counts[name];
      if (name === "fun") $("h2", z).textContent = onlyShares ? "聊天记录" : "坊间趣闻";
      itemIndex.replaceChildren(...visibleItems(name).map((item, i) =>
        new Option((i + 1) + ". " + $(".master-title", item).textContent, item.dataset.target)));
      if (counts[name] && activeByKind[name]?.hidden) {
        selectCard(cards.find(c => c.dataset.kind === name && !c.hidden));
      }
      updatePosition(name);
      showSelection(name);
    });
    if (view === "quiet" && quiet) quiet.open = true;
    markPressed(tabs, "viewTab", view);
    markPressed(cats, "usefulCat", category);
    markPressed(focuses, "focus", focus);
    markSearch(words);
    moveIndicator();
    progress();
  }

  function remember(id) {
    const hash = id ? "#" + encodeURIComponent(id) : "";
    if (location.hash !== hash) history.replaceState(null, "", location.pathname + location.search + hash);
  }
  function openView(next, clear = true) {
    if (clear) clearFilters();
    view = next;
    apply();
    remember(view === "all" ? "" : "zone-" + view);
    window.scrollTo(0, 0);
    const section = zones.find(z => !z.hidden);
    if (section) {
      animateIn(section, { opacity: .7, transform: "translateY(4px)" }, 175);
      verifyImagesIn(section);
    }
  }
  function stepSection(delta) {
    const index = sections.indexOf(view);
    const next = index < 0 ? 0 : (index + delta + sections.length) % sections.length;
    openView(sections[next]);
    if (root.classList.contains("using-keys")) tabs.find(b => b.dataset.viewTab === view)?.focus({ preventScroll: true });
  }
  tabs.forEach(b => b.addEventListener("click", () => openView(b.dataset.viewTab)));
  $$("[data-step]").forEach(b => b.addEventListener("click", () => stepSection(Number(b.dataset.step))));
  $$("[data-open]").forEach(b => b.addEventListener("click", () => openView(b.dataset.open)));
  otherResults.addEventListener("click", () => openView(otherResults.dataset.kind, false));
  $("#home").addEventListener("click", e => { e.preventDefault(); openView("all"); });
  $(".open-mail").addEventListener("click", e => { e.preventDefault(); openView("inbox"); });

  let v4Api = null;
  function searchChanged() {
    if (v4Api?.handleSearchInput?.()) return;
    apply(true);
    remember(view === "all" ? "" : "zone-" + view);
    window.scrollTo(0, 0);
  }
  search.addEventListener("input", searchChanged);
  group.addEventListener("change", searchChanged);
  cats.forEach(b => b.addEventListener("click", () => {
    filterToggle.setAttribute("aria-expanded", "false");
    category = b.dataset.usefulCat;
    apply();
    remember(getActiveCard()?.id || "zone-useful");
    animateIn($("#zone-useful .split-pane"), { opacity: .6, transform: "translateY(4px)" }, 160);
  }));
  function setFocus(next) {
    filterToggle.setAttribute("aria-expanded", "false");
    focus = next;
    if (focus === "share" && view === "useful") view = "fun";
    if (["notice", "resources"].includes(focus) && view === "fun") view = "useful";
    category = "all";
    apply();
    remember("zone-" + view);
    window.scrollTo(0, 0);
  }
  focuses.forEach(b => b.addEventListener("click", () => setFocus(b.dataset.focus)));
  $("#focus-notices")?.addEventListener("click", () => {
    view = "useful";
    setFocus("notice");
  });
  $$(".clear").forEach(b => b.addEventListener("click", () => {
    clearFilters();
    apply();
    remember(getActiveCard()?.id || "zone-" + view);
    window.scrollTo(0, 0);
  }));

  let arrivedTimer;
  function jump(card) {
    if (!card) return;
    clearFilters();
    if (!card.classList.contains("card")) {
      const zone = card.closest("[data-zone]");
      if (zone) openView(zone.dataset.zone);
      card.scrollIntoView({ block: "nearest" });
      return;
    }
    const zone = card.closest("[data-zone]");
    const v4Split = zone ? $("[data-v4-split]", zone) : null;
    const rawSplit = zone ? $("[data-split]", zone) : null;
    if (v4Split && !v4Split.hidden) {
      v4Split.hidden = true;
      if (rawSplit) rawSplit.hidden = false;
    }
    view = card.dataset.kind;
    apply();
    selectCard(card, { scrollList: true, focusCard: true });
    $(".card.arrived")?.classList.remove("arrived");
    clearTimeout(arrivedTimer);
    card.classList.add("arrived");
    arrivedTimer = setTimeout(() => card.classList.remove("arrived"), 2200);
    remember(card.id);
  }
  $$("[data-jump-zone]").forEach(a => a.addEventListener("click", e => {
    if (e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return;
    e.preventDefault();
    jump(document.getElementById(a.hash.slice(1)));
  }));

  let deck = [];
  $("#shuffle")?.addEventListener("click", () => {
    if (!deck.length) deck = cards.slice();
    jump(deck.splice(Math.floor(Math.random() * deck.length), 1)[0]);
  });

  function restoreLocation() {
    let id;
    try { id = decodeURIComponent(location.hash.slice(1)); } catch { id = ""; }
    const target = document.getElementById(id);
    if (target?.classList.contains("card")) jump(target);
    else if (target && !target.dataset.zone && target.closest("[data-zone]")) jump(target);
    else openView(target?.dataset.zone || "all");
  }
  if (location.hash) restoreLocation();
  else apply();
  window.addEventListener("hashchange", restoreLocation);

  const calendarApi = setupCalendar({ connected, animateIn });
  const feedbackApi = setupFeedback({
    cards, openView, jump, animateIn, animated, connected,
    onToggleTheme: triggerThemeToggle
  });

  // Native details smooth toggle (supports dynamically rendered details)
  function bindDetailsToggle(container = document) {
    $$("details", container).forEach(box => {
      if (box.dataset.detailsBound) return;
      const summary = box.querySelector(":scope > summary");
      if (!summary) return;
      box.dataset.detailsBound = "1";
      let animation, expanding;
      summary.addEventListener("click", e => {
        e.stopPropagation();
        delete box.dataset.bySearch;
        const height = box.getBoundingClientRect().height;
        const expand = animation ? !expanding : !box.open;
        animation?.cancel();
        animation = null;
        box.style.overflow = "";
        if (!animated() || !box.animate || !e.detail) {
          requestAnimationFrame(() => {
            if (box.open) verifyImagesIn(box);
          });
          return;
        }
        e.preventDefault();
        expanding = expand;
        box.open = expand;
        const end = box.getBoundingClientRect().height;
        box.open = true;
        box.style.overflow = "hidden";
        animation = box.animate([{ height: height + "px" }, { height: end + "px" }],
          { duration: expand ? 215 : 165, easing: ease });
        animation.onfinish = () => {
          box.open = expand;
          box.style.overflow = "";
          animation = null;
          if (expand) verifyImagesIn(box);
        };
      });
    });
  }
  bindDetailsToggle(document);

  // Chat pop-out & reply scroll (event delegation for dynamic rooms)
  const chat = $("#chat-window");
  let restoreRoom;
  let locateTimer;
  document.addEventListener("click", e => {
    const pop = e.target.closest(".chat-pop");
    if (pop) {
      const room = pop.closest(".chat-room");
      const list = room ? $(".thread", room) : null;
      if (!room || !list) return;
      const anchor = document.createElement("div"), offset = list.scrollTop;
      anchor.style.height = room.offsetHeight + "px";
      room.replaceWith(anchor);
      chat.append(room);
      chat.showModal();
      list.scrollTop = offset;
      list.focus({ preventScroll: true });
      animateIn(room, { opacity: .35, transform: "translateY(8px) scale(.985)" }, 200);
      restoreRoom = () => {
        const scroll = list.scrollTop;
        anchor.replaceWith(room);
        list.scrollTop = scroll;
        pop.focus({ preventScroll: true });
      };
      return;
    }
    if (e.target.closest(".chat-close")) {
      chat.close();
      return;
    }
    const link = e.target.closest("[data-parent]");
    if (link) {
      const room = link.closest(".chat-room");
      if (!room) return;
      const targetTurn = $('[data-turn="' + link.dataset.parent + '"]', room);
      if (!targetTurn) return;
      $(".located", room)?.classList.remove("located");
      clearTimeout(locateTimer);
      targetTurn.scrollIntoView({ block: "center", behavior: animated() ? "smooth" : "instant" });
      targetTurn.classList.add("located");
      locateTimer = setTimeout(() => targetTurn.classList.remove("located"), 1800);
    }
  });
  chat.addEventListener("click", e => { if (e.target === chat) chat.close(); });
  chat.addEventListener("close", () => { restoreRoom?.(); restoreRoom = null; });

  // Lightbox & eager image error handling (event delegation for dynamic triggers)
  const dialog = $("#lightbox"), image = $("#lb-img"), caption = $("#lb-caption");
  const close = $("#lb-close"), prev = $("#lb-prev"), next = $("#lb-next");
  let photos = [], photoIndex = 0, returnTo;
  function showPhoto(i) {
    photoIndex = (i + photos.length) % photos.length;
    const picture = photos[photoIndex].dataset;
    image.src = picture.lightboxSrc;
    image.alt = picture.lightboxCaption;
    caption.textContent = (photoIndex + 1) + " / " + photos.length + "　" + picture.lightboxSource + " · " + image.alt;
    prev.hidden = next.hidden = photos.length < 2;
    if (!dialog.open) dialog.showModal();
    animateIn(image, { transform: "scale(.955)", opacity: .4 });
  }
  document.addEventListener("click", e => {
    const trigger = e.target.closest(".media-trigger");
    if (!trigger || trigger.disabled) return;
    returnTo = trigger;
    const visible = $$(".media-trigger", chat.open ? chat : document).filter(el => el.getClientRects().length && !el.disabled);
    photos = Array.from(new Map(visible.map(el => [el.dataset.lightboxSrc, el])).values());
    const i = photos.findIndex(el => el.dataset.lightboxSrc === trigger.dataset.lightboxSrc);
    if (i !== -1) {
      photos[i] = trigger;
      showPhoto(i);
    }
  });
  function bindImageErrors(container = document) {
    $$(".media-trigger img", container).forEach(thumbnail => {
      if (thumbnail.dataset.errBound) return;
      thumbnail.dataset.errBound = "1";
      const trigger = thumbnail.closest(".media-trigger");
      if (!trigger) return;
      if (thumbnail.complete && !thumbnail.naturalWidth) markImageExpired(trigger);
      else thumbnail.addEventListener("error", () => markImageExpired(trigger), { once: true });
    });
  }
  bindImageErrors(document);
  next.addEventListener("click", () => showPhoto(photoIndex + 1));
  prev.addEventListener("click", () => showPhoto(photoIndex - 1));
  close.addEventListener("click", () => dialog.close());
  dialog.addEventListener("click", e => { if (e.target === dialog) dialog.close(); });
  dialog.addEventListener("close", () => {
    image.removeAttribute("src");
    returnTo?.focus({ preventScroll: true });
  });

  // Customizable global keyboard shortcuts
  document.addEventListener("keydown", e => {
    if (e.defaultPrevented || e.isComposing || e.altKey || e.ctrlKey || e.metaKey) return;
    if (feedbackApi.isRecordingShortcut()) return;
    if (dialog.open) {
      if (e.key === "ArrowLeft") showPhoto(photoIndex - 1);
      if (e.key === "ArrowRight") showPhoto(photoIndex + 1);
      return;
    }
    if (root.dataset.court === "opening" || root.dataset.court === "unlocking" || chat.open || feedbackApi.isSettingsOpen() || $("#topic-merge-dialog")?.open || !$("#calendar-panel").hidden || $("#generation-note:popover-open")) return;
    if (e.key === "Escape" && e.target === search) {
      e.preventDefault();
      search.value = "";
      search.blur();
      apply();
      return;
    }
    if (e.target.closest("input,textarea,select,[contenteditable]")) return;

    const key = /^[A-Z]$/.test(e.key) ? e.key.toLowerCase() : e.key;
    const sc = feedbackApi.getShortcuts();

    if (e.repeat && ![sc.next_item, sc.prev_item].includes(key)) return;
    if (key === sc.prev_section || key === sc.next_section) {
      e.preventDefault();
      stepSection(key === sc.prev_section ? -1 : 1);
    } else if (key === sc.open_search) {
      e.preventDefault();
      search.focus();
      search.select();
    } else if (key === sc.open_settings) {
      e.preventDefault();
      feedbackApi.openSettings("shortcuts");
    } else if (key === sc.toggle_theme) {
      e.preventDefault();
      triggerThemeToggle();
    } else if (key === sc.prev_day) {
      e.preventDefault();
      calendarApi.prevDay();
    } else if (key === sc.next_day) {
      e.preventDefault();
      calendarApi.nextDay();
    } else if (key === sc.next_item || key === sc.prev_item) {
      e.preventDefault();
      const delta = key === sc.next_item ? 1 : -1;
      if (view === "inbox") feedbackApi.stepInbox(delta);
      else stepStoryCard(delta);
    } else if ([sc.toggle_save, sc.toggle_like, sc.toggle_dislike, sc.open_comment].includes(key)) {
      const act = key === sc.toggle_like ? "like" : key === sc.toggle_dislike ? "dislike"
        : key === sc.open_comment ? "comment" : "save";
      if (view === "inbox") {
        const button = $('.inbox-item.is-focused:not([hidden]) [data-review="' + act + '"]');
        if (button) {
          e.preventDefault();
          button.click();
        }
        return;
      }
      const activeCard = getActiveCard();
      if (!activeCard) return;
      const button = $('[data-act="' + act + '"]', activeCard);
      if (!button) return;
      e.preventDefault();
      if (act === "comment" && button.getAttribute("aria-expanded") === "true") {
        $("textarea", activeCard)?.focus();
      } else button.click();
    } else if (key === sc.confirm_notice) {
      if (feedbackApi.triageFocused("confirm")) e.preventDefault();
    } else if (key === sc.dismiss_notice) {
      if (feedbackApi.triageFocused("dismiss")) e.preventDefault();
    }
  });

  if (typeof setupV4Workspace === "function") {
    v4Api = setupV4Workspace({
      connected,
      day: document.body.dataset.day,
      openView,
      getView: () => view,
      jump,
      apply,
      animateIn,
      animated,
      verifyImagesIn,
      bindDetailsToggle,
      bindImageErrors,
      feedbackApi,
      calendarApi
    });
  }
})();
