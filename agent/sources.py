"""Feed, GitHub releases, public Telegram channels, calendar, and Astana Hub API collection."""
from __future__ import annotations

import hashlib
import html
import json
import logging
import re
import time
import urllib.parse
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from agent.network import FetchError, fetch, safe_url

LOG = logging.getLogger("digest")
ROOT = Path(__file__).resolve().parent.parent


def plain(v: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]*>", " ", v or ""))).strip()


def parse_date(v: str | None) -> datetime | None:
    if not v:
        return None
    v = v.strip()
    try:
        dt = parsedate_to_datetime(v)
    except (TypeError, ValueError, IndexError):
        try:
            dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
        except ValueError:
            return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _tag(t: str) -> str:
    return t.rsplit("}", 1)[-1]


def parse_feed(payload: bytes, feed_url: str) -> list[dict]:
    """Parse RSS/Atom XML preserving full RSS body and GitHub repository release prefixes."""
    root = ET.fromstring(payload.lstrip(b"\xef\xbb\xbf \r\n\t"))
    parsed_url = urllib.parse.urlsplit(feed_url)
    host = parsed_url.hostname or ""
    gh_repo = ""
    if host == "github.com":
        parts = [p for p in parsed_url.path.split("/") if p]
        if len(parts) >= 2:
            gh_repo = parts[1]

    out = []
    for node in root.iter():
        if _tag(node.tag) not in ("item", "entry"):
            continue
        it = dict(
            title="",
            link="",
            summary="",
            rss_content="",
            date=None,
            source=host,
            kind="news",
        )
        for ch in node:
            name, val = _tag(ch.tag), "".join(ch.itertext()).strip()
            if name == "title" and not it["title"]:
                it["title"] = plain(val)[:260]
            elif name == "link":
                href = ch.attrib.get("href") or val
                if ch.attrib.get("rel", "alternate") == "alternate" and safe_url(href):
                    it["link"] = href
            elif name in ("summary", "description") and not it["summary"]:
                cleaned = plain(val)
                it["summary"] = cleaned[:650]
                if len(cleaned) > len(it["rss_content"]):
                    it["rss_content"] = cleaned[:5000]
            elif name in ("encoded", "content"):
                cleaned = plain(val)
                if len(cleaned) > len(it["rss_content"]):
                    it["rss_content"] = cleaned[:5000]
                if not it["summary"]:
                    it["summary"] = cleaned[:650]
            elif name in ("pubDate", "published", "updated", "date") and it["date"] is None:
                it["date"] = parse_date(val)
        if gh_repo and it["title"] and gh_repo.casefold() not in it["title"].casefold():
            it["title"] = f"{gh_repo}: {it['title']}"[:220]
        if it["title"] and it["link"] and it["date"]:
            out.append(it)
    return out


def parse_telegram_channel(payload: bytes, channel: str) -> list[dict]:
    """Parse recent public posts from https://t.me/s/<channel> without API keys."""
    raw = payload.decode("utf-8", errors="replace")
    blocks = re.split(r'(?=<div class="tgme_widget_message_wrap\b)', raw)
    out = []
    for blk in blocks[1:]:
        post_m = re.search(r'data-post="([^"]+)"', blk)
        time_m = re.search(r'<time[^>]+datetime="([^"]+)"', blk)
        text_m = re.search(r'<div class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>', blk, re.S)
        if not post_m or not time_m or not text_m:
            continue
        dt = parse_date(time_m.group(1))
        text = plain(text_m.group(1))
        if not dt or len(text) < 25:
            continue
        first_sent = re.split(r"(?<=[.!?])\s+", text, maxsplit=1)[0]
        title = first_sent[:160] if len(first_sent) >= 20 else text[:160]
        link = f"https://t.me/{post_m.group(1)}"
        if not safe_url(link):
            continue
        out.append({
            "title": title,
            "link": link,
            "summary": text[:650],
            "rss_content": text[:5000],
            "date": dt,
            "source": f"t.me/{channel}",
            "kind": "news",
        })
    return out


def _ics_time(value: str, params: str) -> datetime | None:
    raw = value.strip()
    try:
        if re.fullmatch(r"\d{8}", raw):
            dt = datetime.strptime(raw, "%Y%m%d")
        elif re.fullmatch(r"\d{8}T\d{6}Z", raw):
            dt = datetime.strptime(raw, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        elif re.fullmatch(r"\d{8}T\d{6}", raw):
            dt = datetime.strptime(raw, "%Y%m%dT%H%M%S")
        else:
            return None
        if dt.tzinfo is None:
            m = re.search(r"TZID=([^;:]+)", params, re.I)
            dt = dt.replace(tzinfo=ZoneInfo(m.group(1).strip('"')) if m else timezone.utc)
        return dt.astimezone(timezone.utc)
    except (ValueError, ZoneInfoNotFoundError):
        return None


def _ics_text(t: str) -> str:
    return (
        t.replace("\\n", " ")
        .replace("\\N", " ")
        .replace("\\,", ",")
        .replace("\\;", ";")
        .replace("\\\\", "\\")
    ).strip()


def parse_ics(payload: bytes, cal_url: str) -> list[dict]:
    lines: list[str] = []
    for line in payload.decode("utf-8-sig", errors="replace").replace("\r\n", "\n").split("\n"):
        if line.startswith((" ", "\t")) and lines:
            lines[-1] += line[1:]
        else:
            lines.append(line)
    events, ev = [], None
    for line in lines:
        if line == "BEGIN:VEVENT":
            ev = {}
        elif line == "END:VEVENT" and ev is not None:
            if ev.get("start") and ev.get("title") and not ev.get("skip"):
                if not safe_url(ev.get("link", "")):
                    ev["link"] = cal_url
                ev.update(source=urllib.parse.urlsplit(cal_url).hostname or "", kind="event")
                events.append(ev)
            ev = None
        elif ev is not None and ":" in line:
            field, value = line.split(":", 1)
            key = field.split(";", 1)[0].upper()
            if key == "STATUS" and value.strip().upper() == "CANCELLED":
                ev["skip"] = True
            elif key == "RECURRENCE-ID":
                ev["skip"] = True
            elif key == "DTSTART":
                ev["start"] = _ics_time(value, field)
                ev["all_day"] = bool(re.fullmatch(r"\d{8}", value.strip()))
            elif key == "SUMMARY":
                ev["title"] = plain(_ics_text(value))[:220]
            elif key == "DESCRIPTION":
                ev["summary"] = plain(_ics_text(value))[:500]
            elif key == "LOCATION":
                ev["location"] = plain(_ics_text(value))[:160]
            elif key == "URL":
                ev["link"] = value.strip()
    return events


def _rx(*words: str) -> re.Pattern:
    return re.compile("|".join(r"(?<![a-zа-яәіңғүұқөһ0-9])" + re.escape(w) for w in words), re.I)


TOPICS = {
    "agents": (
        _rx("agent", "mcp", "n8n", "langchain", "langgraph", "workflow", "automat", "claude-code", "ии-агент", "агентн", "агентов", "автоматиз"),
        30,
        "ИИ-агенты",
    ),
    "models": (
        _rx("gpt", "claude", "gemini", "llama", "mistral", "qwen", "deepseek", "multimodal", "open-weight", "llm", "language model", "языков", "мультимод", "нейросет", "жасанды интеллект"),
        25,
        "Модели ИИ",
    ),
    "govtech": (
        _rx("govtech", "public sector", "government", "digital government", "public service", "regulation", "цифровое право", "государств", "мемлекет", "регулир", "цифровизац", "цифрландыр"),
        25,
        "GovTech",
    ),
    "agritech": (
        _rx("agritech", "agtech", "agricultur", "farm", "crop", "livestock", "subsid", "сельск", "ауыл", "агро", "урожа", "аграр", "субсиди"),
        25,
        "AgriTech",
    ),
    "learning": (
        _rx("course", "scholarship", "grant", "arxiv", "research", "benchmark", "free training", "курс", "исследован", "грант", "обучен"),
        15,
        "Обучение и исследования",
    ),
}

EXEMPT_SOURCES = (
    "openai.com",
    "research.google",
    "blog.google",
    "huggingface.co",
    "deepmind.google",
    "producthunt.com",
)

SOURCE_TYPES = (
    ("t.me/KZgovernment", "Telegram Правительства РК"),
    ("t.me/aqorda_resmi", "Telegram Акорды"),
    ("t.me/astana_hub", "Telegram Astana Hub"),
    ("t.me/", "Telegram-канал"),
    ("openai.com", "блог OpenAI"),
    ("anthropic.com", "блог Anthropic"),
    ("research.google", "Google Research"),
    ("blog.google", "блог Google"),
    ("deepmind.google", "Google DeepMind"),
    ("blogs.nvidia.com", "блог NVIDIA"),
    ("blogs.microsoft.com", "Microsoft AI"),
    ("developers.googleblog.com", "Google Developers"),
    ("blog.langchain.com", "LangChain Blog"),
    ("blog.n8n.io", "n8n Blog"),
    ("aws.amazon.com", "AWS ML Blog"),
    ("ai.meta.com", "Meta AI"),
    ("mistral.ai", "Mistral AI"),
    ("huggingface.co", "Hugging Face"),
    ("github.com", "релиз GitHub"),
    ("ourworldindata.org", "Our World in Data"),
    ("wp.oecd.ai", "OECD AI"),
    ("producthunt.com", "Product Hunt"),
    ("techcrunch.com", "TechCrunch"),
    ("technologyreview.com", "MIT Technology Review"),
    ("agfundernews.com", "AgFunderNews"),
    ("digitalbusiness.kz", "Digital Business KZ"),
    ("kursiv.media", "Kursiv Media KZ"),
    ("astanahub.com", "Astana Hub"),
    ("gov.kz", "Gov.kz"),
    ("primeminister.kz", "Primeminister.kz"),
    ("akorda.kz", "Akorda.kz"),
    ("oecd.ai", "OECD AI"),
    ("oecd.org", "OECD"),
    ("fao.org", "FAO"),
    ("worldbank.org", "World Bank"),
    ("arxiv.org", "arXiv"),
    ("news.google.com", "Google News"),
)


def source_type(host: str) -> str:
    raw = (host or "").strip()
    clean_host = raw.lower().removeprefix("www.")
    for part, label in SOURCE_TYPES:
        p = part.lower()
        if clean_host == p or clean_host.endswith("." + p) or clean_host.startswith(p):
            return label
    return raw or "источник"


def topics_of(it: dict) -> list[str]:
    text = f"{it.get('title', '')} {it.get('summary', '')}"
    return [k for k, (rx, _, _) in TOPICS.items() if rx.search(text)]


def canonical(url: str) -> str:
    p = urllib.parse.urlsplit(url)
    q = sorted(
        (k, v)
        for k, v in urllib.parse.parse_qsl(p.query, keep_blank_values=True)
        if not (k.lower().startswith("utm_") or k.lower() in {"fbclid", "gclid", "mc_cid", "mc_eid"})
    )
    return urllib.parse.urlunsplit(
        ("https", (p.hostname or "").lower(), p.path.rstrip("/") or "/", urllib.parse.urlencode(q), "")
    )


def link_key(it: dict) -> str:
    base = canonical(it["link"])
    if it.get("kind") == "event":
        base += ":" + it["start"].isoformat() + ":" + it["title"].casefold()
    return hashlib.sha256(base.encode()).hexdigest()


def title_key(it: dict) -> str:
    return "title-" + hashlib.sha256(re.sub(r"\W+", "", it["title"].casefold()).encode()).hexdigest()


def relevance(it: dict, now: datetime) -> float:
    rel = sum(TOPICS[t][1] for t in topics_of(it))
    age_h = max(0.0, (now - it["date"]).total_seconds() / 3600)
    direct_bonus = 0.0 if (it.get("source") or "").endswith("news.google.com") else 6.0
    return rel + direct_bonus + max(0.0, 14 - age_h / 6)


EVENT_KZ = re.compile(
    r"astana|almaty|uralsk|shymkent|semei|semey|taraz|atyrau|(?<![a-z])oral\b|kazakhstan|"
    r"алматы|астан|уральск|шымкент|семей|тараз|атырау|казахстан|қазақстан",
    re.I,
)
EVENT_TOPIC = re.compile(
    r"(?<![a-z])(agents?|agentic|mcp|n8n|langchain|govtech|hackathon|llm|genai)(?![a-z])"
    r"|public sector|digital government|e-government|agritech|agtech|agricultur"
    r"|хакатон|агент(?!ств)|госуслуг|цифровизац|сельск|ауыл|агро|генеративн",
    re.I,
)
EVENT_AI = re.compile(
    r"(?<![a-z])(ai|artificial intelligence|machine learning)(?![a-z])|искусственн|жасанды|\bии\b",
    re.I,
)
EVENT_TYPE = re.compile(
    r"conference|forum|summit|hackathon|workshop|bootcamp|course|meetup|expo|"
    r"конференц|форум|хакатон|воркшоп|курс|митап|выставк|фестивал|круглый стол",
    re.I,
)
EVENT_VENDOR_NOISE = re.compile(
    r"solution lab|live demo|demo spotlight|executive dinner|ciso forum|bigquery|"
    r"contact center|shadow ai|rogue agents|tokenomics|abnormal ai|max your .* roi|"
    r"\bfor ai roi\b|product demo|vendor webinar|sponsored webinar|sales demo|"
    r"g[-‑]?ton|групповой разбор|мастер[-‑]?майнд|demoday g[-‑]?ton|blender 3d|after effects|photoshop",
    re.I,
)


def choose(items: list[dict], state: dict, now: datetime, limit: int, weekly: bool) -> list[dict]:
    seen_k, seen_t, cands = set(), set(), []
    for it in sorted(items, key=lambda x: relevance(x, now), reverse=True):
        k, t = link_key(it), title_key(it)
        if k in seen_k or t in seen_t:
            continue
        seen_k.add(k)
        seen_t.add(t)
        if not weekly and (k in state or t in state):
            continue
        it["topics"] = topics_of(it)
        if not it["topics"] and not it["source"].endswith(EXEMPT_SOURCES):
            continue
        it["id"] = k[:12]
        it["key"] = k
        cands.append(it)

    chosen: list[dict] = []
    kz_cands = [
        it
        for it in cands
        if it["topics"] and EVENT_KZ.search(f"{it.get('title', '')} {it.get('summary', '')}")
    ]
    for kz_topic in ("govtech", "agritech"):
        for it in kz_cands:
            if it not in chosen and kz_topic in it["topics"]:
                chosen.append(it)
                break
    if not any(it in chosen for it in kz_cands) and kz_cands:
        chosen.append(kz_cands[0])

    for topic in ("agritech", "govtech", "agents"):
        for it in cands:
            if it not in chosen and topic in it["topics"]:
                chosen.append(it)
                break

    producthunt = sum(1 for x in chosen if x["source"].endswith("producthunt.com"))
    gh_releases = sum(1 for x in chosen if x["source"] == "github.com")
    gh_limit = 2 if weekly else 1

    for it in cands:
        if len(chosen) >= limit:
            break
        if it in chosen:
            continue
        if it["source"].endswith("producthunt.com"):
            if producthunt >= 2:
                continue
            producthunt += 1
        if it["source"] == "github.com":
            if gh_releases >= gh_limit:
                continue
            gh_releases += 1
        chosen.append(it)
    return chosen[:limit]


def relevant_event(ev: dict) -> bool:
    text = f"{ev.get('title', '')} {ev.get('summary', '')} {ev.get('location', '')}"
    is_kz = bool(EVENT_KZ.search(text))
    is_hackathon = bool(re.search(r"hackathon|хакатон", text, re.I))
    if EVENT_VENDOR_NOISE.search(text) and not is_hackathon:
        return False
    if is_kz:
        return bool(EVENT_TOPIC.search(text) or EVENT_AI.search(text))
    if EVENT_TOPIC.search(text):
        return bool(is_hackathon or EVENT_TYPE.search(text))
    return bool(EVENT_AI.search(text) and EVENT_TYPE.search(text))


def _event_priority(ev: dict) -> tuple[int, datetime]:
    text = f"{ev.get('title', '')} {ev.get('summary', '')} {ev.get('location', '')}"
    is_kz = bool(EVENT_KZ.search(text))
    is_hackathon = bool(re.search(r"hackathon|хакатон", text, re.I))
    rank = 0 if (is_kz and is_hackathon) else (1 if is_kz else (2 if is_hackathon else 3))
    return (rank, ev["start"])


def _localize(v) -> str:
    if isinstance(v, dict):
        return str(v.get("ru") or v.get("en") or v.get("kk") or "")
    return str(v or "")


def parse_astanahub_events(payload: bytes, api_url: str) -> list[dict]:
    """Parse upcoming tech/AI events from Astana Hub's public JSON timeline API."""
    data = json.loads(payload.decode("utf-8", errors="replace"))
    host = urllib.parse.urlsplit(api_url).hostname or "astanahub.com"
    events = []
    for row in data.get("results", []):
        title = plain(_localize(row.get("title")))[:220]
        start = parse_date(row.get("datetime_start"))
        if not title or not start:
            continue
        slug = str(row.get("slug") or "")
        link = str(row.get("absolute_url") or (f"https://astanahub.com/ru/event/{slug}/" if slug else ""))
        if not safe_url(link):
            continue
        city = str(row.get("city") or "").strip()
        addr = plain(str(row.get("address") or row.get("event_location") or ""))
        fmt = str(row.get("event_format") or "").lower()
        if fmt == "online":
            location = f"Онлайн ({city}, Казахстан)" if city else "Онлайн (Казахстан, Astana Hub)"
        elif addr:
            location = addr if ("казахстан" in addr.lower() or "astana" in addr.lower() or "астана" in addr.lower()) else f"{city}, {addr}"
        elif city:
            location = f"{city}, Казахстан"
        else:
            location = "Казахстан, Astana Hub"
        events.append({
            "title": title,
            "summary": plain(_localize(row.get("content")))[:500],
            "location": location[:160],
            "start": start,
            "all_day": start.astimezone(timezone(timedelta(hours=5))).hour == 0 and start.minute == 0,
            "link": link,
            "source": host,
            "kind": "event",
        })
    return events


def catalog_feeds(cfg: dict, now: datetime, root: Path = ROOT) -> list[str]:
    """Build a non-overlapping rotating batch of RSS / Google News queries from sources.json."""
    filename = cfg.get("source_catalog")
    if not filename:
        return []
    try:
        catalog = json.loads((root / filename).read_text(encoding="utf-8"))
        sources = [s for s in catalog.get("sources", []) if s.get("enabled", True)]
    except (OSError, ValueError, TypeError):
        LOG.warning("каталог источников не прочитан")
        return []

    unique: list[str] = []
    seen: set[str] = set()
    for source in sources:
        rss_url = str(source.get("rss") or "").strip()
        if rss_url and safe_url(rss_url):
            key = f"rss:{rss_url}"
            if key not in seen:
                seen.add(key)
                unique.append(rss_url)
            continue

        query = str(source.get("query") or "").strip()
        url = str(source.get("url") or "").strip()
        domain = (urllib.parse.urlsplit(url).hostname or "").lower().removeprefix("www.")
        if not query:
            if not domain:
                continue
            query = f"site:{domain}"
        if "when:" not in query:
            query = f"{query} when:14d"

        lang = str(source.get("lang") or "").lower()
        if lang not in ("ru", "en"):
            lang = "ru" if domain.endswith((".kz", ".ru")) else "en"
        locale = (
            {"hl": "ru", "gl": "KZ", "ceid": "KZ:ru"}
            if lang == "ru"
            else {"hl": "en", "gl": "US", "ceid": "US:en"}
        )

        key = f"gn:{lang}:{query.casefold()}"
        if key in seen:
            continue
        seen.add(key)
        unique.append("https://news.google.com/rss/search?" + urllib.parse.urlencode({"q": query, **locale}))

    if not unique:
        return []
    size = max(1, min(int(cfg.get("source_batch_size", 8)), len(unique)))
    day_num = now.astimezone(ZoneInfo(cfg.get("timezone", "Asia/Almaty"))).date().toordinal()
    start = (day_num * size) % len(unique)
    return [unique[(start + offset) % len(unique)] for offset in range(size)]


def collect_news(cfg: dict, now: datetime, hours: int, root: Path = ROOT) -> tuple[list[dict], list[dict]]:
    items: list[dict] = []
    status: list[dict] = []
    cutoff = now - timedelta(hours=hours)
    max_per_feed = int(cfg.get("max_items_per_feed", 10))

    all_feeds = [*cfg.get("feeds", []), *cfg.get("github_releases", []), *catalog_feeds(cfg, now, root=root)]
    direct_feeds = [u for u in all_feeds if urllib.parse.urlsplit(u).hostname != "news.google.com"]
    gn_feeds = [u for u in all_feeds if urllib.parse.urlsplit(u).hostname == "news.google.com"]
    tg_handles = [
        str(ch).lstrip("@").strip()
        for ch in cfg.get("telegram_channels", [])
        if re.fullmatch(r"[A-Za-z0-9_]{3,64}", str(ch).lstrip("@").strip())
    ]

    def _fetch_rss(url: str) -> tuple[list[dict], dict]:
        host = urllib.parse.urlsplit(url).hostname
        try:
            records = parse_feed(fetch(url, attempts=2, timeout=15), url)
            fresh = sorted(
                (r for r in records if cutoff <= r["date"] <= now + timedelta(hours=2)),
                key=lambda r: r["date"],
                reverse=True,
            )
            cap = 2 if host == "github.com" else max_per_feed
            return fresh[:cap], dict(source=url, ok=True, fresh=len(fresh))
        except (FetchError, ET.ParseError, ValueError) as exc:
            LOG.warning("лента недоступна: %s (%s)", url, exc)
            return [], dict(source=url, ok=False, error=str(exc)[:120])

    def _fetch_tg(handle: str) -> tuple[list[dict], dict]:
        url = f"https://t.me/s/{handle}"
        try:
            records = parse_telegram_channel(fetch(url, attempts=2, timeout=15), handle)
            fresh = sorted(
                (r for r in records if cutoff <= r["date"] <= now + timedelta(hours=2)),
                key=lambda r: r["date"],
                reverse=True,
            )
            return fresh[:max_per_feed], dict(source=url, ok=True, fresh=len(fresh))
        except (FetchError, ValueError) as exc:
            LOG.warning("Telegram-канал недоступен: %s (%s)", url, exc)
            return [], dict(source=url, ok=False, error=str(exc)[:120])

    def _fetch_gn_batch() -> tuple[list[dict], list[dict]]:
        gn_items: list[dict] = []
        gn_status: list[dict] = []
        last_gn = 0.0
        for url in gn_feeds:
            wait = 0.5 - (time.monotonic() - last_gn)
            if wait > 0:
                time.sleep(wait)
            last_gn = time.monotonic()
            recs, st = _fetch_rss(url)
            gn_items.extend(recs)
            gn_status.append(st)
        return gn_items, gn_status

    total_tasks = len(direct_feeds) + len(tg_handles) + (1 if gn_feeds else 0)
    if total_tasks:
        workers = max(1, min(6, total_tasks))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(_fetch_rss, u) for u in direct_feeds]
            futures += [pool.submit(_fetch_tg, h) for h in tg_handles]
            gn_future = pool.submit(_fetch_gn_batch) if gn_feeds else None

            for fut in as_completed(futures):
                recs, st = fut.result()
                items.extend(recs)
                status.append(st)

            if gn_future is not None:
                gn_recs, gn_sts = gn_future.result()
                items.extend(gn_recs)
                status.extend(gn_sts)

    return items, status


def collect_events(cfg: dict, now: datetime, days: int) -> tuple[list[dict], list[dict]]:
    events, status = [], []
    for url in cfg.get("event_apis", []):
        try:
            raw = fetch(url, headers={"Accept": "application/json"}, attempts=2, timeout=15)
            recs = parse_astanahub_events(raw, url)
            good = [
                e
                for e in recs
                if now - timedelta(hours=6) <= e["start"] <= now + timedelta(days=days)
                and relevant_event(e)
            ]
            events += good
            status.append(dict(source=url, ok=True, fresh=len(good)))
        except (FetchError, ValueError, TypeError) as exc:
            status.append(dict(source=url, ok=False, error=str(exc)[:120]))
            LOG.warning("API событий недоступен: %s (%s)", url, exc)

    for url in cfg.get("event_calendars", []):
        try:
            raw = fetch(url, attempts=2, timeout=15)
            if b"BEGIN:VCALENDAR" not in raw[:500]:
                raise ValueError("это не календарь iCalendar")
            recs = parse_ics(raw, url)
            good = [
                e
                for e in recs
                if now - timedelta(hours=6) <= e["start"] <= now + timedelta(days=days)
                and relevant_event(e)
            ]
            events += good
            status.append(dict(source=url, ok=True, fresh=len(good)))
        except (FetchError, ValueError) as exc:
            status.append(dict(source=url, ok=False, error=str(exc)[:120]))
            LOG.warning("календарь недоступен: %s (%s)", url, exc)

    uniq = {link_key(e): e for e in events}
    return sorted(uniq.values(), key=_event_priority)[: cfg.get("max_events", 5)], status


def event_alerts(events: list[dict], state: dict, now: datetime, weekly: bool) -> list[dict]:
    if weekly:
        return events
    out = []
    for e in events:
        k = link_key(e)
        left = (e["start"] - now).total_seconds() / 3600
        if "event-" + k not in state or (0 <= left <= 48 and "reminder-" + k not in state):
            out.append(e)
    return out
