"""Editorial rules shared by the model and local extractive paths."""

from __future__ import annotations

import re
from collections import Counter
from typing import Mapping, Sequence

from ..feedback import ReadingPreferences
from ..models import (
    FunCategory, FunEntry, GroupConfig, GroupProfile, MediaStatus, ResolvedMedia,
    UsefulCategory, UsefulEntry, UsefulImportance,
)

# A reseller can share genuinely useful product news alongside its customer service traffic.
_SUPPORT = re.compile(
    r"状态页|status\.openai\.com|(?:服务|平台|模型|接口|API|官网|登录|调用|分组|线路|号池|节点|中转|渠道).{0,14}"
    r"(?:拥挤|拥堵|异常|断连|波动|炸了|故障|限流|超时|失败|报错|错误|降级|不稳定|不可用|宕机|恢复正常|监控)"
    r"|错误率|报错监控|限流|切换(?:分组|线路|渠道)|(?:切换|重试).{0,6}(?:VIP|分组)|[45]0[0234]\s*(?:错误|报错)"
    r"|(?<!\d)(?:429|502|503|504)(?!\d).{0,20}(?:排查|重试|错误|报错|拥堵|故障|限流)"
    r"|(?:报错|错误码|状态码|HTTP|限流|API Error|error code).{0,10}(?:429|502|503|504)"
    r"|(?:切|换|改用).{0,6}(?:分组|备用线路)|分组切|会话池已满|请稍后重试|(?<!\d)(?:429|503)(?!\d).{0,8}(?:炸了|限速|繁忙)"
    r"|(?:售后|客服|工单|补偿|开票|发票申请|密码重置|重置密码|余额不足|退款|充值不到账)"
    r"|(?:账号|账户|号池|共享号|拼车|车队).{0,12}(?:封禁|风控|降智|封号|大封|寿命|涨价|到期|异常)"
    r"|(?:codex|claude|gpt|api|vip).{0,18}(?:断流|断连|失败|超时|重试|报错|错误|不可用|分组故障|负载过高)"
    r"|cloudflare.{0,12}(?:故障|错误|验证|失败)|服务恢复|故障排查|倍率确认|降智(?:降速|预警)|missing field",
    re.I,
)
_PRODUCT = re.compile(
    r"限时免费|免费(?:使用|开放|体验|额度|试用)|(?:上下文|context).{0,8}\d+\s*[km]|\d+(?:\.\d+)?\s*[km]\s*(?:的)?(?:上下文|context)"
    r"|(?:发布|开放|推出|上线|升级|更新至|新增|支持|合并|整合|推出).{0,25}"
    r"(?:新模型|多模态|客户端|上下文|推理|模式|功能|模型权重|开源|新版本|工具调用|API|GPT|Claude|DeepSeek|Flash|Gemini|Qwen)"
    r"|支持.{0,6}自己的\s*(?:api|密钥).{0,6}(?:接入|接到)|(?:模型|GPT|Claude|DeepSeek|Flash|Gemini|Qwen|Codex|聊天与工作模式).{0,26}"
    r"(?:正式发布|发布新|新增|合一|合并|开放使用|全量上线|开源|更新至|支持.{1,12}输入|降价|价格下调)",
    re.I,
)


_CARPOOL_AD = re.compile(
    r"wzyp\.cn"
    r"|二车过夜|纯二车|长效[二头三]车|[二头三]车长效|首车头车|头车|首车|特价车|长效车|三车|二长|(?<![一三四五六七八九十\d])二车"
    r"|(?<![a-z0-9])[235]x?\s*长效|带母|包车|不保降智"
    r"|保半小时智商|保智商|报\s*\d+\s*(?:h|小时)智商|质保\s*(?:\d+\s*(?:h|小时|天|日)|首登|降智|多久)"
    r"|\d{1,2}\s*点踢"
    r"|母号|发卡网?|上车链接|拼车(?:链接|上车|车位|发车|群|优惠)?"
    r"|资格号(?:拉闸|涨价|没货|断货|缺货)?|(?:十|百|千|万)\s*起\s*\d{1,4}"
    r"|(?<![a-z0-9])[25]x\s*team(?![a-z0-9])|(?<![a-z0-9])team\s*[25]x(?![a-z0-9])|[25]x\s*(?:周限|短时效|长效)"
    r"|(?:成品号|资格号|低价号|team\s*账号).{0,18}(?:涨价|拉闸|现货|库存|失效|报价|周限|短时效|长效)"
    r"|(?:收|出|卖|买)\s*(?:头车|二车|三车|成品号|母号|独享号|资格号)",
    re.I,
)


def is_carpool_ad(text: str) -> bool:
    """Detect deterministic carpool/reseller/account-sharing ad spam."""
    if not text:
        return False
    return bool(_CARPOOL_AD.search(text))


def matches_custom_mute(text: str, custom_mute_keywords: Sequence[str] = ()) -> bool:
    """Return True if text matches any user-configured custom mute keyword."""
    if not text or not custom_mute_keywords:
        return False
    lowered = text.lower()
    for kw in custom_mute_keywords:
        token = str(kw or "").strip().lower()
        if token and token in lowered:
            return True
    return False


def tech_signal(text: str) -> int:
    """Positive for capabilities and availability, negative for operational support."""
    if _SUPPORT.search(text) or _CARPOOL_AD.search(text):
        return -1
    return int(bool(_PRODUCT.search(text)))


def curate_useful(
    entries: Sequence[UsefulEntry],
    groups: Mapping[str, GroupConfig],
    *,
    block_carpool_ads: bool = True,
    custom_mute_keywords: Sequence[str] = (),
) -> list[UsefulEntry]:
    result = []
    for entry in entries:
        group = groups.get(entry.chat_id)
        blob = " ".join(
            [
                entry.title,
                entry.summary,
                *(link.url for link in entry.links),
                *(turn.text for turn in entry.quote_turns),
                *(turn.reply_text for turn in entry.quote_turns if turn.reply_text),
            ]
        )
        if custom_mute_keywords and matches_custom_mute(blob, custom_mute_keywords):
            continue
        if block_carpool_ads and (group is None or group.profile != GroupProfile.STUDY_NOTICE):
            if is_carpool_ad(blob):
                continue
        if group and group.profile == GroupProfile.TECH_CURATED:
            signal = tech_signal(entry.title) or tech_signal(entry.summary)
            if signal < 0:
                continue
            if not signal and any(tech_signal(t.text) < 0 for t in entry.quote_turns) and (
                "售后" in entry.chat_name or all(tech_signal(t.text) <= 0 for t in entry.quote_turns)
            ):
                continue
            if signal > 0:
                entry = entry.model_copy(update={
                    "category": UsefulCategory.TECH_TOOL, "importance": UsefulImportance.IMPORTANT,
                    # A promotional end date belongs in the summary, not the school reminder list.
                    "deadline_text": None,
                })
            elif not entry.needs_reply:
                # Technical chatter must not pollute the school reminder inbox via casual dates or NOTICE_DDL.
                updates: dict[str, object] = {}
                if entry.deadline_text:
                    updates["deadline_text"] = None
                if entry.category == UsefulCategory.NOTICE_DDL:
                    updates["category"] = UsefulCategory.TECH_TOOL
                    if entry.importance == UsefulImportance.URGENT:
                        updates["importance"] = UsefulImportance.IMPORTANT
                if updates:
                    entry = entry.model_copy(update=updates)
        result.append(entry)
    return result


def _tokens(text: str) -> set[str]:
    out = set()
    for word in re.findall(r"[\u3400-\u9fff]{3,}|[a-z][a-z0-9-]{2,}", text.lower()):
        if word.isascii():
            out.add(word)
        else:
            out.update(word[i:i+3] for i in range(len(word)-2))
    return out


def curate_fun(
    entries: Sequence[FunEntry], groups: Mapping[str, GroupConfig],
    media_map: Mapping[str, ResolvedMedia], preferences: ReadingPreferences,
    *,
    block_carpool_ads: bool = True,
    custom_mute_keywords: Sequence[str] = (),
) -> list[FunEntry]:
    """Pick self-contained scenes, not one headline per 40-message processing window."""
    participants: dict[str, set[str]] = {}
    for entry in entries:
        names = participants.setdefault(entry.chat_id, set())
        for turn in entry.quote_turns:
            names.update(_tokens(turn.sender))
            names.update(_tokens(turn.reply_sender))

    def rank(entry: FunEntry) -> tuple:
        photo = any(mid in media_map and media_map[mid].status == MediaStatus.RESOLVED for mid in entry.media_ids)
        multi_turn = len(entry.quote_turns) >= 2
        dialogue = len({t.sender for t in entry.quote_turns}) > 1
        reply = any(t.reply_index is not None for t in entry.quote_turns)
        standalone_pic = entry.category == FunCategory.PICTURE and not multi_turn
        return (
            -preferences.entry_score(entry),
            int(standalone_pic),
            -int(dialogue and photo),
            -int(multi_turn and (dialogue or photo)),
            -int(photo),
            -int(dialogue),
            -int(reply),
            entry.timestamp_range,
        )

    picked, used_media = [], set()
    count, by_group = Counter(), Counter()
    topics, names, sources, phrases = set(), set(), set(), set()
    for entry in sorted(entries, key=rank):
        cid = entry.chat_id
        blob = " ".join(
            [
                entry.title,
                entry.summary,
                entry.punchline,
                *(t.text for t in entry.quote_turns),
                *(t.reply_text for t in entry.quote_turns if t.reply_text),
            ]
        )
        if custom_mute_keywords and matches_custom_mute(blob, custom_mute_keywords):
            continue
        if block_carpool_ads and (cid not in groups or groups[cid].profile != GroupProfile.STUDY_NOTICE):
            if is_carpool_ad(blob):
                continue
        if cid in groups and groups[cid].profile == GroupProfile.TECH_CURATED and tech_signal(entry.title + " " + entry.summary) < 0:
            continue
        category = entry.category
        lane = "photo" if category == FunCategory.PICTURE else "share" if category == FunCategory.FORWARD else "chat"
        if count[lane] >= {"photo": 3, "share": 2, "chat": 5}[lane] or by_group[cid, lane] >= 2:
            continue
        evidence = {(cid, mid) for mid in entry.source_message_ids}
        pictures = {
            media_map[mid].sha256 or media_map[mid].asset_rel_path or mid for mid in entry.media_ids
            if mid in media_map and media_map[mid].status == MediaStatus.RESOLVED
        }
        topic = re.sub(r"[\W_]", "", entry.topic.lower())
        headline = re.sub(r"[\W_]", "", entry.title.lower())
        aliases = {(cid, token) for token in _tokens(entry.title + " " + entry.summary) & participants[cid]}
        words = _tokens(entry.title + " " + entry.punchline)
        if pictures & used_media or (topic and (cid, topic) in topics) or headline in phrases:
            continue
        if lane == "chat" and (aliases & names or evidence & sources):
            continue
        if lane == "chat" and any(
            c.chat_id == cid and len(words) >= 3 and
            len(words & _tokens(c.title + " " + c.punchline)) >= max(3, len(words) * .55)
            for c in picked
        ):
            continue
        picked.append(entry)
        count[lane] += 1
        by_group[cid, lane] += 1
        used_media.update(pictures)
        phrases.add(headline)
        if topic:
            topics.add((cid, topic))
        if lane == "chat":
            names.update(aliases)
            sources.update(evidence)
    return picked
