import json
import unittest
from datetime import datetime, timedelta, timezone

import digest


class DigestTests(unittest.TestCase):
    def setUp(self) -> None:
        self.now = datetime(2026, 12, 2, 3, 0, tzinfo=timezone.utc)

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

    def test_validate_enforces_exact_evidence_and_no_invented_numbers(self) -> None:
        items = [{
            "id": "abc123456789",
            "title": "OpenAI releases new agent framework with 5 tools",
            "summary": "The company announced 5 core tools for autonomous workflows.",
            "source": "openai.com",
            "link": "https://openai.com/news/agents",
            "date": self.now,
            "topics": ["agents"],
        }]
        raw_ok = {
            "news": [{
                "id": "abc123456789",
                "title_ru": "OpenAI представила фреймворк агентов",
                "fact": "Компания заявила о 5 базовых инструментах для автономных сценариев.",
                "evidence": "announced 5 core tools for autonomous",
                "analysis": "Упрощает создание агентных цепочек.",
                "use": "Тестирование в рабочих процессах автоматизации.",
                "score": 8,
            }],
            "tools": [],
        }
        res, rejected = digest.validate(raw_ok, items, False, {"max_news": 5, "max_tools": 3})
        self.assertEqual(len(res["news"]), 1)
        self.assertEqual(rejected, 0)

        raw_bad_num = json.loads(json.dumps(raw_ok))
        raw_bad_num["news"][0]["fact"] = "Компания заявила о 99 базовых инструментах."
        res2, rejected2 = digest.validate(raw_bad_num, items, False, {"max_news": 5, "max_tools": 3})
        self.assertEqual(len(res2["news"]), 0)
        self.assertEqual(rejected2, 1)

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

    def test_story_clustering_and_html_render(self) -> None:
        items = [
            {
                "id": "id1111111111",
                "title": "OpenAI launches Agents SDK v2",
                "summary": "OpenAI announced Agents SDK v2 with MCP support.",
                "source": "openai.com",
                "link": "https://openai.com/news/agents-v2",
                "date": self.now,
                "topics": ["agents"],
            },
            {
                "id": "id2222222222",
                "title": "TechCrunch covers OpenAI Agents SDK v2",
                "summary": "Coverage of OpenAI Agents SDK v2 release.",
                "source": "techcrunch.com",
                "link": "https://techcrunch.com/agents-v2",
                "date": self.now,
                "topics": ["agents"],
            },
        ]
        raw = {
            "news": [
                {
                    "id": "id1111111111",
                    "also_ids": ["id2222222222", "nonexistent"],
                    "title_ru": "OpenAI выпустила Agents SDK v2 & MCP",
                    "fact": "Компания заявила о выходе Agents SDK с поддержкой MCP.",
                    "evidence": "announced Agents SDK v2 with MCP",
                    "analysis": "Упрощает интеграцию инструментов.",
                    "use": "Тестирование в автоматизации.",
                    "score": 9,
                },
                {
                    "id": "id2222222222",
                    "title_ru": "Дубликат сюжета",
                    "fact": "Повторный пересказ.",
                    "evidence": "Coverage of OpenAI Agents SDK",
                    "analysis": "Дубль.",
                    "use": "Нет.",
                    "score": 5,
                },
            ],
            "tools": [],
        }
        res, _ = digest.validate(raw, items, False, {"max_news": 5, "max_tools": 3})
        self.assertEqual(len(res["news"]), 1)
        self.assertEqual(res["news"][0]["also_ids"], ["id2222222222"])
        html_out = digest.render(items, res, [], [{"source": "https://openai.com/news/rss.xml", "ok": True}], 0, self.now, "news", {"timezone": "Asia/Almaty"})
        self.assertIn("Agents SDK v2 &amp; MCP", html_out)
        self.assertIn("<blockquote expandable>", html_out)
        self.assertIn("Также пишут:", html_out)
        self.assertIn("techcrunch.com", html_out)


if __name__ == "__main__":
    unittest.main()
