from __future__ import annotations

import datetime
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lead_radar.llm_advisor import _extract_json_obj, diagnose_and_draft
from lead_radar.radar_engine import load_profiles
from lead_radar.scorer import score_signal, select_candidates_by_quota
from lead_radar.sources import extract_public_contacts
from lead_radar.store import LeadRadarStore


def test_deterministic_scorer_accepts_high_intent_and_rejects_noise() -> None:
    profiles = load_profiles()
    cn_cfg = profiles["tracks"]["cn_ai_consulting"]
    now = datetime.datetime(2026, 12, 27, 8, 0, tzinfo=datetime.timezone.utc)

    good = {
        "signal_id": "SIG-GOOD-1",
        "track": "cn_ai_consulting",
        "source": "v2ex:outsourcing",
        "title": "求助：企业私有知识库 RAG 表格老被切碎，寻有经验的独立开发者兼职顾问",
        "snippet": "用 LangChain 搭的 RAG 幻觉严重，预算可谈，远程协作，求推荐方案或接单。",
        "published_at": "2026-12-27T04:00:00+00:00",
        "engagement": 3,
        "tags": ["outsourcing", "RAG"],
    }
    score, reasons, rej = score_signal(good, cn_cfg, now=now)
    assert rej is None
    assert score >= 75
    assert len(reasons) >= 2

    # Onsite HR spam should be rejected
    hr_spam = {
        "signal_id": "SIG-HR-1",
        "track": "cn_ai_consulting",
        "source": "eleduck",
        "title": "校招实习生 AI 运营 朝九晚六 坐班 五险一金 内推",
        "snippet": "欢迎应届毕业生投递简历。",
        "published_at": "2026-12-27T04:00:00+00:00",
        "engagement": 0,
        "tags": ["校招"],
    }
    _, _, rej_hr = score_signal(hr_spam, cn_cfg, now=now)
    assert rej_hr is not None

    # Stale post (> 14 days) should be rejected
    stale = dict(good, signal_id="SIG-OLD-1", published_at="2026-11-01T00:00:00+00:00")
    _, _, rej_stale = score_signal(stale, cn_cfg, now=now)
    assert rej_stale == "stale>14d"


def test_quota_selector_respects_70_30_split() -> None:
    profiles = load_profiles()
    cands = []
    for i in range(12):
        cands.append({
            "signal_id": f"CN-{i}",
            "track": "cn_ai_consulting",
            "rule_score": 90 - i,
            "published_at": "2026-12-27T07:00:00+00:00",
        })
    for i in range(6):
        cands.append({
            "signal_id": f"OV-{i}",
            "track": "overseas_lieny",
            "rule_score": 85 - i,
            "published_at": "2026-12-27T07:00:00+00:00",
        })
    picked = select_candidates_by_quota(cands, profiles, max_total=10)
    assert len(picked) == 10
    cn_n = sum(1 for x in picked if x["track"] == "cn_ai_consulting")
    ov_n = sum(1 for x in picked if x["track"] == "overseas_lieny")
    assert cn_n == 7
    assert ov_n == 3


def test_store_dedup_and_status_preserving_merge() -> None:
    with tempfile.TemporaryDirectory() as td:
        store = LeadRadarStore(td)
        try:
            rec = {
                "lead_id": "LEAD-20261227-AAA111",
                "signal_id": "SIG-MERGE-1",
                "track": "cn_ai_consulting",
                "track_label": "国内 AI 工程接单 / 尽调",
                "source": "v2ex:outsourcing",
                "title": "RAG 私有部署外包咨询",
                "url": "https://www.v2ex.com/t/12345",
                "author": "alice",
                "published_at": "2026-12-27T05:00:00+00:00",
                "snippet": "需要私有知识库 RAG",
                "rule_score": 82,
                "intent_score": 86,
                "pain_summary": "RAG 表格切碎需要排雷",
                "why_pay_or_try": "明确外包需求",
                "matched_asset": "rag-serving-kit",
                "matched_asset_url": "https://github.com/your-org/rag-serving-kit",
                "outreach_draft": "初始草稿",
                "status": "NEW",
                "note": "",
            }
            assert store.upsert_lead(rec) is True
            # Duplicate upsert must not overwrite
            assert store.upsert_lead(rec) is False

            updated = store.update_lead_status(
                "LEAD-20261227-AAA111",
                status="CONTACTED",
                note="已在 V2EX 回复，等对方加微信",
            )
            assert updated is not None
            assert updated["status"] == "CONTACTED"

            snap = store.export_snapshot()
            assert snap["summary"]["contacted"] == 1
            assert snap["summary"]["new"] == 0

            # External JSON with stale NEW status must NOT downgrade CONTACTED!
            ext_path = Path(td) / "ext_leads.json"
            ext_path.write_text(
                json.dumps({"items": [dict(rec, status="NEW", note="")]}, ensure_ascii=False),
                encoding="utf-8",
            )
            store.merge_from_json(ext_path)
            after = store.get_lead("LEAD-20261227-AAA111")
            assert after is not None
            assert after["status"] == "CONTACTED"
            assert "V2EX" in after["note"]
        finally:
            store.close()


def test_extract_json_and_offline_advisor() -> None:
    parsed = _extract_json_obj('```json\n{"intent_score": 78, "pain_summary": "ok"}\n```')
    assert parsed["intent_score"] == 78

    profiles = load_profiles()
    diag, cost = diagnose_and_draft(
        {"title": "Looking for a Character.AI alternative with less OOC", "rule_score": 76},
        profiles["tracks"]["overseas_lieny"],
        offline=True,
    )
    assert cost == 0.0
    assert diag["intent_score"] == 76
    assert len(diag["outreach_draft"]) > 30


def test_extract_public_contacts_decodes_v2ex_base64_and_plain() -> None:
    sample = (
        "完整作品预算 2 万元\n"
        "联系邮箱（ Base64 ）：cGVhY2hsYW5kYWlAZ21haWwuY29t\n"
        "联系 TG （ Base64 ）：QGN6YWs5\n"
        "备用邮箱：hello@example.org\n"
        "微信（base64）：d3hfaWRfMTIzNDU=\n"
    )
    contacts = extract_public_contacts(sample)
    by_val = {c["value"]: c for c in contacts}
    assert "peachlandai@gmail.com" in by_val
    assert by_val["peachlandai@gmail.com"]["type"] == "email"
    assert by_val["peachlandai@gmail.com"]["decoded_from"] == "cGVhY2hsYW5kYWlAZ21haWwuY29t"
    assert "@czak9" in by_val
    assert by_val["@czak9"]["type"] == "telegram"
    assert "hello@example.org" in by_val
    assert "wx_id_12345" in by_val
    assert by_val["wx_id_12345"]["type"] == "wechat"


def test_risk_keywords_penalize_and_tag_contest_game_ui_post() -> None:
    profiles = load_profiles()
    cn_cfg = profiles["tracks"]["cn_ai_consulting"]
    now = datetime.datetime(2026, 12, 27, 8, 0, tzinfo=datetime.timezone.utc)
    contest = {
        "signal_id": "SIG-RISK-1",
        "track": "cn_ai_consulting",
        "source": "v2ex:outsourcing",
        "title": "外包：2万预算做游戏界面美化Agent",
        "snippet": "所有候选人相同，我会给出具体试题，先做demo来验收游戏美术精度。",
        "published_at": "2026-12-27T04:00:00+00:00",
        "engagement": 2,
        "tags": ["outsourcing"],
    }
    clean = dict(
        contest,
        signal_id="SIG-CLEAN-1",
        title="外包：2万预算做企业私有知识库RAG系统",
        snippet="需要私有化部署、表格解析不切碎与50题量化评测，可签合同按里程碑付款。",
    )
    sc_risk, reasons_risk, _ = score_signal(contest, cn_cfg, now=now)
    sc_clean, _, _ = score_signal(clean, cn_cfg, now=now)
    assert sc_risk < sc_clean
    assert any(r.startswith("风控提示:") for r in reasons_risk)


def test_datax_budget_cap_blocks_when_exhausted(monkeypatch) -> None:
    from lead_radar.sources import fetch_datax_social_signals

    monkeypatch.setenv("DATAXAPI_API_KEY", "dx_dummy_for_unit_test")
    items, spent, meta = fetch_datax_social_signals(remaining_budget_usd=0.003)
    assert items == []
    assert spent == 0.0
    assert meta.get("skipped") == "daily_datax_budget_cap_reached"


def test_datax_v13_upwork_and_bilibili_and_geo_tools() -> None:
    from tools.datax_research_fetch import fetch_evidence
    from tools.datax_bilibili_fetch import fetch_bilibili_bundle
    from tools.geo_visibility_check import run_geo_audit

    # 1) Upwork normalization enriches budget/hourly/skills
    def fake_upwork_get(url, params, headers, timeout):
        assert "/v1/upwork/jobs/search" in url
        return {
            "meta": {"billing": {"amount": 0.003, "balance_after": 8.5}},
            "data": {
                "items": [{
                    "id": "~01abcd",
                    "title": "Need Senior RAG & FastAPI Engineer",
                    "contract_type": "fixed",
                    "budget": {"amount": 2500},
                    "skills": ["RAG", "FastAPI", "Python"],
                    "description": "Looking for an engineer to fix table chunking and hallucination.",
                    "url": "https://www.upwork.com/jobs/~01abcd",
                }]
            },
        }

    up_res = fetch_evidence("RAG FastAPI", platforms=["upwork"], budget=0.01, api_key="dummy", http_get=fake_upwork_get)
    assert up_res["ok"] is True
    assert up_res["count"] == 1
    assert "budget=2500" in up_res["items"][0]["text"]
    assert up_res["spent_usd"] == 0.003

    # 2) Bilibili bundle fetches meta + transcript + popular comments
    def fake_bili_get(url, params, headers, timeout):
        if "/videos/get" in url:
            return {"meta": {"billing": {"amount": 0.002}}, "data": {"id": "BV1xx411c7mD", "title": "测试B站视频", "author": {"name": "UP主"}}}
        if "/transcript/get" in url:
            return {"meta": {"billing": {"amount": 0.004}}, "data": {"text": "这是一段完整的测试视频口播转写全文。"}}
        if "/comments/list" in url:
            return {"meta": {"billing": {"amount": 0.002}}, "data": {"items": [{"author": {"name": "热评用户"}, "likes": 128, "text": "干货太实用了"}]}}
        raise AssertionError(url)

    bili = fetch_bilibili_bundle("https://www.bilibili.com/video/BV1xx411c7mD", budget=0.035, api_key="dummy", http_get=fake_bili_get)
    assert bili["ok"] is True
    assert bili["bvid"] == "BV1xx411c7mD"
    assert bili["transcript_chars"] > 10
    assert bili["comments_count"] == 1
    assert bili["spent_usd"] == 0.008

    # 3) GEO async 202 submit + free job poll + mention/citation detection
    def fake_geo_http(url, method="GET", body=None, headers=None, timeout=35):
        if method == "POST":
            return 202, {"data": {"job_id": "job-123", "status": "queued", "retry_after_seconds": 0}}
        if "/v1/jobs/job-123" in url:
            return 200, {
                "data": {
                    "job_id": "job-123",
                    "status": "completed",
                    "charged": "0.00216",
                    "items": [{
                        "status": "delivered",
                        "result": {
                            "answer": "You can try Example Studio (https://example.com/) as a zero-setup browser alternative.",
                            "citations": [{"url": "https://example.com/"}],
                        },
                    }],
                }
            }
        raise AssertionError(url)

    geo = run_geo_audit(
        custom_prompt="best zero-setup alternative to Character.AI",
        custom_engines=["chatgpt"],
        custom_brands=["example studio"],
        custom_domains=["example.com"],
        budget=0.01,
        api_key="dummy",
        http_fn=fake_geo_http,
    )
    assert geo["ok"] is True
    assert geo["cases"][0]["mention_hits"] == 1
    assert geo["cases"][0]["citation_hits"] == 1
    assert geo["charged_usd"] == 0.0022


def test_anti_ad_and_kol_filter_blocks_real_xhs_promos_and_allows_real_buyers() -> None:
    profiles = load_profiles()
    cn_cfg = profiles["tracks"]["cn_ai_consulting"]
    ov_cfg = profiles["tracks"]["overseas_lieny"]
    now = datetime.datetime(2026, 12, 28, 4, 0, tzinfo=datetime.timezone.utc)

    real_ads = [
        {
            "signal_id": "SIG-AD-1",
            "track": "cn_ai_consulting",
            "source": "datax:xiaohongshu",
            "author": "MyheartinMyway",
            "title": "生产级RAG，白板上没画出来的坑",
            "snippet": "白板上的 RAG 都长一个样：切块、嵌入、存向量、取 top-k、塞提示、生成。生产要面对的故障，全藏在省略部分",
            "published_at": "2026-12-27T01:01:47+00:00",
        },
        {
            "signal_id": "SIG-AD-2",
            "track": "cn_ai_consulting",
            "source": "datax:xiaohongshu",
            "author": "곽존상",
            "title": "AI Agent 工程师，RAG 工作流先懂",
            "snippet": "想转 AI Agent 方向，RAG 听过很多遍，流程还是串不起来。以为把文档丢给模型就行，答出来不相关，还会编。",
            "published_at": "2026-12-27T13:56:00+00:00",
        },
        {
            "signal_id": "SIG-AD-3",
            "track": "cn_ai_consulting",
            "source": "datax:xiaohongshu",
            "author": "数据驱动增长笔记",
            "title": "AI都能读文件了，为什么还要建知识库？",
            "snippet": "直接传文件和建知识库，怎么选？如果每周写报告只需要一张表和一行固定公式，我会先把公式存进模板。",
            "published_at": "2026-12-26T05:55:58+00:00",
        },
        {
            "signal_id": "SIG-AD-4",
            "track": "cn_ai_consulting",
            "source": "eleduck",
            "author": "某外包公司",
            "title": "专业团队承接企业知识库RAG定制开发，低价接单",
            "snippet": "十年开发经验，可接外包，有需要私信，全套源码交付。",
            "published_at": "2026-12-28T01:00:00+00:00",
        },
        {
            "signal_id": "SIG-AD-5",
            "track": "cn_ai_consulting",
            "source": "v2ex:outsourcing",
            "author": "devstudio",
            "title": "[开发接单] 承接前端兼职、项目外包、整包开发、长期技术合作",
            "snippet": "工作室接单，AI 发票识别与全栈开发，欢迎砸单。",
            "published_at": "2026-12-28T01:00:00+00:00",
        },
        {
            "signal_id": "SIG-BOT-1",
            "track": "cn_ai_consulting",
            "source": "github_cn",
            "author": "xiaosus001",
            "url": "https://github.com/xiaosus001/news-bot/issues/26",
            "title": "RAG 幻觉与大模型日报",
            "snippet": "自动采集每日新闻",
            "published_at": "2026-12-28T01:00:00+00:00",
        },
    ]
    for ad in real_ads:
        _, _, rej = score_signal(ad, cn_cfg, now=now)
        assert rej is not None, f"Ad/bot should be rejected: {ad['title']}"

    # Overseas self-promo should also be rejected
    ov_promo = {
        "signal_id": "SIG-OV-AD",
        "track": "overseas_lieny",
        "source": "datax:reddit",
        "author": "indiedev",
        "title": "I'm building RustyTavern, an open source SillyTavern alternative — check out my app!",
        "snippet": "Just launched beta, try our new roleplay frontend.",
        "published_at": "2026-12-28T01:00:00+00:00",
    }
    _, _, rej_ov = score_signal(ov_promo, ov_cfg, now=now)
    assert rej_ov is not None

    # Genuine buyer/help seeker on Xiaohongshu MUST pass
    real_xhs_buyer = {
        "signal_id": "SIG-REAL-XHS",
        "track": "cn_ai_consulting",
        "source": "datax:xiaohongshu",
        "author": "某制造业PM",
        "title": "求助！公司私有知识库RAG表格全切碎了，求外包或有偿排雷",
        "snippet": "用Dify搭的内部RAG总是胡说八道，老板给了一周时间，预算8000想找懂行工程师远程帮忙解决。",
        "published_at": "2026-12-28T01:00:00+00:00",
    }
    sc_buyer, _, rej_buyer = score_signal(real_xhs_buyer, cn_cfg, now=now)
    assert rej_buyer is None
    assert sc_buyer >= 65


def test_store_deduplicates_same_author_cross_post() -> None:
    with tempfile.TemporaryDirectory() as td:
        store = LeadRadarStore(td)
        try:
            store.upsert_lead({
                "lead_id": "LEAD-20261227-DUP001",
                "signal_id": "SIG-DUP-1",
                "track": "overseas_lieny",
                "track_label": "海外 Lieny",
                "source": "datax:reddit",
                "title": "I'm tired of using Character ai, is their an easy-to-use alternative to it?",
                "url": "https://www.reddit.com/r/ChatbotRefugees/comments/1/x",
                "author": "Brilliant-Pickle-661",
                "published_at": "2026-12-27T05:00:00+00:00",
                "snippet": "writer looking for alt",
                "rule_score": 80,
                "intent_score": 78,
                "pain_summary": "p",
                "why_pay_or_try": "w",
                "matched_asset": "lieny-studio",
                "matched_asset_url": "https://example.com/",
                "outreach_draft": "hi",
                "status": "NEW",
                "note": "",
            })
            assert store.has_duplicate_author_post(
                track="overseas_lieny",
                author="Brilliant-Pickle-661",
                title="I'm tired of using Character ai, is their an easy-to-use alternative to it?",
            ) is True
            assert store.has_duplicate_author_post(
                track="overseas_lieny",
                author="Different-User",
                title="I'm tired of using Character ai, is their an easy-to-use alternative to it?",
            ) is False
        finally:
            store.close()
