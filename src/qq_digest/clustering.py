# -*- coding: utf-8 -*-
"""Deterministic 3-layer topic clustering engine for cross-group and cross-day digests."""

from __future__ import annotations

import hashlib
import re
from collections import Counter, defaultdict
from typing import Any, Sequence
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from .render._view import FUN_CATEGORY_LABELS, IMPORTANCE_LABELS, USEFUL_CATEGORY_LABELS

_IMPORTANCE_RANK = {"urgent": 0, "important": 1, "reference": 2}
_ASPECT_PRIORITY = (
    "notice_event",
    "troubleshoot",
    "pricing_quota",
    "howto_guide",
    "capability_eval",
    "release_feature",
    "general",
)

_ENTITY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("gpt-6.3-astra", re.compile(r"gpt[- ]?6\.3(?:[- ]?astra)?|6\.3\s*astra|\bastra\b", re.I)),
    ("dsh-go", re.compile(r"\bdsh[- ]?go\b|\bds[- ]?harness(?:[- ]?remote)?\b|\bdsh\b|deepseek\s*harness", re.I)),
    ("deepseek-v4.1-flash", re.compile(r"deepseek[- ]?v?4\.1[- ]?flash|v4\.1[- ]?flash|deepseek[- ]?v?4\.1", re.I)),
    ("bohr-platform", re.compile(r"玻尔平台|\bbohr\b", re.I)),
    ("claude-android", re.compile(r"claude\s*安卓|claude[- ]?android", re.I)),
    ("codex", re.compile(r"\bcodex\b", re.I)),
    ("gemini", re.compile(r"\bgemini\b|哈基米", re.I)),
    ("residential-ip", re.compile(r"住宅\s*ip|residential\s*ip|软银住宅|静态独享", re.I)),
    ("luckin", re.compile(r"瑞幸", re.I)),
    ("优秀院会评选大会", re.compile(r"优秀(?:学院)?(?:学生会|院会)评选(?:大会)?", re.I)),
    ("海上风电预测报告", re.compile(r"海上风电(?:功率)?预测(?:学术)?报告(?:会)?", re.I)),
    ("学院主题观影活动", re.compile(r"(?:学院|青春担使命)?主题观影活动|观影活动", re.I)),
    ("gpt-4o", re.compile(r"\bgpt[- ]?4o\b", re.I)),
    ("chatgpt", re.compile(r"\bchatgpt\b", re.I)),
    ("ccswitch", re.compile(r"\bcc[- ]?switch\b|\bccswitch\b", re.I)),
    ("78code", re.compile(r"\b78code\b", re.I)),
    ("minimax", re.compile(r"\bminimax\b", re.I)),
    ("jarvisai", re.compile(r"\bjarvisai\b", re.I)),
    ("droidspaces", re.compile(r"\bdroidspaces\b", re.I)),
)

_GENERIC_ALPHA_STOPWORDS = frozenset({
    "http", "https", "www", "com", "org", "net", "cn", "html", "json", "xml",
    "api", "app", "pro", "max", "new", "msg", "pdf", "zip", "png", "jpg", "jpeg",
    "webp", "gif", "svg", "team", "plus", "mode", "user", "file", "test", "code",
    "key", "cli", "web", "win", "mac", "ios", "use", "run", "info", "data",
})

_GENERIC_CJK_BIGRAMS = frozenset({
    "群友", "通知", "更新", "分享", "讨论", "问题", "活动", "功能", "版本", "使用",
    "推荐", "消息", "今天", "今日", "大家", "同学", "学院", "平台", "模型", "小时",
    "支持", "需要", "可以", "已经", "出现", "导致", "进行", "情况", "时间", "地点",
    "参加", "提醒", "注意", "查看", "了解", "部分", "相关", "主要", "目前", "无法",
    "不能", "可能", "应该", "建议", "方法", "教程", "指南", "实测", "对比", "表现",
    "能力", "体验", "用户", "群内", "引发", "提供", "通过", "开始", "自己", "什么",
    "怎么", "为何", "为什么", "一个", "这个", "那个", "还是", "或者", "以及", "关于",
})

_NOTICE_RE = re.compile(
    r"通知|参会|报名|截止|改期|调整|原通知|报告会|评选大会|观影活动|团日活动|提醒|签到名单|征集|补助|预警"
)
_TROUBLESHOOT_RE = re.compile(
    r"失效|故障|异常|报错|失败|不兼容|兼容性问题|回滚|断连|重连失败|掉线|降智|限速|"
    r"被拦截|无法|破坏性变更|崩溃|卡死|bug|error",
    re.I,
)
_PRICING_QUOTA_RE = re.compile(
    r"价格|质保|长效|公益站|免费额度|高额免费|限时免费|额度|计费|性价比|双倍|套餐|"
    r"余额|定价|车队|号池|加号|上车|学生认证|85\s*元|90\s*天"
)
_HOWTO_RE = re.compile(
    r"教程|指南|五步法|配置|接入|部署|开启方式|建议启用|需重启|需更新|手动添加|怎么"
)
_CAPABILITY_EVAL_RE = re.compile(
    r"实测|对比|测评|测试|能力|表现|优于|用量|答得怎样|耗时|通过率|推理|数学能力|生成图"
)
_RELEASE_FEATURE_RE = re.compile(
    r"发布|上线|更新公告|更新至|预告|支持|新增|新功能|新版本|内测|蜂巢模式|互联|导入|控制台"
)

_TRACKING_QUERY_PARAMS = frozenset({
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "fbclid", "gclid", "spm", "from", "ref", "share_source",
})

_POSITIVE_TONE_RE = re.compile(r"良好|优秀|优于|推荐|性价比|稳定|高额|免费|上线|成功|支持|优势|纯净")
_NEGATIVE_TONE_RE = re.compile(r"失效|故障|异常|失败|降智|限速|被拦截|不兼容|回滚|过高|恐慌|太慢|风险|掉线|重连")


def normalize_title(text: str) -> str:
    """Normalize title for exact/near-exact cross-day matching."""
    cleaned = (text or "").strip().lower()
    cleaned = re.sub(r"[\s\u200b]+", "", cleaned)
    cleaned = re.sub(r"[·•….,，。！？!?:：;；\-—_()（）\[\]【】\"'“”‘’]+", "", cleaned)
    return cleaned


def normalize_url(url: str) -> str:
    """Normalize HTTP(S) URL by stripping tracking parameters and trailing slashes."""
    raw = (url or "").strip()
    if not raw:
        return ""
    try:
        parsed = urlparse(raw)
    except ValueError:
        return ""
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        return ""
    path = parsed.path.rstrip("/")
    query_pairs = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if k.lower() not in _TRACKING_QUERY_PARAMS
    ]
    query_pairs.sort()
    normalized = urlunparse((
        parsed.scheme.lower(),
        parsed.netloc.lower(),
        path,
        "",
        urlencode(query_pairs),
        "",
    ))
    return normalized


def _extract_media_hash(media_item: dict[str, Any]) -> str:
    sha = str(media_item.get("sha256") or media_item.get("asset_hash") or "").strip().lower()
    if sha:
        return sha
    src = str(media_item.get("src") or media_item.get("media_src") or "").strip()
    if not src:
        return ""
    m = re.search(r"/([a-f0-9]{12,64})\.(?:png|gif|jpe?g|webp|svg)$", src, re.I)
    if m:
        return m.group(1).lower()
    return ""


def _compute_content_hash(entry: dict[str, Any]) -> str:
    existing = str(entry.get("content_hash") or "").strip()
    if existing:
        return existing
    parts = [
        normalize_title(str(entry.get("title") or "")),
        normalize_title(str(entry.get("summary") or "")),
    ]
    for turn in entry.get("quote_turns") or ():
        if isinstance(turn, dict):
            parts.append(normalize_title(str(turn.get("text") or "")))
    joined = "|".join(p for p in parts if p)
    if not joined:
        return ""
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:24]


def _entry_text(entry: dict[str, Any]) -> str:
    chunks = [
        str(entry.get("title") or ""),
        str(entry.get("summary") or ""),
        str(entry.get("punchline") or ""),
        str(entry.get("deadline_text") or ""),
    ]
    for act in entry.get("action_items") or ():
        chunks.append(str(act))
    return " ".join(c for c in chunks if c)


def extract_entities(entry: dict[str, Any]) -> list[str]:
    """Extract canonical entities plus generic alphanumeric/version tokens."""
    text = _entry_text(entry)
    found: list[str] = []
    seen: set[str] = set()
    for canonical, pattern in _ENTITY_PATTERNS:
        if pattern.search(text) and canonical not in seen:
            seen.add(canonical)
            found.append(canonical)
    for tok in re.findall(r"[a-z][a-z0-9._-]{2,}", text.lower()):
        cleaned = tok.strip("._-")
        if len(cleaned) < 3 or cleaned in _GENERIC_ALPHA_STOPWORDS:
            continue
        if cleaned not in seen:
            seen.add(cleaned)
            found.append(cleaned)
    return found


def _cjk_bigrams(text: str) -> set[str]:
    grams: set[str] = set()
    for seq in re.findall(r"[\u4e00-\u9fff]{2,}", text):
        for i in range(len(seq) - 1):
            bg = seq[i : i + 2]
            if bg not in _GENERIC_CJK_BIGRAMS:
                grams.add(bg)
    return grams


def classify_aspect(entry: dict[str, Any]) -> str:
    """Layer 3 aspect classification to keep troubleshoot/pricing separated from releases."""
    kind = str(entry.get("kind") or "useful")
    if kind == "fun":
        return "general"
    category = str(entry.get("category") or "")
    text = _entry_text(entry)
    has_deadline = bool(str(entry.get("deadline_text") or "").strip())

    if category == "notice_ddl" or has_deadline:
        return "notice_event"
    if _TROUBLESHOOT_RE.search(text):
        return "troubleshoot"
    if _PRICING_QUOTA_RE.search(text):
        return "pricing_quota"
    if category == "tech_tool":
        if _CAPABILITY_EVAL_RE.search(text):
            return "capability_eval"
        if _RELEASE_FEATURE_RE.search(text):
            return "release_feature"
        if _HOWTO_RE.search(text):
            return "howto_guide"
    if entry.get("is_notice") or _NOTICE_RE.search(text):
        return "notice_event"
    if _CAPABILITY_EVAL_RE.search(text):
        return "capability_eval"
    if _RELEASE_FEATURE_RE.search(text):
        return "release_feature"
    if _HOWTO_RE.search(text):
        return "howto_guide"
    return "general"


def _aspects_compatible(a1: str, a2: str) -> bool:
    if a1 == a2:
        return True
    if "troubleshoot" in (a1, a2) or "pricing_quota" in (a1, a2) or "notice_event" in (a1, a2):
        return False
    compat_eval_release = {"capability_eval", "release_feature", "general"}
    if a1 in compat_eval_release and a2 in compat_eval_release:
        return True
    if "howto_guide" in (a1, a2) and "general" in (a1, a2):
        return True
    return False


def _canonical_entities_only(entities: Sequence[str]) -> list[str]:
    canonical_names = {name for name, _ in _ENTITY_PATTERNS}
    return [e for e in entities if e in canonical_names]


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


class _UnionFind:
    def __init__(self, n: int) -> None:
        self.parent = list(range(n))

    def find(self, x: int) -> int:
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: int, b: int) -> bool:
        ra, rb = self.find(a), self.find(b)
        if ra == rb:
            return False
        if ra < rb:
            self.parent[rb] = ra
        else:
            self.parent[ra] = rb
        return True


def _importance_label(val: str) -> str:
    for imp, label in IMPORTANCE_LABELS.items():
        if imp.value == val:
            return label
    return "参考"


def _category_label(kind: str, val: str) -> str:
    mapping = USEFUL_CATEGORY_LABELS if kind == "useful" else FUN_CATEGORY_LABELS
    for cat, label in mapping.items():
        if cat.value == val:
            return label
    return val


def _stable_topic_id(
    kind: str,
    group_entries: Sequence[dict[str, Any]],
    entities: Sequence[str],
    aspect: str,
    used_ids: set[str],
) -> str:
    canonical = _canonical_entities_only(entities)
    if len(group_entries) == 1 and not canonical:
        base = f"t-{str(group_entries[0].get('entry_key') or '')[:16]}"
    elif canonical:
        seed = f"{kind}:{canonical[0]}:{aspect}"
        base = "t-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]
    else:
        norm_t = normalize_title(str(group_entries[0].get("title") or ""))
        seed = f"{kind}:{norm_t or group_entries[0].get('entry_key', '')}"
        base = "t-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]

    candidate = base
    if candidate in used_ids:
        ekey = str(group_entries[0].get("entry_key") or "000000")[:6]
        candidate = f"{base}-{ekey}"
        idx = 2
        while candidate in used_ids:
            candidate = f"{base}-{ekey}-{idx}"
            idx += 1
    used_ids.add(candidate)
    return candidate


def _build_viewpoints(sources: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    if len(sources) <= 1:
        return []
    viewpoints: list[dict[str, Any]] = []
    seen_texts: set[str] = set()
    for src in sources:
        text = str(src.get("summary") or src.get("title") or "").strip()
        if not text or text in seen_texts:
            continue
        seen_texts.add(text)
        if _NEGATIVE_TONE_RE.search(text):
            tone = "caution"
        elif _POSITIVE_TONE_RE.search(text):
            tone = "positive"
        else:
            tone = "neutral"
        viewpoints.append({
            "tone": tone,
            "text": text,
            "refs": [int(src["index"])],
        })
        if len(viewpoints) >= 6:
            break
    return viewpoints


def _build_composite_summary(sources: Sequence[dict[str, Any]], aspect: str) -> str:
    if not sources:
        return ""
    if len(sources) == 1:
        return str(sources[0].get("summary") or sources[0].get("title") or "")
    # Order chronologically (latest first for notice_event amendment summary, or richest summary)
    ordered = sorted(sources, key=lambda s: (str(s.get("day") or ""), str(s.get("timestamp_range") or "")))
    if aspect == "notice_event":
        latest = ordered[-1]
        first = ordered[0]
        latest_sum = str(latest.get("summary") or latest.get("title") or "").strip()
        if latest.get("deadline_text"):
            return f"最新通知（{latest['day']}）：{latest_sum}（有效截止：{latest['deadline_text']}；最早记录：{first['day']}）"
        return f"最新通知（{latest['day']}）：{latest_sum}"

    unique_summaries: list[str] = []
    seen_norm: set[str] = set()
    for src in ordered:
        s_txt = str(src.get("summary") or "").strip()
        if not s_txt:
            continue
        ns = normalize_title(s_txt)
        if ns in seen_norm:
            continue
        seen_norm.add(ns)
        unique_summaries.append(s_txt)
    if not unique_summaries:
        return str(ordered[-1].get("title") or "")
    if len(unique_summaries) == 1:
        return unique_summaries[0]
    combined = " ".join(unique_summaries[:3])
    return combined[:360] + ("..." if len(combined) > 360 else "")


def _assemble_cluster(
    group_entries: Sequence[dict[str, Any]],
    *,
    match_layer: str,
    tracking_map: dict[str, dict[str, Any]],
    reference_day: str,
    prior_days_entries: Sequence[dict[str, Any]],
    used_ids: set[str],
    forced_topic_id: str | None = None,
) -> dict[str, Any]:
    # Sort sources chronologically (oldest to newest) so index 1..N is stable
    ordered = sorted(
        group_entries,
        key=lambda e: (
            str(e.get("day") or ""),
            str(e.get("timestamp_range") or ""),
            str(e.get("entry_key") or ""),
        ),
    )
    kind = str(ordered[0].get("kind") or "useful")
    aspect = classify_aspect(ordered[0])
    for item in ordered[1:]:
        cand_asp = classify_aspect(item)
        if _ASPECT_PRIORITY.index(cand_asp) < _ASPECT_PRIORITY.index(aspect):
            aspect = cand_asp

    # Collect entities
    entity_counts: Counter[str] = Counter()
    for item in ordered:
        for ent in extract_entities(item):
            entity_counts[ent] += 1
    canonical_set = {name for name, _ in _ENTITY_PATTERNS}
    entities = sorted(
        entity_counts.keys(),
        key=lambda e: (0 if e in canonical_set else 1, -entity_counts[e], e),
    )[:8]

    topic_id = forced_topic_id or _stable_topic_id(kind, ordered, entities, aspect, used_ids)
    if forced_topic_id:
        used_ids.add(topic_id)

    # Choose primary entry: highest importance, latest day, longest summary
    primary = min(
        ordered,
        key=lambda e: (
            _IMPORTANCE_RANK.get(str(e.get("importance") or "reference"), 9),
            0 if e.get("is_notice") else 1,
            -len(str(e.get("day") or "")),
            str(e.get("day") or ""),
        ),
    )
    # For multi-day notices/clusters, pick the latest day entry as primary display
    latest_entry = ordered[-1]
    if aspect == "notice_event":
        primary = latest_entry

    days = sorted({str(e.get("day") or "") for e in ordered if e.get("day")})
    first_day = days[0] if days else ""
    last_day = days[-1] if days else ""

    groups_seen: list[str] = []
    for e in ordered:
        cname = str(e.get("chat_name") or e.get("chat_id") or "").strip()
        if cname and cname not in groups_seen:
            groups_seen.append(cname)

    # Build sources, resources, and deduplicate exact duplicates if needed
    sources: list[dict[str, Any]] = []
    resources: list[dict[str, Any]] = []
    seen_res_keys: set[tuple[str, str]] = set()
    image_urls: set[str] = set()

    for idx, e in enumerate(ordered, start=1):
        files = list(e.get("files") or ())
        links = list(e.get("links") or ())
        media = list(e.get("media") or ())
        sources.append({
            "index": idx,
            "entry_key": str(e.get("entry_key") or ""),
            "day": str(e.get("day") or ""),
            "anchor": str(e.get("anchor") or ""),
            "chat_id": str(e.get("chat_id") or ""),
            "chat_name": str(e.get("chat_name") or ""),
            "timestamp_range": str(e.get("timestamp_range") or ""),
            "title": str(e.get("title") or ""),
            "summary": str(e.get("summary") or ""),
            "deadline_text": str(e.get("deadline_text") or ""),
            "action_items": list(e.get("action_items") or ()),
            "files": files,
            "links": links,
            "media": media,
            "quote_turns": list(e.get("quote_turns") or ()),
            "quote_html": str(e.get("quote_html") or ""),
            "duplicate_locations": [
                {
                    "day": str(other.get("day") or ""),
                    "chat_name": str(other.get("chat_name") or ""),
                    "anchor": str(other.get("anchor") or ""),
                }
                for other in ordered
                if other is not e
            ],
        })

        for f in files:
            fname = str(f.get("file_name") or "").strip()
            if not fname:
                continue
            rkey = ("file", fname)
            if rkey not in seen_res_keys:
                seen_res_keys.add(rkey)
                resources.append({
                    "type": "file",
                    "title": fname,
                    "url": "",
                    "media_src": "",
                    "file_name": fname,
                    "size_text": str(f.get("size_text") or ""),
                    "has_local_file": bool(f.get("has_local_file", False)),
                    "source_idx": idx,
                })

        for lk in links:
            url = str(lk.get("url") or "").strip()
            norm_u = normalize_url(url)
            if not url:
                continue
            rkey = ("link", norm_u or url)
            if rkey not in seen_res_keys:
                seen_res_keys.add(rkey)
                resources.append({
                    "type": "link",
                    "title": str(lk.get("title") or url),
                    "url": url,
                    "media_src": "",
                    "file_name": "",
                    "size_text": "",
                    "has_local_file": False,
                    "source_idx": idx,
                })

        for m in media:
            msrc = str(m.get("src") or m.get("media_src") or "").strip()
            if not msrc:
                continue
            image_urls.add(msrc)
            rkey = ("image", msrc)
            if rkey not in seen_res_keys:
                seen_res_keys.add(rkey)
                resources.append({
                    "type": "image",
                    "title": str(m.get("caption") or e.get("title") or "图片"),
                    "url": "",
                    "media_src": msrc,
                    "file_name": "",
                    "size_text": "",
                    "has_local_file": True,
                    "source_idx": idx,
                })

    # Compute today_progress
    today_progress: list[str] = []
    target_day = reference_day or last_day
    if target_day:
        prior_same_topic = False
        if len(days) > 1 and target_day == last_day:
            prior_same_topic = True
        elif prior_days_entries:
            canon_set = set(_canonical_entities_only(entities))
            for pe in prior_days_entries:
                if str(pe.get("kind") or "useful") != kind:
                    continue
                if str(pe.get("day") or "") >= target_day:
                    continue
                pe_canon = set(_canonical_entities_only(extract_entities(pe)))
                if canon_set and (canon_set & pe_canon) and _aspects_compatible(aspect, classify_aspect(pe)):
                    prior_same_topic = True
                    break
        if prior_same_topic:
            for src in sources:
                if src["day"] == target_day:
                    prog_text = src["summary"] or src["title"]
                    if prog_text:
                        today_progress.append(f"[{src['chat_name']}] {prog_text}")

    # Tracking state
    track_rec = tracking_map.get(topic_id, {})
    status = str(track_rec.get("status") or "none")
    has_new_progress = bool(
        status == "tracking"
        and (
            bool(today_progress)
            or (
                track_rec.get("last_seen_day")
                and last_day > str(track_rec.get("last_seen_day") or "")
            )
        )
    )
    if status == "ended":
        display_state = "ended"
    elif status == "tracking":
        display_state = "updated" if has_new_progress else "tracking"
    else:
        display_state = "none"

    importance_val = str(
        min(
            (str(e.get("importance") or "reference") for e in ordered),
            key=lambda v: _IMPORTANCE_RANK.get(v, 9),
        )
    )
    cat_val = str(primary.get("category") or ("tech_tool" if kind == "useful" else "banter"))
    cat_label = str(primary.get("category_label") or _category_label(kind, cat_val))
    imp_label = str(primary.get("importance_label") or _importance_label(importance_val))

    deadline_text = ""
    for src in reversed(sources):
        if src["deadline_text"]:
            deadline_text = src["deadline_text"]
            break

    return {
        "topic_id": topic_id,
        "title": str(primary.get("title") or ""),
        "kind": kind,
        "category": cat_val,
        "category_label": cat_label,
        "importance": importance_val,
        "importance_label": imp_label,
        "is_notice": any(bool(e.get("is_notice")) for e in ordered),
        "needs_reply": any(bool(e.get("needs_reply")) for e in ordered),
        "deadline_text": deadline_text,
        "first_day": first_day,
        "last_day": last_day,
        "days": days,
        "groups": groups_seen,
        "group_count": len(groups_seen),
        "record_count": len(ordered),
        "image_count": len(image_urls),
        "resource_count": len(resources),
        "is_cluster": len(ordered) > 1,
        "aspect": aspect,
        "entities": entities,
        "composite_summary": _build_composite_summary(sources, aspect),
        "today_progress": today_progress,
        "viewpoints": _build_viewpoints(sources),
        "resources": resources,
        "sources": sources,
        "tracking": {
            "status": status,
            "display_state": display_state,
            "has_new_progress": has_new_progress,
            "followed_at": int(track_rec.get("followed_at") or 0),
        },
        "can_split": len(ordered) > 1,
        "merge_candidates": [],
        "primary_entry_key": str(primary.get("entry_key") or ""),
        "primary_anchor": str(primary.get("anchor") or ""),
        "primary_day": str(primary.get("day") or ""),
        "match_layer": match_layer,
    }


def cluster_entries(
    entries: Sequence[dict[str, Any]],
    *,
    overrides: Sequence[dict[str, Any]] = (),
    tracking_map: dict[str, dict[str, Any]] | None = None,
    reference_day: str = "",
    prior_days_entries: Sequence[dict[str, Any]] = (),
) -> list[dict[str, Any]]:
    """Run deterministic 3-layer clustering with user override support."""
    items = [dict(e) for e in entries]
    if not items:
        return []

    n = len(items)
    uf = _UnionFind(n)
    layer_for_pair: dict[tuple[int, int], str] = {}

    # Precompute features per entry
    kinds = [str(e.get("kind") or "useful") for e in items]
    msg_id_sets = [set(str(x) for x in (e.get("source_message_ids") or ()) if x) for e in items]
    content_hashes = [_compute_content_hash(e) for e in items]
    norm_titles = [normalize_title(str(e.get("title") or "")) for e in items]
    url_sets = [
        {normalize_url(str(lk.get("url") or "")) for lk in (e.get("links") or ()) if normalize_url(str(lk.get("url") or ""))}
        for e in items
    ]
    media_hash_sets = [
        {_extract_media_hash(m) for m in (e.get("media") or ()) if _extract_media_hash(m)}
        for e in items
    ]
    aspects = [classify_aspect(e) for e in items]
    entities_list = [extract_entities(e) for e in items]
    canonical_sets = [set(_canonical_entities_only(ents)) for ents in entities_list]
    bigrams_list = [_cjk_bigrams(_entry_text(e)) for e in items]
    chat_ids = [str(e.get("chat_id") or "") for e in items]

    # Layer 1 & Layer 2+3 pairwise linking
    for i in range(n):
        for j in range(i + 1, n):
            if kinds[i] != kinds[j]:
                continue

            # Layer 1: Exact signals
            l1_match = False
            if msg_id_sets[i] and msg_id_sets[j] and (msg_id_sets[i] & msg_id_sets[j]):
                l1_match = True
            elif content_hashes[i] and content_hashes[i] == content_hashes[j]:
                l1_match = True
            elif url_sets[i] and url_sets[j] and (url_sets[i] & url_sets[j]) and (
                kinds[i] == "fun" or _aspects_compatible(aspects[i], aspects[j])
            ):
                l1_match = True
            elif media_hash_sets[i] and media_hash_sets[j] and (media_hash_sets[i] & media_hash_sets[j]):
                l1_match = True
            elif norm_titles[i] and len(norm_titles[i]) >= 4 and norm_titles[i] == norm_titles[j]:
                l1_match = True

            if l1_match:
                uf.union(i, j)
                layer_for_pair[(i, j)] = "exact"
                continue

            # Layer 2 + Layer 3
            if kinds[i] == "fun":
                # Fun only merges exact/near-exact or same-group same-entity duplicates
                if chat_ids[i] and chat_ids[i] == chat_ids[j]:
                    if (canonical_sets[i] & canonical_sets[j]) or _jaccard(bigrams_list[i], bigrams_list[j]) >= 0.45:
                        uf.union(i, j)
                        layer_for_pair[(i, j)] = "entity"
                continue

            # Useful entries: enforce Layer 3 aspect separation
            if not _aspects_compatible(aspects[i], aspects[j]):
                continue

            shared_canon = canonical_sets[i] & canonical_sets[j]
            if shared_canon:
                # Special guard: if both only share 'codex' and one is a different tool/topic,
                # check if they have conflicting secondary canonical entities
                if shared_canon == {"codex"} and (
                    (canonical_sets[i] - {"codex"}) and (canonical_sets[j] - {"codex"})
                    and not ((canonical_sets[i] - {"codex"}) & (canonical_sets[j] - {"codex"}))
                ):
                    continue
                uf.union(i, j)
                layer_for_pair[(i, j)] = "entity"
                continue

            # Fallback bigram + token recall within same aspect (strict to avoid transitive chaining)
            shared_bg = bigrams_list[i] & bigrams_list[j]
            jac = _jaccard(bigrams_list[i], bigrams_list[j])
            if aspects[i] == "notice_event":
                if len(shared_bg) >= 3 and jac >= 0.40:
                    uf.union(i, j)
                    layer_for_pair[(i, j)] = "entity"
            elif aspects[i] == "pricing_quota":
                if len(shared_bg) >= 3 and jac >= 0.40:
                    uf.union(i, j)
                    layer_for_pair[(i, j)] = "entity"

    # Group indices by root
    groups_map: dict[int, list[int]] = defaultdict(list)
    for idx in range(n):
        groups_map[uf.find(idx)].append(idx)

    # Assemble initial clusters to get deterministic topic_ids
    used_ids: set[str] = set()
    t_map = tracking_map or {}
    clusters: list[dict[str, Any]] = []
    for idxs in groups_map.values():
        grp_items = [items[k] for k in idxs]
        if len(idxs) == 1:
            mlayer = "single"
        else:
            mlayer = "exact" if any(
                layer_for_pair.get((min(a, b), max(a, b))) == "exact"
                for a in idxs for b in idxs if a != b
            ) else "entity"
        clusters.append(
            _assemble_cluster(
                grp_items,
                match_layer=mlayer,
                tracking_map=t_map,
                reference_day=reference_day,
                prior_days_entries=prior_days_entries,
                used_ids=used_ids,
            )
        )

    # Apply overrides (split / merge)
    if overrides:
        # Map entry_key -> entry dict
        entry_by_key = {str(e.get("entry_key") or ""): e for e in items}
        # Represent clusters as mutable list of (topic_id, list[entry], match_layer)
        mutable: list[dict[str, Any]] = [
            {
                "topic_id": c["topic_id"],
                "entries": [entry_by_key[s["entry_key"]] for s in c["sources"] if s["entry_key"] in entry_by_key],
                "match_layer": c["match_layer"],
                "forced_id": False,
            }
            for c in clusters
        ]
        for ov in overrides:
            action = str(ov.get("action") or "").strip().lower()
            payload = ov.get("payload") if isinstance(ov.get("payload"), dict) else ov
            if action == "split":
                from_tid = str(payload.get("from_topic_id") or payload.get("topic_id") or "")
                ekey = str(payload.get("entry_key") or "")
                for idx, mc in enumerate(mutable):
                    if mc["topic_id"] == from_tid:
                        if ekey == "*":
                            if len(mc["entries"]) > 1:
                                detached = mc["entries"][1:]
                                mc["entries"] = mc["entries"][:1]
                                mc["match_layer"] = "override"
                                for d_entry in detached:
                                    mutable.append({
                                        "topic_id": f"t-{str(d_entry.get('entry_key') or '')[:16]}",
                                        "entries": [d_entry],
                                        "match_layer": "override",
                                        "forced_id": True,
                                    })
                        elif ekey:
                            remaining = [e for e in mc["entries"] if str(e.get("entry_key") or "") != ekey]
                            removed = [e for e in mc["entries"] if str(e.get("entry_key") or "") == ekey]
                            if removed and remaining:
                                mc["entries"] = remaining
                                mc["match_layer"] = "override"
                                for d_entry in removed:
                                    mutable.append({
                                        "topic_id": f"t-{str(d_entry.get('entry_key') or '')[:16]}",
                                        "entries": [d_entry],
                                        "match_layer": "override",
                                        "forced_id": True,
                                    })
                        break
            elif action == "merge":
                src_tid = str(payload.get("source_topic_id") or payload.get("topic_id") or "")
                tgt_tid = str(payload.get("target_topic_id") or "")
                if src_tid and tgt_tid and src_tid != tgt_tid:
                    src_idx = next((i for i, m in enumerate(mutable) if m["topic_id"] == src_tid), None)
                    tgt_idx = next((i for i, m in enumerate(mutable) if m["topic_id"] == tgt_tid), None)
                    if src_idx is not None and tgt_idx is not None:
                        mutable[tgt_idx]["entries"].extend(mutable[src_idx]["entries"])
                        mutable[tgt_idx]["match_layer"] = "override"
                        mutable.pop(src_idx)

        used_ids_2: set[str] = set()
        clusters = [
            _assemble_cluster(
                mc["entries"],
                match_layer=mc["match_layer"],
                tracking_map=t_map,
                reference_day=reference_day,
                prior_days_entries=prior_days_entries,
                used_ids=used_ids_2,
                forced_topic_id=mc["topic_id"] if mc["forced_id"] else None,
            )
            for mc in mutable
            if mc["entries"]
        ]

    # Populate merge_candidates (same kind, overlapping entities or aspect)
    for i, ci in enumerate(clusters):
        cands: list[dict[str, str]] = []
        ents_i = set(ci["entities"])
        for j, cj in enumerate(clusters):
            if i == j or ci["kind"] != cj["kind"]:
                continue
            ents_j = set(cj["entities"])
            if (ents_i & ents_j) or (ci["aspect"] == cj["aspect"] and ci["aspect"] != "general"):
                cands.append({"topic_id": cj["topic_id"], "title": cj["title"]})
            if len(cands) >= 6:
                break
        ci["merge_candidates"] = cands

    # Deterministic output ordering: notice/urgent first, then multi-record clusters, then latest day
    clusters.sort(
        key=lambda c: (
            0 if c["kind"] == "useful" else 1,
            _IMPORTANCE_RANK.get(c["importance"], 9),
            0 if c["is_notice"] else 1,
            0 if c["needs_reply"] else 1,
            -c["record_count"],
            c["topic_id"],
        )
    )
    return clusters
