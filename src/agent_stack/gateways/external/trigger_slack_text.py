"""Slack Block Kit / attachments 富文本提取（从 triggers.py 分出的纯函数面）。"""
from __future__ import annotations

import re

from agent_stack.gateways.external.trigger_base import TriggerError

_SLACK_MENTION = re.compile(r"<@[A-Za-z0-9]+(?:\|[^>]*)?>\s*")


def _strip_slack_mention_prefix(text: str) -> str:
    """只剥正文开头的 @提及前缀（app_mention 的 @机器人）。

    正文中间的提及是任务内容（如附件 fields 里的值班人
    <@U9>、blocks fields 的负责人），全文替换会误删，
    只剥行首连续提及。
    """
    cleaned = text.lstrip()
    while True:
        stripped = _SLACK_MENTION.sub("", cleaned, count=1) \
            if _SLACK_MENTION.match(cleaned) else cleaned
        if stripped == cleaned:
            return cleaned.strip()
        cleaned = stripped.lstrip()


def _slack_text_obj(obj: object, where: str) -> str:
    """Block Kit 文本对象 {type: mrkdwn|plain_text, text} 取文本。

    形状不对抛 TriggerError：文本字段不是字符串时拿 str() 拼
    正文等于编造，宁可明确拒绝让部署层看见形状漂移。
    """
    if not isinstance(obj, dict) \
            or obj.get("type") not in ("mrkdwn", "plain_text") \
            or not isinstance(obj.get("text"), str):
        raise TriggerError(f"Slack blocks {where} 不是文本对象形状"
                           "（{{type: mrkdwn|plain_text, text: str}}）")
    return obj["text"]


def _slack_inline_text(elements: object, where: str) -> str:
    """rich_text 内联元素列拼一行文本。

    已知类型字段类型不对抛 TriggerError；未知类型跳过不编造
    （Slack 新增内联类型向前兼容，跳过不等于伪造其内容）。
    提及类元素还原成 mrkdwn 形状（<@U…> 等），与 text 字段
    同口径，后续剥 @机器人 前缀逻辑不用分叉。
    """
    if not isinstance(elements, list):
        raise TriggerError(f"Slack blocks {where} elements 不是列表")
    parts: list[str] = []
    for i, el in enumerate(elements):
        at = f"{where}[{i}]"
        if not isinstance(el, dict) \
                or not isinstance(el.get("type"), str) \
                or not el["type"]:
            raise TriggerError(f"Slack blocks {at} 不是带 type 的对象")
        kind = el["type"]
        if kind == "text":
            if not isinstance(el.get("text"), str):
                raise TriggerError(f"Slack blocks {at} text 不是字符串")
            parts.append(el["text"])
        elif kind == "link":
            url = el.get("url")
            label = el.get("text")
            if not isinstance(url, str) or not url \
                    or (label is not None
                        and not isinstance(label, str)):
                raise TriggerError(f"Slack blocks {at} link 缺 url 字符串")
            parts.append(f"{label} ({url})"
                         if label and label != url else url)
        elif kind in ("user", "channel", "usergroup"):
            key = {"user": "user_id", "channel": "channel_id",
                   "usergroup": "usergroup_id"}[kind]
            ident = el.get(key)
            if not isinstance(ident, str) or not ident:
                raise TriggerError(f"Slack blocks {at} {kind} 缺 {key}")
            parts.append({"user": f"<@{ident}>",
                          "channel": f"<#{ident}>",
                          "usergroup": f"<!subteam^{ident}>"}[kind])
        elif kind == "emoji":
            name = el.get("name")
            if not isinstance(name, str) or not name:
                raise TriggerError(f"Slack blocks {at} emoji 缺 name")
            parts.append(f":{name}:")
        elif kind == "broadcast":
            rng = el.get("range")
            if rng not in ("here", "channel", "everyone"):
                raise TriggerError(
                    f"Slack blocks {at} broadcast range 不在词表")
            parts.append(f"@{rng}")
        elif kind == "date":
            fallback = el.get("fallback")
            stamp = el.get("timestamp")
            if isinstance(fallback, str) and fallback:
                parts.append(fallback)
            elif isinstance(stamp, (int, float)) \
                    and not isinstance(stamp, bool):
                parts.append(str(int(stamp)))
            else:
                raise TriggerError(
                    f"Slack blocks {at} date 缺 fallback/timestamp")
        elif kind == "color":
            if not isinstance(el.get("value"), str):
                raise TriggerError(f"Slack blocks {at} color 缺 value")
            # 颜色不承载任务文本，校验形状后不拼进正文。
        # 未知内联类型：跳过，不编造其文本。
    return "".join(parts)


def _slack_rich_text_lines(block: dict, where: str) -> list[str]:
    """rich_text block → 行列表（section/list/preformatted/quote）。"""
    elements = block.get("elements")
    if not isinstance(elements, list):
        raise TriggerError(f"Slack blocks {where} rich_text 缺 elements 列表")
    lines: list[str] = []
    for i, sub in enumerate(elements):
        at = f"{where}.elements[{i}]"
        if not isinstance(sub, dict) \
                or not isinstance(sub.get("type"), str) \
                or not sub["type"]:
            raise TriggerError(f"Slack blocks {at} 不是带 type 的对象")
        kind = sub["type"]
        if kind in ("rich_text_section", "rich_text_preformatted"):
            lines.append(_slack_inline_text(sub.get("elements"), at))
        elif kind == "rich_text_quote":
            text = _slack_inline_text(sub.get("elements"), at)
            lines.append(f"> {text}" if text.strip() else "")
        elif kind == "rich_text_list":
            style = sub.get("style", "bullet")
            indent = sub.get("indent", 0)
            items = sub.get("elements")
            if style not in ("bullet", "ordered") \
                    or not isinstance(indent, int) \
                    or isinstance(indent, bool) or indent < 0 \
                    or not isinstance(items, list):
                raise TriggerError(
                    f"Slack blocks {at} rich_text_list 形状不对")
            pad = "  " * min(indent, 10)
            for j, item in enumerate(items):
                if not isinstance(item, dict) \
                        or item.get("type") != "rich_text_section":
                    raise TriggerError(
                        f"Slack blocks {at}[{j}] 不是 rich_text_section")
                text = _slack_inline_text(
                    item.get("elements"), f"{at}[{j}]")
                mark = f"{j + 1}. " if style == "ordered" else "- "
                lines.append(f"{pad}{mark}{text}")
        # 未知 rich_text 子类型：跳过，不编造。
    return lines


def extract_slack_blocks_text(blocks: object) -> str:
    """Slack Block Kit blocks → 纯文本正文（行间 \\n）。

    认 rich_text / section（text+fields）/ header / context，
    image 的 title/alt_text 是真文本一并取；divider/actions
    等无文本 block 与未知类型跳过不编造。已知形状坏掉抛
    TriggerError 明确拒绝。提取为空返回空串，由调用方决定
    回退 text 字段还是按正文为空拒绝。
    """
    if not isinstance(blocks, list):
        raise TriggerError("Slack event blocks 不是列表，形状不符")
    lines: list[str] = []
    for i, block in enumerate(blocks):
        where = f"blocks[{i}]"
        if not isinstance(block, dict) \
                or not isinstance(block.get("type"), str) \
                or not block["type"]:
            raise TriggerError(f"Slack {where} 不是带 type 的对象")
        kind = block["type"]
        if kind == "rich_text":
            lines.extend(_slack_rich_text_lines(block, where))
        elif kind == "section":
            text_obj, fields = block.get("text"), block.get("fields")
            if text_obj is None and fields is None:
                raise TriggerError(
                    f"Slack {where} section 缺 text/fields")
            if text_obj is not None:
                lines.append(_slack_text_obj(text_obj, f"{where}.text"))
            if fields is not None:
                if not isinstance(fields, list):
                    raise TriggerError(
                        f"Slack {where} section fields 不是列表")
                lines.extend(_slack_text_obj(f, f"{where}.fields[{j}]")
                             for j, f in enumerate(fields))
        elif kind == "header":
            lines.append(_slack_text_obj(block.get("text"),
                                         f"{where}.text"))
        elif kind == "context":
            elements = block.get("elements")
            if not isinstance(elements, list):
                raise TriggerError(
                    f"Slack {where} context 缺 elements 列表")
            parts = []
            for j, el in enumerate(elements):
                at = f"{where}.elements[{j}]"
                if not isinstance(el, dict) \
                        or not isinstance(el.get("type"), str):
                    raise TriggerError(f"Slack {at} 不是带 type 的对象")
                if el["type"] in ("mrkdwn", "plain_text"):
                    parts.append(_slack_text_obj(el, at))
                elif el["type"] == "image":
                    alt = el.get("alt_text")
                    if alt is not None and not isinstance(alt, str):
                        raise TriggerError(f"Slack {at} alt_text 不是字符串")
                    if alt:
                        parts.append(alt)
                # 未知 context 元素跳过不编造。
            if parts:
                lines.append(" ".join(parts))
        elif kind == "image":
            title, alt = block.get("title"), block.get("alt_text")
            if title is not None:
                lines.append(_slack_text_obj(title, f"{where}.title"))
            if alt is not None:
                if not isinstance(alt, str):
                    raise TriggerError(f"Slack {where} alt_text 不是字符串")
                if alt:
                    lines.append(alt)
        # divider/actions/input 等无任务文本与未知类型：跳过。
    return "\n".join(lines).strip("\n")


def _slack_attachment_str(att: dict, key: str, where: str) -> str:
    """attachment 文本字段取字符串：缺失/None 按无此字段，
    非字符串抛 TriggerError（与 blocks 文本字段同口径，
    不拿 repr 拼正文）。"""
    value = att.get(key)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise TriggerError(
            f"Slack {where}.{key} 不是字符串，形状不符")
    return value


def extract_slack_attachments_text(attachments: object) -> str:
    """Slack attachments 附件列 → 纯文本正文（行间 \\n）。

    逐个附件提取 pretext/title/text/fields；attachment 内嵌
    blocks（Block Kit 附件形态）走 extract_slack_blocks_text
    且优先于该附件的结构化字段。`fallback` 是给不支持附件
    渲染的客户端的纯文本摘要，与 title/text 内容重复，只在
    该附件提取不到其它文本时才用。color/author/footer/ts
    等元数据不拼正文。已知形状坏掉（非列表、附件非对象、
    文本字段非字符串、fields 非列表/字段缺 title 与 value）
    抛 TriggerError 明确拒绝；空附件不产行。提取为空返回
    空串，由调用方决定回退 text 还是按正文为空拒绝。
    """
    if not isinstance(attachments, list):
        raise TriggerError(
            "Slack event attachments 不是列表，形状不符")
    lines: list[str] = []
    for i, att in enumerate(attachments):
        where = f"attachments[{i}]"
        if not isinstance(att, dict):
            raise TriggerError(f"Slack {where} 不是对象，形状不符")
        # 先把已知文本字段全部校验一遍：形状坏掉明确拒绝，
        # 不因内嵌 blocks 优先就静默忽略坏字段。
        pretext = _slack_attachment_str(att, "pretext", where)
        title = _slack_attachment_str(att, "title", where)
        title_link = _slack_attachment_str(att, "title_link", where)
        text = _slack_attachment_str(att, "text", where)
        fallback = _slack_attachment_str(att, "fallback", where)
        fields = att.get("fields")
        field_lines: list[str] = []
        if fields is not None:
            if not isinstance(fields, list):
                raise TriggerError(
                    f"Slack {where}.fields 不是列表，形状不符")
            for j, fld in enumerate(fields):
                at = f"{where}.fields[{j}]"
                if not isinstance(fld, dict):
                    raise TriggerError(
                        f"Slack {at} 不是对象，形状不符")
                f_title = _slack_attachment_str(fld, "title", at)
                f_value = _slack_attachment_str(fld, "value", at)
                short = fld.get("short")
                if short is not None and not isinstance(short, bool):
                    raise TriggerError(
                        f"Slack {at}.short 不是布尔，形状不符")
                if not f_title and not f_value:
                    raise TriggerError(
                        f"Slack {at} 缺 title 与 value，形状不符")
                field_lines.append(
                    f"{f_title}：{f_value}"
                    if f_title and f_value else f_title or f_value)
        att_lines: list[str] = []
        if att.get("blocks") is not None:
            blocks_text = extract_slack_blocks_text(att["blocks"])
            if blocks_text.strip():
                att_lines.extend(blocks_text.splitlines())
        if not att_lines:
            if pretext.strip():
                att_lines.append(pretext)
            if title.strip():
                att_lines.append(
                    f"{title} ({title_link})"
                    if title_link and title_link != title else title)
            if text.strip():
                att_lines.append(text)
            att_lines.extend(field_lines)
        if not att_lines and fallback.strip():
            att_lines.append(fallback)
        lines.extend(att_lines)
    return "\n".join(lines).strip("\n")

