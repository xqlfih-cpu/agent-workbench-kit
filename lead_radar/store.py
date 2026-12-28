#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
lead_radar/store.py — SQLite WAL 去重存储 + leads.json 跨端状态保真合流器

核心保护：
  1. 已扫描过的 signal_id 永久去重，绝不重复花 LLM Token 评估同一条帖子
  2. 云端 wb-a 与本机电脑双跑合流时，严格保留人工状态（CONTACTED / REPLIED / WON / IGNORED）
     及人工改写过的草稿与跟进备注，绝不会被自动巡检覆盖回 NEW。
"""
from __future__ import annotations

import datetime
import json
import os
import sqlite3
import tempfile
from pathlib import Path
from typing import Any

VALID_STATUSES = ("NEW", "CONTACTED", "REPLIED", "WON", "IGNORED")
STATUS_RANK = {"NEW": 0, "IGNORED": 1, "CONTACTED": 2, "REPLIED": 3, "WON": 4}


def now_iso() -> str:
    return datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).isoformat(timespec="seconds")


class LeadRadarStore:
    def __init__(self, data_dir: str | Path) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / "lead_radar.sqlite3"
        self.json_path = self.data_dir / "leads.json"
        self._conn = sqlite3.connect(str(self.db_path))
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._init_schema()

    def _init_schema(self) -> None:
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS seen_signals (
                signal_id TEXT PRIMARY KEY,
                track TEXT NOT NULL,
                source TEXT NOT NULL,
                url TEXT NOT NULL,
                rule_score INTEGER NOT NULL,
                qualified INTEGER NOT NULL,
                first_seen_at TEXT NOT NULL
            )
            """
        )
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS leads (
                lead_id TEXT PRIMARY KEY,
                signal_id TEXT UNIQUE NOT NULL,
                track TEXT NOT NULL,
                track_label TEXT NOT NULL,
                source TEXT NOT NULL,
                title TEXT NOT NULL,
                url TEXT NOT NULL,
                author TEXT NOT NULL,
                published_at TEXT NOT NULL,
                snippet TEXT NOT NULL,
                rule_score INTEGER NOT NULL,
                intent_score INTEGER NOT NULL,
                pain_summary TEXT NOT NULL,
                why_pay_or_try TEXT NOT NULL,
                matched_asset TEXT NOT NULL,
                matched_asset_url TEXT NOT NULL,
                outreach_draft TEXT NOT NULL,
                contacts_json TEXT NOT NULL DEFAULT '[]',
                risk_flags_json TEXT NOT NULL DEFAULT '[]',
                status TEXT NOT NULL DEFAULT 'NEW',
                note TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        cols = {row[1] for row in self._conn.execute("PRAGMA table_info(leads)").fetchall()}
        if "contacts_json" not in cols:
            self._conn.execute("ALTER TABLE leads ADD COLUMN contacts_json TEXT NOT NULL DEFAULT '[]'")
        if "risk_flags_json" not in cols:
            self._conn.execute("ALTER TABLE leads ADD COLUMN risk_flags_json TEXT NOT NULL DEFAULT '[]'")
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS scan_runs (
                run_id TEXT PRIMARY KEY,
                ran_at TEXT NOT NULL,
                runner TEXT NOT NULL,
                raw_fetched INTEGER NOT NULL,
                rule_passed INTEGER NOT NULL,
                llm_evaluated INTEGER NOT NULL,
                new_qualified INTEGER NOT NULL,
                est_cost_cny REAL NOT NULL,
                datax_spent_usd REAL NOT NULL DEFAULT 0.0,
                sources_json TEXT NOT NULL
            )
            """
        )
        run_cols = {row[1] for row in self._conn.execute("PRAGMA table_info(scan_runs)").fetchall()}
        if "datax_spent_usd" not in run_cols:
            self._conn.execute("ALTER TABLE scan_runs ADD COLUMN datax_spent_usd REAL NOT NULL DEFAULT 0.0")
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    def is_seen(self, signal_id: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM seen_signals WHERE signal_id = ?", (signal_id,)
        ).fetchone()
        return row is not None

    def has_duplicate_author_post(self, *, track: str, author: str, title: str) -> bool:
        """Detect cross-posted duplicates by the same author with the same title (e.g. Reddit multi-sub)."""
        auth = str(author or "").strip().lower()
        norm_title = "".join(ch for ch in str(title or "").strip().lower() if ch.isalnum())[:48]
        if not auth or auth in ("unknown", "v2exer", "电鸭用户", "github-user", "hn-user") or len(norm_title) < 10:
            return False
        rows = self._conn.execute(
            "SELECT title FROM leads WHERE track = ? AND lower(author) = ?",
            (track, auth),
        ).fetchall()
        for (existing_title,) in rows:
            ex_norm = "".join(ch for ch in str(existing_title or "").strip().lower() if ch.isalnum())[:48]
            if ex_norm and ex_norm == norm_title:
                return True
        return False

    def mark_seen(
        self,
        *,
        signal_id: str,
        track: str,
        source: str,
        url: str,
        rule_score: int,
        qualified: bool,
    ) -> None:
        self._conn.execute(
            """
            INSERT OR REPLACE INTO seen_signals(signal_id, track, source, url, rule_score, qualified, first_seen_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (signal_id, track, source, url, int(rule_score), 1 if qualified else 0, now_iso()),
        )
        self._conn.commit()

    def upsert_lead(self, lead: dict[str, Any]) -> bool:
        """Insert new qualified lead; if already exists, NEVER downgrade human status or wipe note."""
        ts = now_iso()
        existing = self._conn.execute(
            "SELECT status, note, outreach_draft FROM leads WHERE signal_id = ?",
            (lead["signal_id"],),
        ).fetchone()
        if existing:
            return False
        contacts_json = json.dumps(lead.get("contacts") or [], ensure_ascii=False)
        risk_flags_json = json.dumps(lead.get("risk_flags") or [], ensure_ascii=False)
        self._conn.execute(
            """
            INSERT INTO leads(
                lead_id, signal_id, track, track_label, source, title, url, author,
                published_at, snippet, rule_score, intent_score, pain_summary,
                why_pay_or_try, matched_asset, matched_asset_url, outreach_draft,
                contacts_json, risk_flags_json, status, note, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                lead["lead_id"],
                lead["signal_id"],
                lead["track"],
                lead.get("track_label") or lead["track"],
                lead["source"],
                lead["title"],
                lead["url"],
                lead.get("author") or "unknown",
                lead.get("published_at") or ts,
                (lead.get("snippet") or "")[:600],
                int(lead.get("rule_score") or 0),
                int(lead.get("intent_score") or 0),
                lead.get("pain_summary") or "",
                lead.get("why_pay_or_try") or "",
                lead.get("matched_asset") or "none",
                lead.get("matched_asset_url") or "",
                lead.get("outreach_draft") or "",
                contacts_json,
                risk_flags_json,
                lead.get("status") if lead.get("status") in VALID_STATUSES else "NEW",
                lead.get("note") or "",
                lead.get("created_at") or ts,
                ts,
            ),
        )
        self._conn.commit()
        return True

    def update_lead_status(
        self,
        lead_id: str,
        *,
        status: str,
        note: str | None = None,
        outreach_draft: str | None = None,
    ) -> dict[str, Any] | None:
        st = str(status or "").strip().upper()
        if st not in VALID_STATUSES:
            raise ValueError(f"invalid status: {status}")
        row = self._conn.execute(
            "SELECT lead_id, note, outreach_draft FROM leads WHERE lead_id = ?",
            (lead_id,),
        ).fetchone()
        if not row:
            return None
        new_note = row[1] if note is None else str(note)[:500]
        new_draft = row[2] if outreach_draft is None else str(outreach_draft)[:2500]
        ts = now_iso()
        self._conn.execute(
            "UPDATE leads SET status = ?, note = ?, outreach_draft = ?, updated_at = ? WHERE lead_id = ?",
            (st, new_note, new_draft, ts, lead_id),
        )
        self._conn.commit()
        return self.get_lead(lead_id)

    def update_lead_contacts(self, lead_id: str, contacts: list[dict[str, str]], risk_flags: list[str] | None = None) -> None:
        if risk_flags is None:
            self._conn.execute(
                "UPDATE leads SET contacts_json = ?, updated_at = ? WHERE lead_id = ?",
                (json.dumps(contacts or [], ensure_ascii=False), now_iso(), lead_id),
            )
        else:
            self._conn.execute(
                "UPDATE leads SET contacts_json = ?, risk_flags_json = ?, updated_at = ? WHERE lead_id = ?",
                (
                    json.dumps(contacts or [], ensure_ascii=False),
                    json.dumps(risk_flags, ensure_ascii=False),
                    now_iso(),
                    lead_id,
                ),
            )
        self._conn.commit()

    def get_lead(self, lead_id: str) -> dict[str, Any] | None:
        self._conn.row_factory = sqlite3.Row
        row = self._conn.execute("SELECT * FROM leads WHERE lead_id = ?", (lead_id,)).fetchone()
        self._conn.row_factory = None
        if not row:
            return None
        d = dict(row)
        try:
            d["contacts"] = json.loads(d.pop("contacts_json", "[]") or "[]")
        except Exception:
            d["contacts"] = []
        try:
            d["risk_flags"] = json.loads(d.pop("risk_flags_json", "[]") or "[]")
        except Exception:
            d["risk_flags"] = []
        return d

    def record_run(self, run: dict[str, Any]) -> None:
        self._conn.execute(
            """
            INSERT OR REPLACE INTO scan_runs(
                run_id, ran_at, runner, raw_fetched, rule_passed, llm_evaluated,
                new_qualified, est_cost_cny, datax_spent_usd, sources_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run["run_id"],
                run["ran_at"],
                run.get("runner") or "local",
                int(run.get("raw_fetched") or 0),
                int(run.get("rule_passed") or 0),
                int(run.get("llm_evaluated") or 0),
                int(run.get("new_qualified") or 0),
                round(float(run.get("est_cost_cny") or 0.0), 6),
                round(float(run.get("datax_spent_usd") or 0.0), 6),
                json.dumps(run.get("sources") or {}, ensure_ascii=False),
            ),
        )
        self._conn.commit()

    def today_spent_cny(self) -> float:
        today = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).strftime("%Y-%m-%d")
        row = self._conn.execute(
            "SELECT COALESCE(SUM(est_cost_cny), 0.0) FROM scan_runs WHERE ran_at LIKE ?",
            (f"{today}%",),
        ).fetchone()
        return float(row[0] or 0.0)

    def today_datax_spent_usd(self) -> float:
        today = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).strftime("%Y-%m-%d")
        row = self._conn.execute(
            "SELECT COALESCE(SUM(datax_spent_usd), 0.0) FROM scan_runs WHERE ran_at LIKE ?",
            (f"{today}%",),
        ).fetchone()
        return float(row[0] or 0.0)

    def merge_from_json(self, external_json_path: str | Path) -> int:
        """Import leads & preserve higher-priority human statuses from an existing leads.json."""
        p = Path(external_json_path)
        if not p.is_file():
            return 0
        try:
            doc = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return 0
        merged = 0
        for item in doc.get("items") or []:
            sid = str(item.get("signal_id") or "")
            lid = str(item.get("lead_id") or "")
            if not sid or not lid:
                continue
            ext_st = str(item.get("status") or "NEW").upper()
            if ext_st not in VALID_STATUSES:
                ext_st = "NEW"
            cur = self._conn.execute(
                "SELECT status, note, outreach_draft, updated_at FROM leads WHERE signal_id = ?",
                (sid,),
            ).fetchone()
            if not cur:
                self.upsert_lead(item)
                self.mark_seen(
                    signal_id=sid,
                    track=str(item.get("track") or ""),
                    source=str(item.get("source") or ""),
                    url=str(item.get("url") or ""),
                    rule_score=int(item.get("rule_score") or 0),
                    qualified=True,
                )
                merged += 1
            else:
                cur_st, cur_note, cur_draft, cur_upd = cur
                if STATUS_RANK.get(ext_st, 0) > STATUS_RANK.get(cur_st, 0) or (
                    ext_st != cur_st and str(item.get("updated_at") or "") > str(cur_upd or "")
                ):
                    self._conn.execute(
                        "UPDATE leads SET status = ?, note = ?, outreach_draft = ?, updated_at = ? WHERE signal_id = ?",
                        (
                            ext_st,
                            str(item.get("note") or cur_note or ""),
                            str(item.get("outreach_draft") or cur_draft or ""),
                            str(item.get("updated_at") or now_iso()),
                            sid,
                        ),
                    )
                    merged += 1
        self._conn.commit()
        return merged

    def export_snapshot(self, limit: int = 120) -> dict[str, Any]:
        self._conn.row_factory = sqlite3.Row
        rows = self._conn.execute(
            """
            SELECT * FROM leads
            ORDER BY
              CASE status WHEN 'NEW' THEN 0 WHEN 'REPLIED' THEN 1 WHEN 'CONTACTED' THEN 2 WHEN 'WON' THEN 3 ELSE 4 END,
              intent_score DESC,
              created_at DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        runs = self._conn.execute(
            "SELECT * FROM scan_runs ORDER BY ran_at DESC LIMIT 10"
        ).fetchall()
        self._conn.row_factory = None

        items = []
        for r in rows:
            d = dict(r)
            try:
                d["contacts"] = json.loads(d.pop("contacts_json", "[]") or "[]")
            except Exception:
                d["contacts"] = []
            try:
                d["risk_flags"] = json.loads(d.pop("risk_flags_json", "[]") or "[]")
            except Exception:
                d["risk_flags"] = []
            items.append(d)
        counts = {s: 0 for s in VALID_STATUSES}
        by_track: dict[str, int] = {}
        for it in items:
            st = it.get("status") or "NEW"
            if st in counts:
                counts[st] += 1
            tr = it.get("track") or "unknown"
            by_track[tr] = by_track.get(tr, 0) + 1

        recent_runs = []
        for r in runs:
            d = dict(r)
            try:
                d["sources"] = json.loads(d.pop("sources_json", "{}") or "{}")
            except Exception:
                d["sources"] = {}
            recent_runs.append(d)

        snapshot = {
            "schema_version": 1,
            "updated_at": now_iso(),
            "today_spent_cny": round(self.today_spent_cny(), 4),
            "today_datax_spent_usd": round(self.today_datax_spent_usd(), 4),
            "summary": {
                "total": len(items),
                "new": counts["NEW"],
                "contacted": counts["CONTACTED"],
                "replied": counts["REPLIED"],
                "won": counts["WON"],
                "ignored": counts["IGNORED"],
                "by_track": by_track,
            },
            "last_run": recent_runs[0] if recent_runs else None,
            "recent_runs": recent_runs[:5],
            "items": items,
        }
        fd, tmp = tempfile.mkstemp(prefix=".leads_", suffix=".tmp", dir=str(self.data_dir))
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                json.dump(snapshot, f, ensure_ascii=False, indent=2)
            os.replace(tmp, str(self.json_path))
        except Exception:
            if os.path.exists(tmp):
                os.remove(tmp)
            raise
        return snapshot
