"use strict";
function setupV4Workspace(ctx) {
  const {
    connected,
    day,
    openView,
    getView,
    jump,
    apply,
    animateIn,
    verifyImagesIn,
    bindDetailsToggle,
    bindImageErrors,
    feedbackApi,
    calendarApi
  } = ctx;

  const $ = (q, root = document) => root.querySelector(q);
  const $$ = (q, root = document) => Array.from(root.querySelectorAll(q));

  function el(tagName, text, cls) {
    const node = document.createElement(tagName);
    if (text !== undefined && text !== null) node.textContent = String(text);
    if (cls) node.className = cls;
    return node;
  }

  function svgIcon(name, cls = "") {
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("class", cls ? "icon " + cls : "icon");
    svg.setAttribute("aria-hidden", "true");
    svg.setAttribute("focusable", "false");
    const use = document.createElementNS("http://www.w3.org/2000/svg", "use");
    use.setAttribute("href", "#i-" + name);
    svg.append(use);
    return svg;
  }

  function isSafeHref(url) {
    return typeof url === "string" && /^https?:\/\//i.test(url.trim());
  }

  // Offline file:// mode: keep v4 chrome hidden and degrade gracefully to v3.
  if (!connected) {
    return {
      handleSearchInput: () => false,
      getActiveCard: () => null,
      stepActiveItem: () => false
    };
  }

  // Reveal connected-only v4 controls.
  $$("[data-scope-strip]").forEach(n => { n.hidden = false; });
  $$('[data-saved-tab="resources"], [data-saved-tab="topics"]').forEach(n => { n.hidden = false; });

  const state = {
    clusterEnabled: true,
    zoneScope: "current",
    zoneStart: "",
    zoneEnd: "",
    omnibus: null,
    clustersByKind: { useful: [], fun: [] },
    clusterStats: null,
    activeClusterId: { useful: "", fun: "" },
    search: {
      scope: "current",
      type: "all",
      view: "topic",
      start: "",
      end: "",
      results: null,
      activeIdx: 0
    },
    savedTab: "saved",
    resources: {
      type: "all",
      group: "",
      start: "",
      end: "",
      sort: "time",
      data: null,
      activeIdx: 0
    },
    topics: {
      filter: "all",
      data: null
    }
  };

  // ---- Shared JSON fetch helper ----
  async function apiGet(url) {
    const res = await fetch(url, { cache: "no-store" });
    if (!res.ok) throw new Error("HTTP " + res.status);
    return res.json();
  }

  async function apiPost(url, payload) {
    const res = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload)
    });
    if (!res.ok) throw new Error("HTTP " + res.status);
    return res.json();
  }

  // ---- Safe .chat-room fragment parser (from trusted local ReaderServer HTML) ----
  function parseTrustedChatHtml(html) {
    if (!html || typeof html !== "string") return null;
    const tpl = document.createElement("template");
    tpl.innerHTML = html;
    const room = tpl.content.querySelector(".chat-room");
    return room || null;
  }

  // ---- 1. Clustered Topic Master-Detail View ----
  function buildClusterMasterItem(cluster, kind, isActive) {
    const btn = el("button", undefined, "master-item v4-master-item"
      + (cluster.is_notice ? " is-priority" : "")
      + (isActive ? " is-active" : ""));
    btn.type = "button";
    btn.setAttribute("role", "option");
    btn.setAttribute("aria-selected", String(isActive));
    btn.dataset.clusterId = cluster.topic_id;
    btn.dataset.kind = kind;
    btn.dataset.category = cluster.category || "tech_tool";

    const meta = el("span", undefined, "master-meta");
    if (kind === "useful" && cluster.importance && cluster.importance !== "reference") {
      meta.append(el("b", cluster.importance_label || cluster.importance, "level " + cluster.importance));
    }
    meta.append(el("span", cluster.category_label || cluster.category || "话题", "category"));
    if (cluster.needs_reply) {
      meta.append(el("span", "点名待复", "badge-reply"));
    }
    const trackState = cluster.tracking?.display_state || "none";
    if (trackState === "updated") {
      meta.append(el("span", "今日更新", "v4-badge-track is-updated"));
    } else if (trackState === "tracking") {
      meta.append(el("span", "追踪中", "v4-badge-track"));
    }
    const timeLabel = cluster.first_day && cluster.last_day && cluster.first_day !== cluster.last_day
      ? cluster.first_day.slice(5) + " ~ " + cluster.last_day.slice(5)
      : (cluster.last_day || day).slice(5);
    meta.append(el("time", timeLabel));

    const title = el("strong", cluster.title, "master-title");
    const teaser = el("span", cluster.composite_summary || "", "master-teaser");

    const foot = el("span", undefined, "master-foot");
    const countsText = (cluster.group_count || 1) + " 个群 · "
      + (cluster.record_count || 1) + " 份记录"
      + (cluster.image_count ? " · " + cluster.image_count + " 张图片" : "");
    foot.append(el("span", countsText, "v4-master-counts"));
    if (cluster.tracking?.has_new_progress || (cluster.today_progress && cluster.today_progress.length && cluster.days?.length > 1)) {
      foot.append(el("span", "今日新增", "v4-new-hint"));
    }
    if (cluster.deadline_text) {
      const due = el("span", undefined, "master-due");
      due.append(svgIcon("clock"), " " + cluster.deadline_text);
      foot.append(due);
    }

    btn.append(meta, title, teaser, foot);
    return btn;
  }

  function renderClusterFeedbackBar(card, cluster) {
    const key = cluster.primary_entry_key || cluster.sources?.[0]?.entry_key || cluster.topic_id;
    const snap = {
      key,
      day: cluster.primary_day || cluster.last_day || day,
      anchor: cluster.primary_anchor || ("useful-" + key),
      kind: cluster.kind || "useful",
      group: cluster.groups?.[0] || "",
      category: cluster.category || "tech_tool",
      title: cluster.title,
      name: cluster.sources?.[0]?.chat_name || ""
    };

    const bar = el("div", undefined, "feedback v4-cluster-feedback");
    bar.setAttribute("role", "group");
    bar.setAttribute("aria-label", "批阅与话题操作");

    const likeBtn = el("button", undefined, "");
    likeBtn.type = "button";
    likeBtn.dataset.act = "like";
    likeBtn.append(svgIcon("like"), el("span", "赏"));

    const dislikeBtn = el("button", undefined, "");
    dislikeBtn.type = "button";
    dislikeBtn.dataset.act = "dislike";
    dislikeBtn.append(svgIcon("like"), el("span", "退"));

    const saveBtn = el("button", undefined, "");
    saveBtn.type = "button";
    saveBtn.dataset.act = "save";
    saveBtn.append(svgIcon("save"), el("span", "藏"));

    const followBtn = el("button", undefined, "v4-follow-btn");
    followBtn.type = "button";
    const isFollowed = cluster.tracking?.status === "tracking";
    followBtn.setAttribute("aria-pressed", String(isFollowed));
    followBtn.textContent = isFollowed ? "已追踪" : "追踪话题";

    const overflowWrap = el("div", undefined, "v4-overflow-wrap");
    const moreBtn = el("button", undefined, "v4-more-btn");
    moreBtn.type = "button";
    moreBtn.setAttribute("aria-expanded", "false");
    moreBtn.setAttribute("aria-label", "更多话题操作");
    moreBtn.append(svgIcon("dots"));

    const menu = el("div", undefined, "v4-overflow-menu");
    menu.hidden = true;
    if (cluster.can_split && cluster.sources?.length > 1) {
      const splitBtn = el("button", "拆分话题");
      splitBtn.type = "button";
      splitBtn.addEventListener("click", async () => {
        menu.hidden = true;
        moreBtn.setAttribute("aria-expanded", "false");
        await handleSplitTopic(cluster);
      });
      menu.append(splitBtn);
    }
    const mergeBtn = el("button", "合并话题");
    mergeBtn.type = "button";
    mergeBtn.addEventListener("click", () => {
      menu.hidden = true;
      moreBtn.setAttribute("aria-expanded", "false");
      openMergeModal(cluster);
    });
    menu.append(mergeBtn);
    overflowWrap.append(moreBtn, menu);

    moreBtn.addEventListener("click", e => {
      e.stopPropagation();
      const open = menu.hidden;
      $$(".v4-overflow-menu").forEach(m => { m.hidden = true; });
      menu.hidden = !open;
      moreBtn.setAttribute("aria-expanded", String(open));
    });

    const commentBtn = el("button", undefined, "");
    commentBtn.type = "button";
    commentBtn.dataset.act = "comment";
    commentBtn.setAttribute("aria-expanded", "false");
    commentBtn.append(svgIcon("note"), el("span", "朱批"));

    bar.append(likeBtn, dislikeBtn, saveBtn, followBtn, overflowWrap, commentBtn);

    const commentsPanel = el("div", undefined, "comments");
    commentsPanel.hidden = true;
    const commentList = el("div", undefined, "comment-list");
    const form = document.createElement("form");
    const ta = document.createElement("textarea");
    ta.maxLength = 600;
    ta.rows = 2;
    ta.placeholder = "写下朱批或给 AI 的旨意";
    ta.required = true;
    const subLine = el("div", undefined, "submit-line");
    subLine.append(el("small", "仅自己可见 · Ctrl + Enter 落笔"));
    const subBtn = el("button");
    subBtn.type = "submit";
    subBtn.append(svgIcon("send"), " 落笔朱批");
    form.append(ta, subLine);
    subLine.append(subBtn);
    commentsPanel.append(commentList, form);

    function syncFeedbackState() {
      const rec = feedbackApi?.getRecord?.(key);
      likeBtn.setAttribute("aria-pressed", String(rec?.vote === 1));
      likeBtn.querySelector("span").textContent = rec?.vote === 1 ? "已赏" : "赏";
      dislikeBtn.setAttribute("aria-pressed", String(rec?.vote === -1));
      dislikeBtn.querySelector("span").textContent = rec?.vote === -1 ? "已退" : "退";
      saveBtn.setAttribute("aria-pressed", String(!!rec?.saved));
      saveBtn.querySelector("span").textContent = rec?.saved ? "已藏" : "藏";
      const count = rec?.comments?.length || 0;
      commentBtn.querySelector("span").textContent = count ? "朱批 " + count : "朱批";
      commentList.replaceChildren();
      (rec?.comments || []).forEach((c, idx) => {
        const blk = el("div", undefined, "comment");
        const meta = el("div", undefined, "comment-meta");
        const stamp = new Date(c.at).toLocaleString("zh-CN", { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" });
        const rm = el("button", "删除");
        rm.type = "button";
        rm.addEventListener("click", () => feedbackApi?.deleteCommentSnapshot?.(snap, idx));
        meta.append(el("span", "朱批　" + stamp), rm);
        blk.append(meta, el("p", c.text));
        commentList.append(blk);
      });
    }
    syncFeedbackState();
    card._syncFeedback = syncFeedbackState;

    likeBtn.addEventListener("click", () => feedbackApi?.toggleVoteSnapshot?.(snap, 1));
    dislikeBtn.addEventListener("click", () => feedbackApi?.toggleVoteSnapshot?.(snap, -1));
    saveBtn.addEventListener("click", () => feedbackApi?.toggleSaveSnapshot?.(snap));
    commentBtn.addEventListener("click", () => {
      commentsPanel.hidden = !commentsPanel.hidden;
      commentBtn.setAttribute("aria-expanded", String(!commentsPanel.hidden));
      if (!commentsPanel.hidden) ta.focus();
    });
    ta.addEventListener("keydown", e => {
      if (e.key === "Escape") {
        e.preventDefault();
        ta.blur();
        return;
      }
      if (!e.isComposing && e.key === "Enter" && (e.ctrlKey || e.metaKey)) {
        e.preventDefault();
        form.requestSubmit();
      }
    });
    form.addEventListener("submit", async e => {
      e.preventDefault();
      const text = ta.value.trim();
      if (!text) return;
      if (await feedbackApi?.addCommentSnapshot?.(snap, text)) ta.value = "";
    });

    followBtn.addEventListener("click", async () => {
      const nextAction = cluster.tracking?.status === "tracking" ? "unfollow" : "follow";
      try {
        const res = await apiPost("topics/follow", {
          topic_id: cluster.topic_id,
          action: nextAction,
          title: cluster.title
        });
        cluster.tracking = res.tracking || {
          status: nextAction === "follow" ? "tracking" : "none",
          display_state: nextAction === "follow" ? "tracking" : "none"
        };
        feedbackApi?.announce?.(nextAction === "follow" ? "已加入追踪话题" : "已取消追踪");
        renderClusterView(cluster.kind || "useful");
      } catch {
        feedbackApi?.announce?.("更新追踪状态失败");
      }
    });

    return { bar, commentsPanel };
  }

  function buildClusterDetailCard(cluster, kind) {
    const card = el("article", undefined, "card v4-cluster-card " + kind + "-card"
      + (cluster.is_notice ? " priority" : "") + " is-active");
    card.dataset.topicId = cluster.topic_id;
    card.dataset.kind = kind;

    const header = el("header", undefined, "meta");
    if (kind === "useful" && cluster.importance && cluster.importance !== "reference") {
      header.append(el("b", cluster.importance_label || cluster.importance, "level " + cluster.importance));
    }
    header.append(el("span", cluster.category_label || cluster.category || "话题", "category"));
    if (cluster.needs_reply) header.append(el("span", "点名待复", "badge-reply"));
    const trackState = cluster.tracking?.display_state || "none";
    if (trackState === "updated") header.append(el("span", "今日更新", "v4-badge-track is-updated"));
    else if (trackState === "tracking") header.append(el("span", "追踪中", "v4-badge-track"));
    header.append(el("span", (cluster.group_count || 1) + " 个群 · " + (cluster.record_count || 1) + " 份记录", "meta-group"));
    header.append(el("time", cluster.first_day === cluster.last_day ? (cluster.last_day || day) : cluster.first_day + " ~ " + cluster.last_day));
    card.append(header, el("h3", cluster.title));

    if (cluster.deadline_text) {
      const dueRow = el("div", undefined, "due-row");
      const due = el("div", undefined, "due");
      due.append(svgIcon("clock"), el("strong", "截止"), " " + cluster.deadline_text);
      dueRow.append(due);
      card.append(dueRow);
    }

    // 综合摘要
    if (cluster.composite_summary) {
      const sec = el("section", undefined, "v4-section");
      sec.append(el("h4", "综合摘要", "v4-sec-title"), el("p", cluster.composite_summary, "card-summary"));
      card.append(sec);
    }

    // 今日进展
    if (Array.isArray(cluster.today_progress) && cluster.today_progress.length) {
      const sec = el("section", undefined, "v4-section");
      sec.append(el("h4", "今日进展", "v4-sec-title"));
      const ul = el("ul", undefined, "actions");
      cluster.today_progress.forEach(item => {
        const li = el("li");
        li.append(svgIcon("check"), el("span", item));
        ul.append(li);
      });
      sec.append(ul);
      card.append(sec);
    }

    // 观点与分歧
    if (Array.isArray(cluster.viewpoints) && cluster.viewpoints.length) {
      const sec = el("section", undefined, "v4-section");
      sec.append(el("h4", "观点与分歧", "v4-sec-title"));
      const list = el("div", undefined, "v4-viewpoints");
      cluster.viewpoints.forEach(vp => {
        const row = el("div", undefined, "v4-viewpoint-row");
        if (vp.tone) row.append(el("span", vp.tone, "v4-vp-tone"));
        const txt = el("span", vp.text || "", "v4-vp-text");
        row.append(txt);
        if (Array.isArray(vp.refs) && vp.refs.length) {
          const refsWrap = el("span", undefined, "v4-vp-refs");
          vp.refs.forEach(idx => {
            const cite = el("button", "[" + idx + "]", "v4-cite-btn");
            cite.type = "button";
            cite.title = "定位到第 " + idx + " 条讨论脉络";
            cite.addEventListener("click", () => {
              const target = card.querySelector('[data-source-idx="' + idx + '"]');
              if (!target) return;
              target.open = true;
              target.scrollIntoView({ block: "nearest", behavior: ctx.animated() ? "smooth" : "instant" });
              target.classList.add("is-cited");
              setTimeout(() => target.classList.remove("is-cited"), 1600);
            });
            refsWrap.append(cite);
          });
          row.append(refsWrap);
        }
        list.append(row);
      });
      sec.append(list);
      card.append(sec);
    }

    // 相关资源
    if (Array.isArray(cluster.resources) && cluster.resources.length) {
      const sec = el("section", undefined, "v4-section");
      sec.append(el("h4", "相关资源", "v4-sec-title"));
      const resWrap = el("div", undefined, "resources");
      const imgGallery = el("div", undefined, "gallery v4-res-gallery");
      let hasImg = false;
      cluster.resources.forEach(r => {
        if (r.type === "image" && r.media_src) {
          hasImg = true;
          const fig = el("figure", undefined, "media-card mini");
          const btn = el("button", undefined, "media-trigger");
          btn.type = "button";
          btn.dataset.lightboxSrc = r.media_src;
          btn.dataset.lightboxCaption = r.title || cluster.title;
          btn.dataset.lightboxSource = cluster.title;
          const img = document.createElement("img");
          img.src = r.media_src;
          img.alt = r.title || cluster.title;
          btn.append(img);
          fig.append(btn);
          imgGallery.append(fig);
        } else if (r.type === "link" && isSafeHref(r.url)) {
          const a = el("a", undefined, "resource");
          a.href = r.url;
          a.target = "_blank";
          a.rel = "noopener noreferrer";
          a.append(svgIcon("link"), el("span", r.title || r.url));
          resWrap.append(a);
        } else {
          const chip = el("span", undefined, "resource");
          const label = (r.file_name || r.title || "群文件") + (r.size_text ? " · " + r.size_text : "");
          chip.append(svgIcon("clip"), el("span", label));
          if (r.has_local_file === false) {
            chip.append(el("span", "仅有文件记录", "v4-record-only"));
          }
          resWrap.append(chip);
        }
      });
      if (resWrap.childNodes.length) sec.append(resWrap);
      if (hasImg) sec.append(imgGallery);
      card.append(sec);
    }

    // 讨论脉络（按群/按日可折叠，最新一条默认展开）
    if (Array.isArray(cluster.sources) && cluster.sources.length) {
      const sec = el("section", undefined, "v4-section");
      sec.append(el("h4", "讨论脉络 · " + cluster.sources.length + " 份来源", "v4-sec-title"));
      const stack = el("div", undefined, "v4-sources-stack");
      const totalSources = cluster.sources.length;
      cluster.sources.forEach((src, i) => {
        const det = el("details", undefined, "quote-drawer v4-source-drawer");
        det.dataset.sourceIdx = String(src.index || (i + 1));
        if (i === totalSources - 1) det.open = true;

        const sum = el("summary");
        sum.append(
          svgIcon("chat"),
          el("span", "[" + (src.index || (i + 1)) + "] " + (src.day || "") + " · " + (src.chat_name || "") + (src.timestamp_range ? " (" + src.timestamp_range + ")" : "")),
          svgIcon("down", "chevron")
        );
        det.append(sum);

        const body = el("div", undefined, "v4-source-body");
        if (src.summary) body.append(el("p", src.summary, "v4-source-summary"));
        if (Array.isArray(src.duplicate_locations) && src.duplicate_locations.length) {
          body.append(el("div", "同源转发：" + src.duplicate_locations.join("、"), "v4-dup-note"));
        }
        const chatRoom = parseTrustedChatHtml(src.quote_html);
        if (chatRoom) {
          body.append(chatRoom);
        } else if (Array.isArray(src.quote_turns) && src.quote_turns.length) {
          const fallbackList = el("div", undefined, "v4-fallback-quotes");
          src.quote_turns.forEach(qt => {
            const line = el("div", undefined, "v4-qt-line");
            line.append(el("strong", (qt.sender || "群友") + ": "), el("span", qt.text || ""));
            fallbackList.append(line);
          });
          body.append(fallbackList);
        }
        det.append(body);
        stack.append(det);
      });
      sec.append(stack);
      card.append(sec);
    }

    const { bar, commentsPanel } = renderClusterFeedbackBar(card, cluster);
    card.append(bar, commentsPanel);
    return card;
  }

  function renderClusterView(kind) {
    const zone = $("#zone-" + kind);
    if (!zone) return;
    const rawSplit = zone.querySelector('.split-pane[data-split="' + kind + '"]');
    const v4Split = zone.querySelector('.v4-cluster-pane[data-v4-split="' + kind + '"]');
    const statsPill = zone.querySelector('[data-cluster-stats="' + kind + '"]');
    const toggleBtn = zone.querySelector('[data-cluster-toggle="' + kind + '"]');
    if (toggleBtn) toggleBtn.setAttribute("aria-checked", String(state.clusterEnabled));

    const clusters = state.clustersByKind[kind] || [];
    const hasMergedOrTracked = state.zoneScope !== "current" || clusters.some(c =>
      c.is_cluster || (c.sources && c.sources.length > 1) || (c.days && c.days.length > 1)
      || (c.tracking && c.tracking.status && c.tracking.status !== "none")
    );
    const useCluster = state.clusterEnabled && clusters.length > 0 && hasMergedOrTracked;
    if (!useCluster) {
      if (v4Split) v4Split.hidden = true;
      if (rawSplit) rawSplit.hidden = false;
      if (statsPill) statsPill.hidden = true;
      return;
    }

    if (rawSplit) rawSplit.hidden = true;
    if (v4Split) v4Split.hidden = false;
    if (statsPill && state.clusterStats) {
      const rawN = kind === "useful" ? state.clusterStats.raw_useful : state.clusterStats.raw_fun;
      const clN = kind === "useful" ? state.clusterStats.clustered_useful : state.clusterStats.clustered_fun;
      statsPill.textContent = rawN && rawN !== clN ? "已聚合 " + rawN + " → " + clN + " 个话题" : clN + " 个话题";
      statsPill.hidden = false;
    }

    const countBadge = zone.querySelector(".zone-count");
    if (countBadge) countBadge.textContent = String(clusters.length);

    const masterList = v4Split.querySelector(".v4-master-list");
    const detailPane = v4Split.querySelector(".v4-detail-pane");
    if (!masterList || !detailPane) return;

    if (!state.activeClusterId[kind] || !clusters.some(c => c.topic_id === state.activeClusterId[kind])) {
      state.activeClusterId[kind] = clusters[0].topic_id;
    }

    masterList.replaceChildren();
    clusters.forEach(c => {
      const active = c.topic_id === state.activeClusterId[kind];
      const item = buildClusterMasterItem(c, kind, active);
      item.addEventListener("click", () => {
        state.activeClusterId[kind] = c.topic_id;
        renderClusterDetail(c, kind, detailPane, masterList);
      });
      masterList.append(item);
    });

    const activeCluster = clusters.find(c => c.topic_id === state.activeClusterId[kind]) || clusters[0];
    renderClusterDetail(activeCluster, kind, detailPane, masterList);
  }

  function renderClusterDetail(cluster, kind, detailPane, masterList) {
    $$(".master-item", masterList).forEach(m => {
      const on = m.dataset.clusterId === cluster.topic_id;
      m.classList.toggle("is-active", on);
      m.setAttribute("aria-selected", String(on));
    });
    const card = buildClusterDetailCard(cluster, kind);
    detailPane.replaceChildren(card);
    detailPane.scrollTop = 0;
    bindDetailsToggle(card);
    bindImageErrors(card);
    verifyImagesIn(card);
    animateIn(card, { opacity: .65, transform: "translateY(4px)" }, 150);
  }

  async function handleSplitTopic(cluster) {
    const entryKey = cluster.sources?.[cluster.sources.length - 1]?.entry_key || "*";
    try {
      await apiPost("topics/override", {
        action: "split",
        topic_id: cluster.topic_id,
        entry_key: entryKey
      });
      feedbackApi?.announce?.("已拆分为独立话题");
      await loadClustersForCurrentMode();
    } catch {
      feedbackApi?.announce?.("拆分话题失败");
    }
  }

  const mergeDialog = $("#topic-merge-dialog");
  const mergeList = $("#topic-merge-list");
  $("#topic-merge-close")?.addEventListener("click", () => mergeDialog?.close());
  mergeDialog?.addEventListener("click", e => { if (e.target === mergeDialog) mergeDialog.close(); });

  function openMergeModal(sourceCluster) {
    if (!mergeDialog || !mergeList) return;
    const pool = [
      ...(sourceCluster.merge_candidates || []),
      ...(state.clustersByKind[sourceCluster.kind || "useful"] || [])
        .filter(c => c.topic_id !== sourceCluster.topic_id)
        .map(c => ({ topic_id: c.topic_id, title: c.title }))
    ];
    const unique = Array.from(new Map(pool.map(p => [p.topic_id, p])).values());
    mergeList.replaceChildren();
    if (!unique.length) {
      mergeList.append(el("div", "当前没有可合并的同区话题。", "empty"));
    } else {
      unique.forEach(target => {
        const btn = el("button", undefined, "v4-merge-option");
        btn.type = "button";
        btn.append(el("strong", target.title), el("span", "并入此话题 →"));
        btn.addEventListener("click", async () => {
          try {
            await apiPost("topics/override", {
              action: "merge",
              topic_id: sourceCluster.topic_id,
              target_topic_id: target.topic_id
            });
            mergeDialog.close();
            feedbackApi?.announce?.("已合并至「" + target.title + "」");
            await loadClustersForCurrentMode();
          } catch {
            feedbackApi?.announce?.("合并话题失败");
          }
        });
        mergeList.append(btn);
      });
    }
    mergeDialog.showModal();
  }

  document.addEventListener("click", e => {
    if (!e.target.closest(".v4-overflow-wrap")) {
      $$(".v4-overflow-menu").forEach(m => { m.hidden = true; });
    }
  });

  async function loadClustersForCurrentMode(isInitial = false) {
    if (!state.clusterEnabled) {
      renderClusterView("useful");
      renderClusterView("fun");
      return;
    }
    try {
      if (state.zoneScope === "current" && !state.omnibus) {
        const data = await apiGet("clusters?day=" + encodeURIComponent(day));
        state.clustersByKind.useful = data.useful || [];
        state.clustersByKind.fun = data.fun || [];
        state.clusterStats = data.stats || null;
      } else {
        const preset = state.zoneScope === "current" ? "3d" : state.zoneScope;
        let url = "omnibus?preset=" + encodeURIComponent(preset) + "&day=" + encodeURIComponent(day);
        if (preset === "custom" && state.zoneStart && state.zoneEnd) {
          url += "&start=" + encodeURIComponent(state.zoneStart) + "&end=" + encodeURIComponent(state.zoneEnd);
        }
        const data = await apiGet(url);
        state.clustersByKind.useful = data.useful || [];
        state.clustersByKind.fun = data.fun || [];
        state.clusterStats = data.stats || null;
      }
      const skipInitialOverride = isInitial && (
        /^#(useful|fun)-/.test(location.hash) || !!document.querySelector(".card.arrived")
      );
      if (!skipInitialOverride) {
        renderClusterView("useful");
        renderClusterView("fun");
      }
    } catch {
      // Keep original single-day view if cluster endpoint unavailable.
    }
  }

  $$("[data-cluster-toggle]").forEach(btn => {
    btn.addEventListener("click", () => {
      state.clusterEnabled = !state.clusterEnabled;
      loadClustersForCurrentMode();
    });
  });

  $$("[data-scope-strip]").forEach(strip => {
    const kind = strip.dataset.scopeStrip;
    const customBox = strip.querySelector('[data-zone-custom="' + kind + '"]');
    const sInp = strip.querySelector('[data-zone-start="' + kind + '"]');
    const eInp = strip.querySelector('[data-zone-end="' + kind + '"]');
    $$("[data-zone-scope]", strip).forEach(btn => {
      btn.addEventListener("click", () => {
        state.zoneScope = btn.dataset.zoneScope;
        $$("[data-zone-scope]").forEach(b => b.setAttribute("aria-pressed", String(b.dataset.zoneScope === state.zoneScope)));
        $$("[data-zone-custom]").forEach(box => { box.hidden = state.zoneScope !== "custom"; });
        if (state.zoneScope !== "custom" || (state.zoneStart && state.zoneEnd)) {
          loadClustersForCurrentMode();
        }
      });
    });
    [sInp, eInp].forEach(inp => inp?.addEventListener("change", () => {
      state.zoneStart = sInp?.value || "";
      state.zoneEnd = eInp?.value || "";
      if (state.zoneStart && state.zoneEnd) loadClustersForCurrentMode();
    }));
  });

  feedbackApi?.onRecordsChange?.(() => {
    $$(".v4-cluster-card").forEach(c => c._syncFeedback?.());
  });

  // ---- 2. Cross-Day Search ----
  const searchInput = $("#search");
  const scopeBar = $("#search-scope-bar");
  const searchCustomDates = $("#search-custom-dates");
  const searchStart = $("#search-start-date");
  const searchEnd = $("#search-end-date");
  const searchBanner = $("#search-summary-banner");
  const searchSummaryText = $("#search-summary-text");
  const searchExpandAll = $("#search-expand-all");
  const searchMaster = $("#v4-search-master");
  const searchDetail = $("#v4-search-detail");
  const searchEmpty = $("#v4-search-empty");
  const searchCount = $("#v4-search-count");
  const searchSubtitle = $("#v4-search-subtitle");
  let searchDebounce = 0;

  function showSearchBar() {
    if (scopeBar) scopeBar.hidden = false;
  }
  function maybeHideSearchBar() {
    if (!scopeBar) return;
    const active = document.activeElement;
    if (active === searchInput || scopeBar.contains(active) || searchInput?.value.trim()) return;
    if (state.search.scope === "current" && state.search.type === "all" && state.search.view === "topic") {
      scopeBar.hidden = true;
    }
  }
  searchInput?.addEventListener("focus", showSearchBar);
  document.addEventListener("focusin", () => { setTimeout(maybeHideSearchBar, 120); });
  document.addEventListener("pointerdown", e => {
    if (scopeBar && !scopeBar.hidden && !e.target.closest(".search") && !scopeBar.contains(e.target)) {
      maybeHideSearchBar();
    }
  });

  function isCrossDaySearchActive() {
    return state.search.scope !== "current" || state.search.type !== "all" || state.search.view === "time";
  }

  function syncSearchPills() {
    $$("[data-search-scope]").forEach(b => b.setAttribute("aria-pressed", String(b.dataset.searchScope === state.search.scope)));
    $$("[data-search-type]").forEach(b => b.setAttribute("aria-pressed", String(b.dataset.searchType === state.search.type)));
    $$("[data-search-view]").forEach(b => b.setAttribute("aria-pressed", String(b.dataset.searchView === state.search.view)));
    if (searchCustomDates) searchCustomDates.hidden = state.search.scope !== "custom";
  }

  async function executeCrossDaySearch() {
    const q = searchInput?.value.trim() || "";
    if (!isCrossDaySearchActive()) {
      if (searchBanner) searchBanner.hidden = true;
      if (getView() === "search") openView("useful", false);
      apply(true);
      return;
    }
    showSearchBar();
    let url = "search?q=" + encodeURIComponent(q)
      + "&scope=" + encodeURIComponent(state.search.scope)
      + "&day=" + encodeURIComponent(day)
      + "&type=" + encodeURIComponent(state.search.type)
      + "&view=" + encodeURIComponent(state.search.view);
    if (state.search.scope === "custom" && state.search.start && state.search.end) {
      url += "&start=" + encodeURIComponent(state.search.start) + "&end=" + encodeURIComponent(state.search.end);
    }
    try {
      const data = await apiGet(url);
      state.search.results = data;
      renderSearchResults(data);
    } catch {
      feedbackApi?.announce?.("跨期检索失败");
    }
  }

  function renderSearchResults(data) {
    if (getView() !== "search") openView("search", false);
    const items = state.search.view === "time" ? (data.timeline || []) : (data.topics || []);
    const summary = data.summary || { topic_count: items.length, record_count: items.length, group_count: 0 };
    if (searchBanner) searchBanner.hidden = false;
    if (searchSummaryText) {
      searchSummaryText.textContent = "找到 " + (summary.topic_count || items.length)
        + " 个话题，涉及 " + (summary.record_count || 0) + " 份记录、"
        + (summary.group_count || 0) + " 个群";
    }
    if (searchExpandAll) searchExpandAll.hidden = state.search.scope === "all";
    if (searchCount) searchCount.textContent = String(items.length);
    if (searchSubtitle) searchSubtitle.textContent = state.search.view === "time" ? "按时间线展示" : "按话题聚合展示";

    if (!searchMaster || !searchDetail) return;
    searchMaster.replaceChildren();
    searchDetail.replaceChildren();
    if (searchEmpty) searchEmpty.hidden = items.length > 0;
    $("#v4-search-pane").hidden = !items.length;
    if (!items.length) return;

    state.search.activeIdx = 0;
    items.forEach((item, idx) => {
      const isTopic = state.search.view !== "time" && item.sources;
      const btn = isTopic
        ? buildClusterMasterItem(item, item.kind || "useful", idx === 0)
        : (() => {
            const b = el("button", undefined, "master-item" + (idx === 0 ? " is-active" : ""));
            b.type = "button";
            const m = el("span", undefined, "master-meta");
            m.append(el("span", item.category_label || item.kind || "记录", "category"), el("span", item.chat_name || ""), el("time", item.day || ""));
            b.append(m, el("strong", item.title || item.file_name || "记录", "master-title"), el("span", item.summary || "", "master-teaser"));
            return b;
          })();
      btn.addEventListener("click", () => {
        state.search.activeIdx = idx;
        $$(".master-item", searchMaster).forEach((m, j) => m.classList.toggle("is-active", j === idx));
        renderSearchDetailItem(item, isTopic);
      });
      searchMaster.append(btn);
    });
    renderSearchDetailItem(items[0], state.search.view !== "time" && !!items[0].sources);
  }

  function renderSearchDetailItem(item, isTopic) {
    if (!searchDetail) return;
    if (isTopic) {
      const card = buildClusterDetailCard(item, item.kind || "useful");
      searchDetail.replaceChildren(card);
      bindDetailsToggle(card);
      bindImageErrors(card);
      verifyImagesIn(card);
    } else {
      const card = el("article", undefined, "card is-active");
      const meta = el("header", undefined, "meta");
      meta.append(el("span", item.category_label || item.kind || "记录", "category"), el("span", item.chat_name || "", "meta-group"), el("time", item.day || ""));
      card.append(meta, el("h3", item.title || item.file_name || "历史记录"));
      if (item.summary) card.append(el("p", item.summary, "card-summary"));
      if (item.day && item.anchor) {
        const jumpLink = el("a", "查看原期日报 ↗", "link-btn");
        jumpLink.href = item.day + ".html#" + encodeURIComponent(item.anchor);
        card.append(jumpLink);
      }
      searchDetail.replaceChildren(card);
    }
  }

  $$("[data-search-scope]").forEach(b => b.addEventListener("click", () => {
    state.search.scope = b.dataset.searchScope;
    syncSearchPills();
    if (state.search.scope !== "custom" || (state.search.start && state.search.end)) executeCrossDaySearch();
  }));
  $$("[data-search-type]").forEach(b => b.addEventListener("click", () => {
    state.search.type = b.dataset.searchType;
    syncSearchPills();
    executeCrossDaySearch();
  }));
  $$("[data-search-view]").forEach(b => b.addEventListener("click", () => {
    state.search.view = b.dataset.searchView;
    syncSearchPills();
    executeCrossDaySearch();
  }));
  [searchStart, searchEnd].forEach(inp => inp?.addEventListener("change", () => {
    state.search.start = searchStart?.value || "";
    state.search.end = searchEnd?.value || "";
    if (state.search.start && state.search.end) executeCrossDaySearch();
  }));
  searchExpandAll?.addEventListener("click", () => {
    state.search.scope = "all";
    syncSearchPills();
    executeCrossDaySearch();
  });
  $("#v4-search-close")?.addEventListener("click", () => {
    state.search.scope = "current";
    state.search.type = "all";
    state.search.view = "topic";
    syncSearchPills();
    if (searchBanner) searchBanner.hidden = true;
    openView("useful");
  });

  // ---- 3. Multi-Day Omnibus ----
  const omnibusHome = $("#omnibus-home");
  const coverEl = $("#cover");
  const picksEl = $(".picks-strip");

  function renderOmnibusHome(data) {
    if (!omnibusHome) return;
    if (coverEl) coverEl.hidden = true;
    if (picksEl) picksEl.hidden = true;
    omnibusHome.hidden = false;
    omnibusHome.replaceChildren();

    const header = el("div", undefined, "omnibus-header");
    const titleWrap = el("div");
    titleWrap.append(
      el("div", (data.days || []).join(" · "), "dateline"),
      el("h2", data.title || "多日合刊", "omnibus-title")
    );
    const actions = el("div", undefined, "omnibus-actions");
    const inboxBtn = el("button", undefined, "open-mail");
    inboxBtn.type = "button";
    inboxBtn.append(svgIcon("letter"), el("span", "批阅待批奏折"), svgIcon("arrow"));
    inboxBtn.addEventListener("click", () => openView("inbox"));

    const markReadBtn = el("button", "将所含日报标为已读", "btn-secondary");
    markReadBtn.type = "button";
    markReadBtn.addEventListener("click", async () => {
      try {
        const res = await apiPost("read/batch", { days: data.days || [] });
        calendarApi?.markDaysRead?.(res.read || data.days || []);
        feedbackApi?.announce?.("已将合刊所含 " + (data.days?.length || 0) + " 期日报标为已读");
      } catch {
        feedbackApi?.announce?.("批量标为已读失败");
      }
    });

    const exitBtn = el("button", "返回本期", "link-btn");
    exitBtn.type = "button";
    exitBtn.addEventListener("click", exitOmnibusMode);

    actions.append(inboxBtn, markReadBtn, exitBtn);
    header.append(titleWrap, actions);
    omnibusHome.append(header);

    const statsBar = el("div", undefined, "omnibus-stats");
    const st = data.stats || {};
    statsBar.append(
      el("span", (st.day_count || data.days?.length || 0) + " 期日报"),
      el("span", (st.group_count || 0) + " 个群"),
      el("span", (st.topic_count || ((data.useful?.length || 0) + (data.fun?.length || 0))) + " 个话题")
    );
    omnibusHome.append(statsBar);

    const missing = data.missing_days || [];
    const incomplete = data.incomplete_days || [];
    if (missing.length || incomplete.length) {
      const warn = el("div", undefined, "banner error");
      warn.append(svgIcon("info"));
      const msg = el("div");
      if (missing.length) msg.append(el("div", "缺失日期：" + missing.join("、")));
      if (incomplete.length) msg.append(el("div", "部分群聊数据不全日期：" + incomplete.join("、")));
      warn.append(msg);
      omnibusHome.append(warn);
    }

    const cols = el("div", undefined, "picks-strip omnibus-cols");
    const colNews = el("section", undefined, "panel home-column useful");
    colNews.append(el("h3", "期间要闻", "v4-col-head"));
    (data.useful || []).slice(0, 6).forEach(topic => {
      const a = el("a", undefined, "headline");
      a.href = "#zone-useful";
      a.append(el("span", topic.title), el("small", (topic.group_count || 1) + " 群"));
      a.addEventListener("click", e => {
        e.preventDefault();
        state.activeClusterId.useful = topic.topic_id;
        openView("useful");
        renderClusterView("useful");
      });
      colNews.append(a);
    });

    const colTrack = el("section", undefined, "panel home-column fun");
    colTrack.append(el("h3", "追踪动态", "v4-col-head"));
    const trackedList = data.tracked_updates || (data.useful || []).filter(t => t.tracking?.status === "tracking");
    if (!trackedList.length) {
      colTrack.append(el("p", "期间暂无追踪话题动态，可在正事或趣闻中点击「追踪话题」。", "settings-note"));
    } else {
      trackedList.slice(0, 6).forEach(topic => {
        const a = el("a", undefined, "headline");
        a.href = "#zone-useful";
        a.append(el("span", topic.title), el("small", topic.tracking?.display_state === "updated" ? "今日更新" : "追踪中"));
        a.addEventListener("click", e => {
          e.preventDefault();
          state.activeClusterId.useful = topic.topic_id;
          openView("useful");
          renderClusterView("useful");
        });
        colTrack.append(a);
      });
    }
    cols.append(colNews, colTrack);
    omnibusHome.append(cols);
  }

  async function enterOmnibusMode(req) {
    try {
      let url = "omnibus?preset=" + encodeURIComponent(req.preset || "3d") + "&day=" + encodeURIComponent(day);
      if (req.preset === "custom" && req.start && req.end) {
        url += "&start=" + encodeURIComponent(req.start) + "&end=" + encodeURIComponent(req.end);
      }
      const data = await apiGet(url);
      state.omnibus = data;
      state.zoneScope = req.preset || "3d";
      state.clustersByKind.useful = data.useful || [];
      state.clustersByKind.fun = data.fun || [];
      state.clusterStats = data.stats || null;
      calendarApi?.setOmnibusState?.({
        active: true,
        label: data.short_label || data.title || "多日合刊",
        days: data.days || []
      });
      renderOmnibusHome(data);
      renderClusterView("useful");
      renderClusterView("fun");
      openView("all");
    } catch {
      feedbackApi?.announce?.("加载多日合刊失败");
    }
  }

  function exitOmnibusMode() {
    state.omnibus = null;
    state.zoneScope = "current";
    if (omnibusHome) omnibusHome.hidden = true;
    if (coverEl) coverEl.hidden = false;
    if (picksEl) picksEl.hidden = false;
    calendarApi?.setOmnibusState?.({ active: false, label: "", days: [] });
    loadClustersForCurrentMode();
  }

  calendarApi?.onOmnibusRequest?.(req => {
    if (req.exit || req.preset === "today") exitOmnibusMode();
    else enterOmnibusMode(req);
  });

  // ---- 4. Upgraded 御览藏书 (#zone-saved) ----
  function switchSavedTab(tab) {
    state.savedTab = tab;
    $$("[data-saved-tab]").forEach(b => b.setAttribute("aria-selected", String(b.dataset.savedTab === tab)));
    $$("[data-saved-pane]").forEach(p => { p.hidden = p.dataset.savedPane !== tab; });
    if (tab === "resources") loadResourceCenter();
    if (tab === "topics") loadTrackedTopics();
  }

  $$("[data-saved-tab]").forEach(b => b.addEventListener("click", () => switchSavedTab(b.dataset.savedTab)));

  async function loadResourceCenter() {
    const container = $("#resource-center");
    if (!container) return;
    let url = "resources?type=" + encodeURIComponent(state.resources.type)
      + "&sort=" + encodeURIComponent(state.resources.sort);
    if (state.resources.group) url += "&group=" + encodeURIComponent(state.resources.group);
    if (state.resources.start) url += "&start=" + encodeURIComponent(state.resources.start);
    if (state.resources.end) url += "&end=" + encodeURIComponent(state.resources.end);
    try {
      const data = await apiGet(url);
      state.resources.data = data;
      renderResourceCenter(container, data);
    } catch {
      container.replaceChildren(el("div", "无法加载资源中心，请确认本机阅读器已连接。", "empty"));
    }
  }

  function renderResourceCenter(container, data) {
    container.replaceChildren();
    const counts = data.counts || {};
    const toolbar = el("div", undefined, "v4-res-toolbar");
    const typePills = el("div", undefined, "search-pills");
    [
      ["all", "全部"], ["file", "文件"], ["link", "链接"], ["image", "图片"], ["forward", "合并转发"]
    ].forEach(([val, label]) => {
      const btn = el("button", label + (counts[val] !== undefined ? " " + counts[val] : ""));
      btn.type = "button";
      btn.setAttribute("aria-pressed", String(state.resources.type === val));
      btn.addEventListener("click", () => { state.resources.type = val; loadResourceCenter(); });
      typePills.append(btn);
    });

    const sortSelect = document.createElement("select");
    sortSelect.className = "v4-res-select";
    sortSelect.setAttribute("aria-label", "资源排序");
    sortSelect.append(new Option("按时间排序", "time"), new Option("按出现次数", "count"));
    sortSelect.value = state.resources.sort;
    sortSelect.addEventListener("change", () => { state.resources.sort = sortSelect.value; loadResourceCenter(); });

    toolbar.append(typePills, sortSelect);
    container.append(toolbar);

    const items = data.items || [];
    if (!items.length) {
      container.append(el("div", "暂无符合条件的自动索引资源。", "empty"));
      return;
    }

    if (state.resources.type === "image") {
      const grid = el("div", undefined, "v4-img-grid");
      items.forEach(item => {
        const card = el("figure", undefined, "panel v4-img-tile");
        if (item.media_src) {
          const trig = el("button", undefined, "media-trigger");
          trig.type = "button";
          trig.dataset.lightboxSrc = item.media_src;
          trig.dataset.lightboxCaption = item.title || "群聊图片";
          trig.dataset.lightboxSource = item.chat_name || "";
          const img = document.createElement("img");
          img.src = item.media_src;
          img.alt = item.title || "群聊图片";
          trig.append(img);
          card.append(trig);
        }
        const cap = el("figcaption", (item.day || "") + " · " + (item.chat_name || ""));
        card.append(cap);
        grid.append(card);
      });
      container.append(grid);
      bindImageErrors(grid);
      return;
    }

    const split = el("div", undefined, "split-pane v4-res-split");
    const master = el("div", undefined, "v4-master-list");
    const detail = el("div", undefined, "v4-detail-pane");
    if (state.resources.activeIdx >= items.length) state.resources.activeIdx = 0;

    function showResDetail(idx) {
      state.resources.activeIdx = idx;
      $$(".master-item", master).forEach((m, j) => m.classList.toggle("is-active", j === idx));
      const item = items[idx];
      const card = el("article", undefined, "card is-active");
      const meta = el("header", undefined, "meta");
      meta.append(
        el("span", item.type_label || item.type || "资源", "category"),
        el("span", item.chat_name || "", "meta-group"),
        el("time", item.day || "")
      );
      card.append(meta, el("h3", item.title || item.file_name || "群聊资源"));
      if (item.has_local_file === false && item.type === "file") {
        card.append(el("span", "仅有文件记录（本地未缓存文件实体）", "v4-record-only"));
      }
      if (item.url && isSafeHref(item.url)) {
        const a = el("a", item.url, "resource");
        a.href = item.url;
        a.target = "_blank";
        a.rel = "noopener noreferrer";
        card.append(a);
      }
      if (item.summary) card.append(el("p", item.summary, "card-summary"));
      const actions = el("div", undefined, "v4-res-actions");
      if (item.day && item.anchor) {
        const jumpA = el("a", "查看原话 ↗", "btn-secondary");
        jumpA.href = item.day + ".html#" + encodeURIComponent(item.anchor);
        actions.append(jumpA);
      }
      const saveKey = item.entry_key || item.resource_id || item.id;
      const saveBtn = el("button", feedbackApi?.isSaved?.(saveKey) ? "已收藏" : "收藏", "btn-confirm");
      saveBtn.type = "button";
      saveBtn.addEventListener("click", async () => {
        await feedbackApi?.toggleSaveSnapshot?.({
          key: saveKey,
          day: item.day || day,
          anchor: item.anchor || "",
          kind: "useful",
          group: item.chat_id || "",
          category: "tech_tool",
          title: item.title || item.file_name || "资源",
          name: item.chat_name || ""
        });
        saveBtn.textContent = feedbackApi?.isSaved?.(saveKey) ? "已收藏" : "收藏";
      });
      actions.append(saveBtn);
      card.append(actions);
      detail.replaceChildren(card);
    }

    items.forEach((item, idx) => {
      const btn = el("button", undefined, "master-item" + (idx === state.resources.activeIdx ? " is-active" : ""));
      btn.type = "button";
      const meta = el("span", undefined, "master-meta");
      meta.append(el("span", item.type_label || item.type || "资源", "category"), el("span", item.chat_name || ""), el("time", item.day || ""));
      btn.append(meta, el("strong", item.title || item.file_name || "群聊资源", "master-title"));
      if (item.has_local_file === false && item.type === "file") {
        btn.append(el("span", "仅有文件记录", "v4-record-only"));
      }
      btn.addEventListener("click", () => showResDetail(idx));
      master.append(btn);
    });
    split.append(master, detail);
    container.append(split);
    showResDetail(state.resources.activeIdx);
  }

  async function loadTrackedTopics() {
    const container = $("#tracked-topics");
    if (!container) return;
    try {
      const data = await apiGet("topics?filter=" + encodeURIComponent(state.topics.filter) + "&day=" + encodeURIComponent(day));
      state.topics.data = data;
      renderTrackedTopics(container, data);
    } catch {
      container.replaceChildren(el("div", "无法加载追踪话题。", "empty"));
    }
  }

  function renderTrackedTopics(container, data) {
    container.replaceChildren();
    const toolbar = el("div", undefined, "v4-res-toolbar");
    const pills = el("div", undefined, "search-pills");
    [["all", "全部"], ["tracking", "追踪中"], ["updated", "今日更新"], ["ended", "已结束"]].forEach(([val, label]) => {
      const btn = el("button", label);
      btn.type = "button";
      btn.setAttribute("aria-pressed", String(state.topics.filter === val));
      btn.addEventListener("click", () => { state.topics.filter = val; loadTrackedTopics(); });
      pills.append(btn);
    });
    toolbar.append(pills);
    container.append(toolbar);

    const items = data.topics || [];
    if (!items.length) {
      container.append(el("div", "暂无追踪话题。在正事或趣闻详情底部点击「追踪话题」即可加入。", "empty"));
      return;
    }

    const list = el("div", undefined, "saved-grid");
    items.forEach(t => {
      const card = el("article", undefined, "panel saved-card v4-tracked-card");
      const head = el("div", undefined, "history-head");
      const badge = t.display_state === "updated" ? "今日更新" : (t.status === "ended" ? "已结束" : "追踪中");
      head.append(el("span", badge + " · " + (t.last_update_day || t.last_seen_day || ""), "v4-badge-track" + (t.display_state === "updated" ? " is-updated" : "")));
      const ctrl = el("div", undefined, "v4-track-ctrls");
      if (t.status !== "ended") {
        const endBtn = el("button", "标记结束");
        endBtn.type = "button";
        endBtn.addEventListener("click", async () => {
          await apiPost("topics/follow", { topic_id: t.topic_id, action: "end", title: t.title });
          loadTrackedTopics();
        });
        ctrl.append(endBtn);
      }
      const unBtn = el("button", "取消追踪");
      unBtn.type = "button";
      unBtn.addEventListener("click", async () => {
        await apiPost("topics/follow", { topic_id: t.topic_id, action: "unfollow", title: t.title });
        loadTrackedTopics();
      });
      ctrl.append(unBtn);
      head.append(ctrl);
      card.append(head, el("strong", t.title || t.topic_id, "history-link"));
      if (t.latest_summary) card.append(el("p", t.latest_summary, "settings-note"));
      list.append(card);
    });
    container.append(list);
  }

  function getActiveCard() {
    const curView = getView();
    if (curView === "useful" || curView === "fun") {
      const v4Split = $("#zone-" + curView + ' [data-v4-split="' + curView + '"]');
      if (v4Split && !v4Split.hidden) {
        return v4Split.querySelector(".v4-detail-pane > .card.is-active");
      }
    } else if (curView === "search") {
      const searchPane = $("#v4-search-pane");
      if (searchPane && !searchPane.hidden) {
        return $("#v4-search-detail > .card.is-active");
      }
    }
    return null;
  }

  function stepActiveItem(delta) {
    const curView = getView();
    if (curView === "useful" || curView === "fun") {
      const zone = $("#zone-" + curView);
      const v4Split = zone?.querySelector('.v4-cluster-pane[data-v4-split="' + curView + '"]');
      if (!v4Split || v4Split.hidden) return false;
      const masterList = v4Split.querySelector(".v4-master-list");
      const detailPane = v4Split.querySelector(".v4-detail-pane");
      const items = masterList ? $$(".master-item:not([hidden])", masterList) : [];
      if (items.length < 2) return true;
      const cur = items.findIndex(m => m.classList.contains("is-active"));
      const nextIdx = cur < 0 ? 0 : (cur + delta + items.length) % items.length;
      const nextItem = items[nextIdx];
      const cluster = (state.clustersByKind[curView] || []).find(c => c.topic_id === nextItem.dataset.clusterId);
      if (!cluster || !detailPane) return true;
      state.activeClusterId[curView] = cluster.topic_id;
      renderClusterDetail(cluster, curView, detailPane, masterList);
      nextItem.scrollIntoView({ block: "nearest", behavior: "instant" });
      if (document.activeElement?.matches(".master-item")) nextItem.focus({ preventScroll: true });
      return true;
    }
    if (curView === "search") {
      const searchPane = $("#v4-search-pane");
      if (!searchPane || searchPane.hidden) return false;
      const items = searchMaster ? $$(".master-item:not([hidden])", searchMaster) : [];
      if (items.length < 2) return true;
      const cur = items.findIndex(m => m.classList.contains("is-active"));
      const nextIdx = cur < 0 ? 0 : (cur + delta + items.length) % items.length;
      items[nextIdx].click();
      items[nextIdx].scrollIntoView({ block: "nearest", behavior: "instant" });
      return true;
    }
    return false;
  }

  // Initial load when connected
  loadClustersForCurrentMode(true);

  return {
    handleSearchInput() {
      if (!isCrossDaySearchActive()) return false;
      clearTimeout(searchDebounce);
      searchDebounce = setTimeout(executeCrossDaySearch, 180);
      return true;
    },
    getActiveCard,
    stepActiveItem,
    reloadClusters: loadClustersForCurrentMode
  };
}
