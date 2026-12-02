#!/usr/bin/env python3
"""AI Analyst Agent for News & Events Intelligence.

Multi-stage architecture (pure Python 3.12 stdlib):
1. Collector: RSS/Atom + rotating sources.json + Astana Hub API + iCalendar.
2. Editor Agent (Triage): picks the highest-signal non-duplicate stories.
3. Researcher (Full-Article Reader): fetches & extracts full article prose in parallel.
4. Senior Analyst Agent (Gemini): explains each story clearly in Russian with key facts,
   analytical commentary, and practical takeaways.
5. Quality Gate: verifies verbatim source grounding and factual numbers.
6. Delivery: executive Telegram HTML briefing with automatic fallback.
"""
from __future__ import annotations

import json
import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from agent.analyst import (
    ANALYST_MODEL_CHAIN,
    TRIAGE_MODEL_CHAIN,
    analyze_articles_parallel,
    build_article_prompt,
    build_prompt,
    build_triage_prompt,
    call_gemini,
    clean,
    evidence_ok,
    numbers_ok,
    synthesize_briefing,
    triage_items,
    validate,
    validate_single_article,
)
from agent.formatter import (
    local_date,
    render,
    render_events,
    render_fallback,
    send_telegram,
    split_message,
    strip_html,
)
from agent.network import FetchError, HTTPStatusError, decode_html, fetch, fetch_with_meta, safe_url
from agent.reader import (
    MAX_ARTICLE_CHARS,
    MIN_FULL_ARTICLE_CHARS,
    enrich_articles,
    extract_article_text,
    fetch_article,
)
from agent.sources import (
    EXEMPT_SOURCES,
    SOURCE_TYPES,
    TOPICS,
    catalog_feeds,
    choose,
    collect_events,
    collect_news,
    event_alerts,
    link_key,
    parse_astanahub_events,
    parse_date,
    parse_feed,
    parse_ics,
    parse_telegram_channel,
    plain,
    relevant_event,
    source_type,
    title_key,
    topics_of,
)

ROOT = Path(__file__).resolve().parent
LOG = logging.getLogger("digest")

# Backward-compatible aliases
MODEL_CHAIN = ANALYST_MODEL_CHAIN
gemini = call_gemini


def load_state(path: Path) -> dict:
    try:
        s = json.loads(path.read_text(encoding="utf-8"))
        return s if isinstance(s, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(path: Path, state: dict) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(state, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)


def run(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    mode = args[0] if args else "news"
    if mode not in ("news", "weekly"):
        raise ValueError("режим: news или weekly")
    weekly = mode == "weekly"

    cfg = json.loads(Path(os.environ.get("CONFIG_PATH", ROOT / "config.json")).read_text(encoding="utf-8"))
    now = datetime.now(timezone.utc)
    local_now = now.astimezone(ZoneInfo(cfg.get("timezone", "Asia/Almaty")))
    state_path = Path(os.environ.get("STATE_PATH", ROOT / "state.json"))
    state = load_state(state_path)

    # 1. Collect news & events
    items, st_news = collect_news(cfg, now, cfg["weekly_hours_back"] if weekly else cfg["hours_back"], root=ROOT)
    all_events, st_events = collect_events(
        cfg,
        now,
        cfg.get("weekly_event_days", 30) if weekly else cfg.get("event_days", 14),
    )
    events = event_alerts(all_events, state, now, weekly)
    candidates = choose(
        items,
        state,
        now,
        cfg.get("weekly_items_for_ai", 20) if weekly else cfg.get("max_items_for_ai", 14),
        weekly,
    )
    statuses = st_news + st_events
    LOG.info("кандидатов: %d, событий: %d (в истории %d записей)", len(candidates), len(events), len(state))

    # 2. Editorial triage (fast pick of best stories to read in full)
    selected = triage_items(candidates, mode, local_now, cfg) if candidates else []

    # 3. Deep full-article reading in parallel
    max_article_chars = int(cfg.get("max_article_chars", MAX_ARTICLE_CHARS))
    if selected:
        enrich_articles(selected, max_workers=6, max_chars=max_article_chars, timeout=12)

    if os.environ.get("DRY_RUN") == "1":
        print(build_prompt(selected, mode, local_now, cfg) if selected else "Свежих материалов нет")
        print(
            "\nСОБЫТИЯ:",
            json.dumps([{k: str(v) for k, v in e.items()} for e in events], ensure_ascii=False, indent=1),
        )
        return 0

    # 4. Parallel per-article Senior Analyst + Quality Gate + Executive Synthesis
    published: list[dict] = []
    try:
        if not selected:
            res = {"executive_summary": "", "news": [], "tools": [], "trends": [], "actions": []}
            rejected = 0
        else:
            res, rejected = analyze_articles_parallel(
                selected, mode, local_now, cfg, max_workers=3
            )
            if not res["news"] and not res["tools"]:
                raise RuntimeError(f"ни один разбор не прошёл проверку (отклонено {rejected})")
            res = synthesize_briefing(res, candidates, mode, local_now)
        text = render(candidates, res, events, statuses, rejected, now, mode, cfg)
        used = {e["id"] for sec in ("news", "tools", "actions") for e in res[sec]}
        for n in res["news"]:
            used.update(n.get("also_ids") or [])
        published = [i for i in candidates if i["id"] in used]
    except RuntimeError as exc:
        if "GEMINI_API_KEY" in str(exc):
            raise
        LOG.warning("резервный выпуск: %s", exc)
        text = render_fallback(selected or candidates, events, now, cfg, str(exc))

    # 5. Deliver to Telegram
    send_telegram(text)

    # 6. Persist history only after successful delivery
    if mode == "news":
        stamp = now.isoformat()
        for i in published:
            state[i["key"]] = state[title_key(i)] = stamp
        for e in events:
            k = link_key(e)
            state["event-" + k] = stamp
            if 0 <= (e["start"] - now).total_seconds() / 3600 <= 48:
                state["reminder-" + k] = stamp
        limit = now - timedelta(days=cfg.get("history_days", 45))
        save_state(state_path, {k: v for k, v in state.items() if (parse_date(v) or now) >= limit})

    LOG.info("отчёт отправлен (%d символов)", len(text))
    return 0


__all__ = [
    "ANALYST_MODEL_CHAIN",
    "EXEMPT_SOURCES",
    "FetchError",
    "HTTPStatusError",
    "MAX_ARTICLE_CHARS",
    "MIN_FULL_ARTICLE_CHARS",
    "MODEL_CHAIN",
    "SOURCE_TYPES",
    "TOPICS",
    "TRIAGE_MODEL_CHAIN",
    "analyze_articles_parallel",
    "build_article_prompt",
    "build_prompt",
    "build_triage_prompt",
    "call_gemini",
    "catalog_feeds",
    "choose",
    "clean",
    "collect_events",
    "collect_news",
    "decode_html",
    "enrich_articles",
    "event_alerts",
    "evidence_ok",
    "extract_article_text",
    "fetch",
    "fetch_article",
    "fetch_with_meta",
    "gemini",
    "link_key",
    "load_state",
    "local_date",
    "numbers_ok",
    "parse_astanahub_events",
    "parse_date",
    "parse_feed",
    "parse_ics",
    "parse_telegram_channel",
    "plain",
    "relevant_event",
    "render",
    "render_events",
    "render_fallback",
    "run",
    "safe_url",
    "save_state",
    "send_telegram",
    "source_type",
    "split_message",
    "strip_html",
    "synthesize_briefing",
    "title_key",
    "topics_of",
    "triage_items",
    "validate",
    "validate_single_article",
]


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        sys.exit(run())
    except Exception as exc:  # noqa: BLE001
        LOG.error("СБОЙ: %s", exc)
        sys.exit(1)
