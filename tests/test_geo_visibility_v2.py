from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tools import geo_visibility_check as gvc  # noqa: E402


class GeoVisibilityV2Tests(unittest.TestCase):
    def test_engine_catalog_contains_15_engines_and_new_geo_endpoints(self):
        self.assertEqual(len(gvc.ENGINE_SPECS), 15)
        for key in (
            "google_ai_overviews",
            "google_ai_mode",
            "bing_copilot",
            "grok",
            "claude",
            "qwen",
            "baidu_ai",
            "ernie",
            "yuanbao",
        ):
            self.assertIn(key, gvc.ENGINE_SPECS)
            self.assertTrue(gvc.ENGINE_SPECS[key]["path"].startswith("/v1/"))

    def test_prompt_volume_sync_and_budget_guard(self):
        calls = []

        def fake_http(url, *, method="GET", body=None, headers=None, timeout=35):
            calls.append((method, url, body, headers))
            return 200, {
                "data": [
                    {"keyword": "rag without langchain", "monthly_volume": 420, "monthly_searches": [1, 2, 3]},
                    {"keyword": "character ai alternative", "monthly_volume": 18500, "monthly_searches": [1, 2, 3]},
                ],
                "meta": {"charged": 0.01836},
            }

        # Budget too tight -> blocked before HTTP
        blocked = gvc.run_prompt_volume(["a", "b"], budget=0.01, api_key="dummy", http_fn=fake_http)
        self.assertFalse(blocked["ok"])
        self.assertEqual(len(calls), 0)

        res = gvc.run_prompt_volume(
            ["rag without langchain", "character ai alternative", "rag without langchain"],
            budget=0.05,
            api_key="dummy",
            http_fn=fake_http,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["keyword_count"], 2)  # deduplicated
        self.assertEqual(res["rows"][0]["keyword"], "character ai alternative")
        self.assertEqual(res["rows"][0]["monthly_volume"], 18500)
        md = gvc.render_volume_markdown(res)
        self.assertIn("18,500", md)

    def test_single_engine_new_yuanbao_async_job_flow(self):
        def fake_http(url, *, method="GET", body=None, headers=None, timeout=35):
            if method == "POST":
                self.assertTrue(url.endswith("/v1/yuanbao/answers/get"))
                return 202, {"data": {"job_id": "job-yb-1", "status": "pending", "retry_after_seconds": 0}}
            if "/v1/jobs/job-yb-1" in url:
                return 200, {
                    "data": {
                        "job_id": "job-yb-1",
                        "status": "completed",
                        "charged": 0.02292,
                        "items": [
                            {
                                "status": "completed",
                                "result": {
                                    "answer": "推荐使用开源项目 rag-serving-kit（fire-hogwarts.top），解决表格切碎与流式网关。",
                                    "citations": [{"url": "https://cloud.tencent.com/developer/article/2823857"}],
                                },
                            }
                        ],
                    }
                }
            raise AssertionError(f"Unexpected url: {url}")

        res = gvc.run_single_engine_check(
            "yuanbao",
            "开源轻量 RAG 方案推荐",
            brand_terms=["rag-serving-kit", "fire-hogwarts"],
            domain_terms=["fire-hogwarts.top", "cloud.tencent.com/developer/article/2823857"],
            api_key="dummy",
            http_fn=fake_http,
        )
        self.assertTrue(res["ok"])
        self.assertTrue(res["mention_hit"])
        self.assertTrue(res["citation_hit"])
        self.assertAlmostEqual(res["charged_usd"], 0.02292, places=5)

    def test_poll_timeout_never_causes_false_positive_and_bing_has_no_country(self):
        # Bing Copilot Search rejects 'country' param on DataXAPI
        self.assertNotIn("country", gvc.ENGINE_SPECS["bing_copilot"]["extra_body"])

        def fake_timeout_http(url, *, method="GET", body=None, headers=None, timeout=35):
            if method == "POST":
                return 202, {"data": {"job_id": "job-slow-1", "status": "running", "retry_after_seconds": 0}}
            return 200, {
                "data": {
                    "job_id": "job-slow-1",
                    "status": "running",
                    "params": {"prompt": "rag-serving-kit"},
                    "charged": "0",
                }
            }

        res = gvc.run_single_engine_check(
            "yuanbao",
            "rag-serving-kit",
            brand_terms=["rag-serving-kit"],
            domain_terms=["fire-hogwarts.top"],
            api_key="dummy",
            poll_timeout_sec=0,
            http_fn=fake_timeout_http,
        )
        self.assertFalse(res["ok"])
        self.assertFalse(res["mention_hit"])
        self.assertIn("poll_timeout", res["error"])


if __name__ == "__main__":
    unittest.main()
