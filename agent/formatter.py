"""Rich Telegram HTML formatting, tag-safe message splitting, and resilient delivery."""
from __future__ import annotations

import html
import json
import logging
import os
import re
import urllib.parse
from datetime import datetime
from zoneinfo import ZoneInfo

from agent.network import HTTPStatusError, fetch
from agent.sources import source_type

LOG = logging.getLogger("digest")


def esc(value: str) -> str:
    return html.escape(value or "", quote=True)


def local_date(dt: datetime, tz: ZoneInfo, with_time: bool = False) -> str:
    return dt.astimezone(tz).strftime("%d.%m.%Y %H:%M" if with_time else "%d.%m.%Y")


def _link(url: str, label: str) -> str:
    return f'<a href="{esc(url)}">{esc(label)}</a>'


def render_events(events: list[dict], tz: ZoneInfo, tzname: str) -> list[str]:
    if not events:
        return []
    blocks = ["📅 <b>ПРЕДСТОЯЩИЕ МЕРОПРИЯТИЯ</b>"]
    for n, e in enumerate(events, 1):
        when = local_date(e["start"], tz, not e.get("all_day"))
        where = e.get("location") or "место уточняется"
        title_link = _link(e["link"], e["title"])
        blocks.append(f"{n}. <b>{title_link}</b>\n⏰ {esc(when)} ({esc(tzname)}) · 📍 {esc(where)}")
    return blocks


def render(
    items: list[dict],
    res: dict,
    events: list[dict],
    statuses: list[dict],
    rejected: int,
    now: datetime,
    mode: str,
    cfg: dict,
) -> str:
    """Render an executive Telegram HTML analytical briefing."""
    tzname = cfg.get("timezone", "Asia/Almaty")
    tz = ZoneInfo(tzname)
    src = {i["id"]: i for i in items}
    weekly = mode == "weekly"

    heading = "📊 НЕДЕЛЬНЫЙ АНАЛИТИЧЕСКИЙ РАЗБОР" if weekly else "📊 АНАЛИТИЧЕСКИЙ ДАЙДЖЕСТ"
    blocks: list[str] = [f"<b>{heading}</b> · {local_date(now, tz)}"]

    exec_summary = (res.get("executive_summary") or "").strip()
    if exec_summary:
        summary_label = "Главное за неделю" if weekly else "Картина дня"
        blocks.append(f"<b>{summary_label}</b>\n<blockquote>{esc(exec_summary)}</blockquote>")

    if not res["news"]:
        blocks.append("Сегодня сильных новых материалов по вашим направлениям не нашлось.")
    else:
        for n, r in enumerate(res["news"], 1):
            s = src[r["id"]]
            title = r["title_ru"] or s["title"]
            tag = r.get("tag") or "Аналитика"
            depth = "📖 полный разбор" if r.get("read_mode") == "full" else "📝 по анонсу"
            score_part = f" · ⭐ {r['score']}/10" if r.get("score") else ""

            card_lines = [
                f"<b>{n}. {esc(title)}</b>",
                f"<i>{esc(tag)} · {esc(source_type(s['source']))} · {depth}{score_part}</i>",
                "",
                esc(r["lead"]),
            ]

            if r.get("key_points"):
                card_lines.append("")
                card_lines.append("<b>Ключевые детали:</b>")
                for pt in r["key_points"]:
                    card_lines.append(f"• {esc(pt)}")

            card_lines.append("")
            card_lines.append(
                f"<blockquote expandable><b>Разбор аналитика:</b> {esc(r['analysis'])}</blockquote>"
            )
            card_lines.append(f"💡 <b>Что взять в работу:</b> {esc(r['takeaway'])}")
            src_label = source_type(s["source"])
            card_lines.append(f"🔗 {_link(s['link'], f'Читать оригинал ({src_label})')}")
            also = [src[aid] for aid in (r.get("also_ids") or []) if aid in src]
            if also:
                also_links = ", ".join(_link(a["link"], a["source"]) for a in also)
                card_lines.append(f"📎 <i>Также пишут:</i> {also_links}")
            blocks.append("\n".join(card_lines))

    if res.get("tools"):
        tool_lines = ["🛠 <b>ИНСТРУМЕНТЫ ДЛЯ ПРОБЫ</b>"]
        for n, r in enumerate(res["tools"], 1):
            s = src[r["id"]]
            title = r["title_ru"] or s["title"]
            tool_lines.append(
                f"{n}. <b>{_link(s['link'], title)}</b> — {esc(r['what_it_is'])}\n"
                f"<i>Зачем попробовать:</i> {esc(r['why_try'])}"
            )
        blocks.append("\n\n".join(tool_lines))

    if res.get("trends"):
        trend_lines = ["📈 <b>ТРЕНДЫ НЕДЕЛИ</b>"]
        for r in res["trends"]:
            sources_str = ", ".join(dict.fromkeys(source_type(src[i]["source"]) for i in r["ids"] if i in src))
            prefix = f"<b>{esc(r['title'])}:</b> " if r.get("title") else ""
            trend_lines.append(f"• {prefix}{esc(r['text'])} <i>({esc(sources_str)})</i>")
        blocks.append("\n\n".join(trend_lines))

    if res.get("actions"):
        act_lines = ["✅ <b>ЧТО СДЕЛАТЬ НА НЕДЕЛЕ</b>"]
        for n, r in enumerate(res["actions"], 1):
            why_part = f" — {esc(r['why'])}" if r.get("why") else ""
            link_part = _link(src[r["id"]]["link"], "источник")
            act_lines.append(f"{n}. <b>{esc(r['task'])}</b>{why_part} ({link_part})")
        blocks.append("\n".join(act_lines))

    event_blocks = render_events(events, tz, tzname)
    if event_blocks:
        blocks.append("\n\n".join(event_blocks))

    ok = sum(1 for st in statuses if st["ok"])
    full_read = sum(1 for r in res["news"] if r.get("read_mode") == "full")
    footer_parts = [f"Источников: {ok}/{len(statuses)}"]
    if res["news"]:
        footer_parts.append(f"Полных разборов: {full_read}/{len(res['news'])}")
    if rejected:
        footer_parts.append(f"Отсеяно проверкой: {rejected}")
    blocks.append(f"<i>{' · '.join(footer_parts)}</i>")

    return "\n\n".join(blocks).strip()


def render_fallback(
    items: list[dict],
    events: list[dict],
    now: datetime,
    cfg: dict,
    reason: str,
) -> str:
    """Clean HTML fallback when Gemini is temporarily unavailable."""
    tzname = cfg.get("timezone", "Asia/Almaty")
    tz = ZoneInfo(tzname)
    blocks = [
        f"<b>⚠️ ДАЙДЖЕСТ · РЕЗЕРВНЫЙ ВЫПУСК</b> · {local_date(now, tz)}",
        f"<i>Не удалось получить аналитический разбор ({esc(reason[:160])}). Ниже главные свежие ссылки.</i>",
    ]
    if items:
        lines = []
        for n, i in enumerate(items[:5], 1):
            lines.append(
                f"{n}. <b>{_link(i['link'], i['title'])}</b> "
                f"<i>({esc(source_type(i['source']))}, {local_date(i['date'], tz)})</i>"
            )
        blocks.append("\n".join(lines))
    else:
        blocks.append("Свежих материалов не найдено.")

    event_blocks = render_events(events, tz, tzname)
    if event_blocks:
        blocks.append("\n\n".join(event_blocks))
    return "\n\n".join(blocks).strip()


def strip_html(text: str) -> str:
    """Convert Telegram HTML back into clean readable plain text."""
    text = re.sub(r'<a\s+href="([^"]+)">([^<]+)</a>', r"\2 (\1)", text)
    text = re.sub(r"</?(?:b|i|u|s|code|pre|blockquote)>", "", text)
    return html.unescape(text)


def split_message(text: str, limit: int = 3900) -> list[str]:
    """Split Telegram HTML strictly on block/line boundaries without breaking open tags."""
    if len(text) <= limit:
        return [text]

    blocks = text.split("\n\n")
    parts: list[str] = []
    current = ""

    def flush() -> None:
        nonlocal current
        if current:
            parts.append(current)
            current = ""

    for block in blocks:
        candidate = f"{current}\n\n{block}" if current else block
        if len(candidate) <= limit:
            current = candidate
            continue

        flush()
        if len(block) <= limit:
            current = block
            continue

        # Single oversized block: fall back to clean plain-text line splitting so tags never break.
        plain_block = strip_html(block)
        while plain_block:
            if len(plain_block) <= limit:
                parts.append(plain_block)
                break
            cut = plain_block.rfind("\n", 0, limit)
            cut = limit if cut < limit // 3 else cut
            parts.append(plain_block[:cut].rstrip())
            plain_block = plain_block[cut:].lstrip("\n")

    flush()
    return parts


def send_telegram(text: str, *, parse_mode: str = "HTML") -> None:
    """Send formatted HTML briefing to Telegram with automatic plain-text fallback on HTTP 400."""
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN", ""), os.environ.get("TELEGRAM_CHAT_ID", "")
    if not chat or not re.fullmatch(r"\d+:[A-Za-z0-9_-]+", token):
        raise RuntimeError("TELEGRAM_BOT_TOKEN или TELEGRAM_CHAT_ID не заданы или неверны")

    for n, part in enumerate(split_message(text), 1):
        payload = dict(chat_id=chat, text=part, disable_web_page_preview="true")
        if parse_mode:
            payload["parse_mode"] = parse_mode
        data = urllib.parse.urlencode(payload).encode()
        try:
            resp = fetch(
                f"https://api.telegram.org/bot{token}/sendMessage",
                body=data,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                timeout=30,
            )
        except HTTPStatusError as exc:
            if exc.status == 400 and parse_mode:
                LOG.warning("Telegram отклонил HTML в части %d — отправляю plain text", n)
                plain_data = urllib.parse.urlencode(
                    dict(chat_id=chat, text=strip_html(part), disable_web_page_preview="true")
                ).encode()
                resp = fetch(
                    f"https://api.telegram.org/bot{token}/sendMessage",
                    body=plain_data,
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                    timeout=30,
                )
            else:
                raise
        if json.loads(resp).get("ok") is not True:
            raise RuntimeError(f"Telegram отклонил часть {n}")
