import json
import unittest
from datetime import datetime, timedelta, timezone

import digest


class DigestTests(unittest.TestCase):
    def setUp(self) -> None:
        self.now = datetime(2026, 12, 2, 3, 0, tzinfo=timezone.utc)

    # ------------------------------------------------------------------ sources & catalog

    def test_catalog_feeds_advances_without_overlap(self) -> None:
        cfg = {
            "timezone": "Asia/Almaty",
            "source_catalog": "sources.json",
            "source_batch_size": 8,
        }
        day1 = digest.catalog_feeds(cfg, self.now)
        day2 = digest.catalog_feeds(cfg, self.now + timedelta(days=1))
        self.assertEqual(len(day1), 8)
        self.assertEqual(len(day2), 8)
        self.assertTrue(set(day1).isdisjoint(set(day2)), "Consecutive daily batches should not overlap")

    def test_catalog_feeds_respects_locale_and_direct_rss(self) -> None:
        cfg = {
            "timezone": "Asia/Almaty",
            "source_catalog": "sources.json",
            "source_batch_size": 40,
        }
        all_feeds = digest.catalog_feeds(cfg, self.now)
        self.assertEqual(len(all_feeds), 40)
        self.assertTrue(any(u == "https://kz.kursiv.media/feed/" for u in all_feeds))
        self.assertTrue(any("hl=en&gl=US&ceid=US%3Aen" in u for u in all_feeds))
        self.assertTrue(any("hl=ru&gl=KZ&ceid=KZ%3Aru" in u for u in all_feeds))
        self.assertFalse(any("instagram.com" in u for u in all_feeds))
        self.assertFalse(any("teatr.kz" in u for u in all_feeds))

    def test_parse_feed_preserves_rich_rss_content(self) -> None:
        body = "Detailed paragraph about agent memory architecture and benchmark latency improvements. " * 12
        xml_payload = f"""<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/">
          <channel>
            <item>
              <title>New Agent Memory System</title>
              <link>https://openai.com/news/agent-memory</link>
              <description>Short teaser.</description>
              <content:encoded><![CDATA[<p>{body}</p>]]></content:encoded>
              <pubDate>Wed, 02 Dec 2026 02:00:00 GMT</pubDate>
            </item>
          </channel>
        </rss>""".encode("utf-8")
        records = digest.parse_feed(xml_payload, "https://openai.com/news/rss.xml")
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["summary"], "Short teaser.")
        self.assertGreater(len(records[0]["rss_content"]), 400)

    def test_relevant_event_blocks_vendor_webinars_and_keeps_kz_and_conferences(self) -> None:
        vendor = {
            "title": "Max Your BigQuery ROI: AI & Agents",
            "summary": "Live demo of BigQuery agent workflows",
            "location": "",
        }
        solution_lab = {
            "title": "Solution Lab: Trusted Data Services for AI Agents",
            "summary": "",
            "location": "",
        }
        kz_hackathon = {
            "title": "Astana AI Hackathon 2026",
            "summary": "Открытый хакатон по ИИ-агентам",
            "location": "Astana, Kazakhstan",
        }
        global_summit = {
            "title": "International AI Agents Summit 2026",
            "summary": "Annual conference on autonomous agents",
            "location": "Online",
        }
        non_ai_kz = {
            "title": "After Effects: Основы моушн-дизайна",
            "summary": "Курс по видеомонтажу",
            "location": "Усть-Каменогорск, Казахстан",
        }
        self.assertFalse(digest.relevant_event(vendor))
        self.assertFalse(digest.relevant_event(solution_lab))
        self.assertFalse(digest.relevant_event(non_ai_kz))
        self.assertTrue(digest.relevant_event(kz_hackathon))
        self.assertTrue(digest.relevant_event(global_summit))

    def test_choose_reserves_slots_for_kazakhstan_govtech_and_agritech(self) -> None:
        items = [
            {
                "title": f"Global AI Agent LLM Benchmark #{n}",
                "summary": "agent mcp llm workflow automation",
                "link": f"https://openai.com/news/agent-{n}",
                "source": "openai.com",
                "date": self.now,
                "kind": "news",
            }
            for n in range(10)
        ] + [
            {
                "title": "Цифровизация госуслуг в Казахстане: новый сервис GovTech",
                "summary": "МЦРИАП запустило обновление",
                "link": "https://digitalbusiness.kz/govtech-kz",
                "source": "digitalbusiness.kz",
                "date": self.now - timedelta(hours=12),
                "kind": "news",
            },
            {
                "title": "Субсидии АПК в Казахстане перевели в цифровой формат",
                "summary": "Сельское хозяйство и агротехнологии",
                "link": "https://digitalbusiness.kz/apk-kz",
                "source": "digitalbusiness.kz",
                "date": self.now - timedelta(hours=12),
                "kind": "news",
            },
        ]
        chosen = digest.choose(items, {}, self.now, limit=5, weekly=False)
        links = {i["link"] for i in chosen}
        self.assertIn("https://digitalbusiness.kz/govtech-kz", links)
        self.assertIn("https://digitalbusiness.kz/apk-kz", links)

    def test_parse_astanahub_events_extracts_valid_event(self) -> None:
        payload = json.dumps({
            "results": [
                {
                    "title": {"ru": "AI Summit Astana"},
                    "slug": "ai-summit-astana",
                    "absolute_url": "https://astanahub.com/ru/event/ai-summit-astana",
                    "datetime_start": "2026-12-04T10:00:00+05:00",
                    "city": "Astana",
                    "address": "Мәңгілік Ел 55/8, Астана",
                    "event_format": "offline",
                    "content": {"ru": "<p>Форум по ИИ.</p>"},
                }
            ]
        }).encode("utf-8")
        events = digest.parse_astanahub_events(payload, "https://astanahub.com/api/event/timeline/")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["title"], "AI Summit Astana")
        self.assertEqual(events[0]["source"], "astanahub.com")
        self.assertTrue(digest.relevant_event(events[0]))

    # ------------------------------------------------------------------ full-article reader

    def test_extract_article_text_focuses_on_article_and_strips_boilerplate(self) -> None:
        html_doc = """
        <html>
          <head><title>Deep Dive</title></head>
          <body>
            <header><nav><p>Home About Pricing Subscribe Now Sign In</p></nav></header>
            <div class="cookie-banner"><p>We use cookies to improve your browsing experience across our sites.</p></div>
            <article>
              <h1>How Autonomous Agents Reduce Latency by 42%</h1>
              <p>Engineers redesigned the orchestration loop so tool calls run concurrently instead of waiting sequentially for every network roundtrip.</p>
              <p>In production benchmarks across 1200 enterprise workflows, median response time dropped from 9.4 seconds to 5.4 seconds while keeping accuracy stable at 94.2%.</p>
              <p>The team also introduced deterministic guardrails that verify every external citation against fetched source text before delivering a briefing to end users.</p>
            </article>
            <aside class="newsletter-signup"><p>Join 50000 subscribers for weekly updates in your inbox.</p></aside>
            <footer><p>Copyright 2026 Example Media Group. All rights reserved.</p></footer>
          </body>
        </html>
        """
        extracted = digest.extract_article_text(html_doc)
        self.assertIn("42%", extracted)
        self.assertIn("1200 enterprise workflows", extracted)
        self.assertNotIn("We use cookies", extracted)
        self.assertNotIn("Join 50000 subscribers", extracted)
        self.assertNotIn("Copyright 2026", extracted)

    def test_extract_article_text_supports_json_ld_and_rejects_bot_challenge(self) -> None:
        ld_body = (
            "Kazakhstan launched a unified digital registry for agricultural subsidies covering "
            "more than 45000 farms across 17 regions. Farmers now submit satellite-verified parcel "
            "data directly through eGov mobile, cutting approval turnaround from 30 days to 5 days. "
            "Independent auditors highlighted transparency gains and automated anomaly flags."
        )
        html_ld = (
            '<html><head><script type="application/ld+json">'
            + json.dumps({"@type": "NewsArticle", "articleBody": ld_body})
            + "</script></head><body><p>Short stub.</p></body></html>"
        )
        extracted = digest.extract_article_text(html_ld)
        self.assertIn("45000 farms", extracted)
        self.assertIn("30 days to 5 days", extracted)

        challenge = "<html><body><h1>Just a moment...</h1><p>Please verify you are human to continue.</p></body></html>"
        self.assertEqual(digest.extract_article_text(challenge), "")

    # ------------------------------------------------------------------ analyst triage & quality gate

    def test_triage_items_picks_editor_selection_and_falls_back_cleanly(self) -> None:
        items = [
            {
                "id": f"id{i}",
                "title": f"Story {i}",
                "summary": "Summary text",
                "source": "openai.com",
                "link": f"https://openai.com/news/{i}",
                "date": self.now,
                "topics": ["agents"],
            }
            for i in range(10)
        ]

        def fake_llm(*_a, **_kw):
            return {"selected_ids": ["id7", "id2", "id9"], "dropped_reasons": {"id0": "fluff"}}

        picked = digest.triage_items(items, "news", self.now, {"triage_pool_size": 4}, llm_fn=fake_llm)
        self.assertEqual([p["id"] for p in picked[:3]], ["id7", "id2", "id9"])
        self.assertEqual(len(picked), 4)

        def broken_llm(*_a, **_kw):
            raise RuntimeError("quota")

        fallback = digest.triage_items(items, "news", self.now, {"triage_pool_size": 4}, llm_fn=broken_llm)
        self.assertEqual([p["id"] for p in fallback], ["id0", "id1", "id2", "id3"])

    def test_validate_checks_full_article_evidence_and_filters_invented_numbers(self) -> None:
        items = [{
            "id": "abc123456789",
            "title": "OpenAI releases new agent framework",
            "summary": "Short RSS teaser.",
            "article_text": (
                "The company announced 5 core tools for autonomous workflows and measured a 38% "
                "reduction in manual orchestration overhead across pilot teams."
            ),
            "read_mode": "full",
            "source": "openai.com",
            "link": "https://openai.com/news/agents",
            "date": self.now,
            "topics": ["agents"],
        }]
        raw_ok = {
            "executive_summary": "Главный тренд дня — упрощение оркестрации ИИ-агентов.",
            "news": [{
                "id": "abc123456789",
                "tag": "ИИ-агенты",
                "title_ru": "OpenAI упростила сборку автономных агентов",
                "lead": "Вышел фреймворк из 5 базовых инструментов, который снижает ручную настройку на 38%.",
                "key_points": [
                    "В пакет вошли 5 базовых инструментов для рабочих сценариев.",
                    "В пилотных командах затраты на оркестрацию упали на 38%.",
                    "Выдуманный факт про 999 серверов должен отсеяться отдельно.",
                ],
                "evidence": "announced 5 core tools for autonomous workflows",
                "analysis": "Это снижает порог входа: вместо громоздкой обвязки можно быстрее собирать рабочие цепочки.",
                "takeaway": "Стоит сравнить новый подход с текущими пайплайнами на одном пилотном процессе.",
                "score": 9,
            }],
            "tools": [],
        }
        res, rejected = digest.validate(raw_ok, items, False, {"max_news": 4, "max_tools": 2})
        self.assertEqual(len(res["news"]), 1)
        self.assertEqual(rejected, 0)
        # Grounded key points kept, single hallucinated bullet dropped without losing the article!
        self.assertEqual(len(res["news"][0]["key_points"]), 2)
        self.assertEqual(res["news"][0]["read_mode"], "full")

        # Invented metric inside lead still causes full rejection.
        raw_bad_lead = json.loads(json.dumps(raw_ok))
        raw_bad_lead["news"][0]["lead"] = "Компания выпустила 99 базовых инструментов."
        res2, rejected2 = digest.validate(raw_bad_lead, items, False, {"max_news": 4, "max_tools": 2})
        self.assertEqual(len(res2["news"]), 0)
        self.assertEqual(rejected2, 1)

    # ------------------------------------------------------------------ Telegram HTML formatting

    def test_render_and_split_message_produces_clean_safe_html(self) -> None:
        items = [{
            "id": "abc123456789",
            "title": "Agent <Framework> & Co",
            "summary": "Summary",
            "source": "openai.com",
            "link": "https://openai.com/news/agents?a=1&b=2",
            "date": self.now,
            "topics": ["agents"],
            "read_mode": "full",
        }]
        res = {
            "executive_summary": "Короткая картина дня <важно>.",
            "news": [{
                "id": "abc123456789",
                "tag": "ИИ-агенты",
                "title_ru": "Новый стандарт ИИ-агентов",
                "lead": "Понятное объяснение сути.",
                "key_points": ["Факт 1", "Факт 2"],
                "analysis": "Глубокий комментарий аналитика.",
                "takeaway": "Практический вывод.",
                "score": 9,
                "read_mode": "full",
            }],
            "tools": [],
            "trends": [],
            "actions": [],
        }
        rendered = digest.render(items, res, [], [{"source": "https://openai.com/news/rss.xml", "ok": True}], 0, self.now, "news", {"timezone": "Asia/Almaty"})
        self.assertIn("<b>📊 АНАЛИТИЧЕСКИЙ ДАЙДЖЕСТ</b>", rendered)
        self.assertIn("<blockquote>Короткая картина дня &lt;важно&gt;.</blockquote>", rendered)
        self.assertIn("📖 полный разбор", rendered)
        self.assertIn('href="https://openai.com/news/agents?a=1&amp;b=2"', rendered)
        self.assertIn("Разбор аналитика:", rendered)

        # Ensure splitting respects block boundaries and limit.
        big = "\n\n".join(f"<b>Блок {i}</b>\n" + "Текст " * 40 for i in range(25))
        parts = digest.split_message(big, limit=900)
        self.assertGreater(len(parts), 1)
        for part in parts:
            self.assertLessEqual(len(part), 900)
            self.assertEqual(part.count("<b>"), part.count("</b>"))

    def test_parse_telegram_channel_and_github_release_prefix(self) -> None:
        tg_html = b"""
        <div class="tgme_widget_message_wrap">
          <div class="tgme_widget_message" data-post="astana_hub/42">
            <div class="tgme_widget_message_text">Astana Hub launched a new AI Agents accelerator in Kazakhstan. Full details inside.</div>
            <time datetime="2026-12-02T05:00:00+00:00"></time>
          </div>
        </div>
        """
        tg_items = digest.parse_telegram_channel(tg_html, "astana_hub")
        self.assertEqual(len(tg_items), 1)
        self.assertEqual(tg_items[0]["source"], "t.me/astana_hub")
        self.assertEqual(tg_items[0]["link"], "https://t.me/astana_hub/42")
        self.assertIn("agents", digest.topics_of(tg_items[0]))

        atom = b"""<?xml version="1.0" encoding="UTF-8"?>
        <feed xmlns="http://www.w3.org/2005/Atom">
          <entry>
            <title>v2.0.0</title>
            <link rel="alternate" href="https://github.com/n8n-io/n8n/releases/tag/v2.0.0"/>
            <updated>2026-12-02T02:00:00Z</updated>
            <content>Major workflow automation update</content>
          </entry>
        </feed>
        """
        gh_items = digest.parse_feed(atom, "https://github.com/n8n-io/n8n/releases.atom")
        self.assertEqual(len(gh_items), 1)
        self.assertEqual(gh_items[0]["title"], "n8n: v2.0.0")
        self.assertIn("agents", digest.topics_of(gh_items[0]))

    def test_story_clustering_and_expandable_html(self) -> None:
        items = [
            {
                "id": "id1111111111",
                "title": "OpenAI launches Agents SDK v2",
                "summary": "OpenAI announced Agents SDK v2 with MCP support.",
                "source": "openai.com",
                "link": "https://openai.com/news/agents-v2",
                "date": self.now,
                "topics": ["agents"],
                "read_mode": "full",
            },
            {
                "id": "id2222222222",
                "title": "TechCrunch covers OpenAI Agents SDK v2",
                "summary": "Coverage of OpenAI Agents SDK v2 release.",
                "source": "techcrunch.com",
                "link": "https://techcrunch.com/agents-v2",
                "date": self.now,
                "topics": ["agents"],
                "read_mode": "snippet",
            },
        ]
        raw = {
            "executive_summary": "Главный релиз дня — Agents SDK v2.",
            "news": [
                {
                    "id": "id1111111111",
                    "also_ids": ["id2222222222", "nonexistent"],
                    "tag": "ИИ-агенты",
                    "title_ru": "OpenAI выпустила Agents SDK v2 & MCP",
                    "lead": "Вышла новая версия Agents SDK с встроенной поддержкой протокола MCP.",
                    "key_points": ["Поддержка MCP из коробки."],
                    "evidence": "announced Agents SDK v2 with MCP",
                    "analysis": "Упрощает подключение внешних инструментов к агентам.",
                    "takeaway": "Проверить совместимость со своими MCP-серверами.",
                    "score": 9,
                },
                {
                    "id": "id2222222222",
                    "title_ru": "Дубликат сюжета",
                    "lead": "Повторный пересказ.",
                    "evidence": "Coverage of OpenAI Agents SDK",
                    "analysis": "Дубль.",
                    "takeaway": "Нет.",
                    "score": 5,
                },
            ],
            "tools": [],
        }
        res, _ = digest.validate(raw, items, False, {"max_news": 4, "max_tools": 2})
        self.assertEqual(len(res["news"]), 1)
        self.assertEqual(res["news"][0]["also_ids"], ["id2222222222"])
        html_out = digest.render(
            items, res, [], [{"source": "https://openai.com/news/rss.xml", "ok": True}],
            0, self.now, "news", {"timezone": "Asia/Almaty"},
        )
        self.assertIn("Agents SDK v2 &amp; MCP", html_out)
        self.assertIn("<blockquote expandable>", html_out)
        self.assertIn("Также пишут:", html_out)
        self.assertIn("techcrunch.com", html_out)

    def test_parallel_per_article_analysis_handles_skip_failure_and_synthesis(self) -> None:
        items = [
            {
                "id": "art1",
                "title": "DeepMind releases AlphaFlow for agent orchestration",
                "summary": "Short teaser.",
                "article_text": (
                    "Google DeepMind published AlphaFlow, a runtime that coordinates multi-step tool calls "
                    "with 40% lower latency across 500 enterprise benchmarks while preserving deterministic checks. "
                    "Developers can run it locally or in cloud containers with standard JSON tool schemas."
                ),
                "source": "deepmind.google",
                "link": "https://deepmind.google/blog/alphaflow",
                "date": self.now,
                "topics": ["agents"],
            },
            {
                "id": "art2",
                "title": "New open-source MCP Debugger CLI",
                "summary": "CLI tool for inspecting MCP server traffic.",
                "article_text": (
                    "MCP Debugger is a lightweight open-source CLI tool that records tool requests and responses "
                    "for Model Context Protocol servers, helping teams catch schema mismatches in under 5 minutes. "
                    "It works with Python and Node.js agents without modifying production server code."
                ),
                "source": "github.com",
                "link": "https://github.com/example/mcp-debugger",
                "date": self.now,
                "topics": ["agents"],
            },
            {
                "id": "art3",
                "title": "Generic PR fluff announcement",
                "summary": "Company excited about AI future.",
                "article_text": "",
                "source": "example.com",
                "link": "https://example.com/fluff",
                "date": self.now,
                "topics": ["models"],
            },
            {
                "id": "art4",
                "title": "Article that hits transient model error",
                "summary": "Transient timeout test.",
                "article_text": "",
                "source": "example.com",
                "link": "https://example.com/timeout",
                "date": self.now,
                "topics": ["govtech"],
            },
        ]

        def fake_per_article_llm(prompt: str, **_kw):
            if "AlphaFlow" in prompt:
                return {
                    "category": "news",
                    "tag": "ИИ-агенты",
                    "title_ru": "DeepMind выпустила AlphaFlow для быстрой оркестрации агентов",
                    "lead": "Вышла среда AlphaFlow, которая снижает задержку агентных цепочек на 40% на 500 бенчмарках.",
                    "key_points": [
                        "Снижение задержки составило 40% в корпоративных тестах.",
                        "Поддерживает запуск локально и в облачных контейнерах.",
                    ],
                    "analysis": "Это снимает главную боль многошаговых агентов — медленное ожидание цепочки вызовов.",
                    "takeaway": "Проверить совместимость со своими JSON-схемами инструментов.",
                    "evidence": "coordinates multi-step tool calls with 40% lower latency",
                    "score": 9,
                }
            if "MCP Debugger" in prompt:
                return {
                    "category": "tool",
                    "tag": "Инструмент",
                    "title_ru": "MCP Debugger CLI",
                    "lead": "Open-source утилита для перехвата и отладки запросов к MCP-серверам за 5 минут.",
                    "key_points": [],
                    "analysis": "Ускоряет отладку интеграций агентов.",
                    "takeaway": "Попробовать на локальном Python MCP-сервере.",
                    "evidence": "records tool requests and responses for Model Context Protocol",
                    "score": 8,
                }
            if "PR fluff" in prompt:
                return {"category": "skip"}
            raise RuntimeError("transient timeout on art4")

        res, rejected = digest.analyze_articles_parallel(
            items, "news", self.now, {"max_news": 4, "max_tools": 2}, llm_fn=fake_per_article_llm
        )
        self.assertEqual(rejected, 0)
        self.assertEqual(len(res["news"]), 1)
        self.assertEqual(len(res["tools"]), 1)
        self.assertEqual(res["news"][0]["id"], "art1")
        self.assertEqual(res["tools"][0]["id"], "art2")

        def fake_synth_llm(*_a, **_kw):
            return {
                "executive_summary": "Главный вектор дня — ускорение и отладка агентных систем в проде.",
                "trends": [{"title": "Ускорение агентов", "text": "Инструменты зреют.", "ids": ["art1", "art2"]}],
                "actions": [{"task": "Потестировать MCP Debugger", "why": "Ускорит отладку", "id": "art2"}],
            }

        res = digest.synthesize_briefing(res, items, "weekly", self.now, llm_fn=fake_synth_llm)
        self.assertIn("ускорение и отладка", res["executive_summary"])
        self.assertEqual(len(res["trends"]), 1)
        self.assertEqual(len(res["actions"]), 1)

    def test_catalog_includes_direct_rss_for_top_ai_blogs(self) -> None:
        cfg = {"timezone": "Asia/Almaty", "source_catalog": "sources.json", "source_batch_size": 40}
        all_feeds = digest.catalog_feeds(cfg, self.now)
        self.assertIn("https://blogs.microsoft.com/ai/feed/", all_feeds)
        self.assertIn("https://blog.langchain.com/rss/", all_feeds)
        self.assertIn("https://blog.n8n.io/rss/", all_feeds)
        self.assertIn("https://ourworldindata.org/atom.xml", all_feeds)

    def test_model_cooldown_deprioritizes_overloaded_models(self) -> None:
        from agent import analyst
        analyst._MODEL_COOLDOWN.clear()
        analyst._mark_model_cooldown("gemini-3.5-flash", seconds=60.0)
        ordered = analyst._order_models_with_cooldown(
            ["gemini-3.5-flash", "gemini-flash-latest", "gemini-3.5-flash-lite"]
        )
        self.assertEqual(ordered[0], "gemini-flash-latest")
        self.assertEqual(ordered[-1], "gemini-3.5-flash")
        analyst._MODEL_COOLDOWN.clear()


if __name__ == "__main__":
    unittest.main()
