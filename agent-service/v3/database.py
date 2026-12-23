import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

DB_PATH = Path(__file__).resolve().parent.parent / "gtm_v3.db"
STAGES = ["NEW", "AUDITED", "OUTREACH", "REPLIED", "BOOKED", "WON", "LOST"]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


def init_db() -> None:
    with get_conn() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS leads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                company TEXT NOT NULL,
                domain TEXT DEFAULT '',
                website TEXT DEFAULT '',
                contact_name TEXT DEFAULT '',
                email TEXT DEFAULT '',
                phone TEXT DEFAULT '',
                role TEXT DEFAULT '',
                niche TEXT DEFAULT '',
                location TEXT DEFAULT '',
                score INTEGER DEFAULT 0,
                tier TEXT DEFAULT 'COLD',
                stage TEXT DEFAULT 'NEW',
                revenue_leak TEXT DEFAULT '',
                audit_json TEXT DEFAULT '{}',
                enrichment_json TEXT DEFAULT '{}',
                pdf_path TEXT DEFAULT '',
                audio_path TEXT DEFAULT '',
                video_path TEXT DEFAULT '',
                microsite_slug TEXT DEFAULT '',
                microsite_views INTEGER DEFAULT 0,
                last_viewed_at TEXT DEFAULT '',
                notes TEXT DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS sequences (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                lead_id INTEGER NOT NULL,
                step_number INTEGER NOT NULL,
                day_offset INTEGER DEFAULT 0,
                channel TEXT DEFAULT 'email',
                variant TEXT DEFAULT 'A',
                subject TEXT DEFAULT '',
                body TEXT NOT NULL,
                status TEXT DEFAULT 'DRAFT',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY (lead_id) REFERENCES leads(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                lead_id INTEGER,
                event_type TEXT NOT NULL,
                detail TEXT DEFAULT '',
                created_at TEXT NOT NULL,
                FOREIGN KEY (lead_id) REFERENCES leads(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS calls (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                lead_id INTEGER,
                company TEXT NOT NULL,
                phone TEXT DEFAULT '',
                mode TEXT DEFAULT 'demo',
                outcome TEXT DEFAULT '',
                summary TEXT DEFAULT '',
                transcript_json TEXT DEFAULT '[]',
                slack_status TEXT DEFAULT 'skipped',
                created_at TEXT NOT NULL,
                FOREIGN KEY (lead_id) REFERENCES leads(id) ON DELETE SET NULL
            );

            CREATE TABLE IF NOT EXISTS workspace_settings (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                agency_name TEXT DEFAULT 'Kova GTM',
                brand_color TEXT DEFAULT '#C85A2B',
                booking_url TEXT DEFAULT '',
                default_service TEXT DEFAULT 'Full-Stack Tech & AI Services (Web, Mobile, AI, SEO, Cloud)',
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS suppressions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT UNIQUE NOT NULL,
                reason TEXT DEFAULT 'UNSUBSCRIBE',
                created_at TEXT NOT NULL
            );
            """
        )
        # Safe migrations for existing gtm_v3.db
        cols = {r[1] for r in conn.execute("PRAGMA table_info(leads)").fetchall()}
        if "phone" not in cols:
            conn.execute("ALTER TABLE leads ADD COLUMN phone TEXT DEFAULT ''")
        if "microsite_slug" not in cols:
            conn.execute("ALTER TABLE leads ADD COLUMN microsite_slug TEXT DEFAULT ''")
        if "microsite_views" not in cols:
            conn.execute("ALTER TABLE leads ADD COLUMN microsite_views INTEGER DEFAULT 0")
        if "last_viewed_at" not in cols:
            conn.execute("ALTER TABLE leads ADD COLUMN last_viewed_at TEXT DEFAULT ''")

        seq_cols = {r[1] for r in conn.execute("PRAGMA table_info(sequences)").fetchall()}
        for sc_name, sc_def in [
            ("scheduled_at", "TEXT DEFAULT ''"),
            ("sent_at", "TEXT DEFAULT ''"),
            ("opened_count", "INTEGER DEFAULT 0"),
            ("clicked_count", "INTEGER DEFAULT 0"),
        ]:
            if sc_name not in seq_cols:
                conn.execute(f"ALTER TABLE sequences ADD COLUMN {sc_name} {sc_def}")


def _row_to_lead(row: sqlite3.Row) -> Dict[str, Any]:
    d = dict(row)
    for field in ("audit_json", "enrichment_json"):
        try:
            d[field.replace("_json", "")] = json.loads(d.pop(field) or "{}")
        except Exception:
            d[field.replace("_json", "")] = {}
    return d


def log_event(lead_id: Optional[int], event_type: str, detail: str = "") -> None:
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO events (lead_id, event_type, detail, created_at) VALUES (?, ?, ?, ?)",
            (lead_id, event_type, detail, _now()),
        )


def create_lead(data: Dict[str, Any]) -> Dict[str, Any]:
    now = _now()
    stage = data.get("stage", "NEW")
    if stage not in STAGES:
        stage = "NEW"
    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO leads (
                company, domain, website, contact_name, email, phone, role,
                niche, location, score, tier, stage, revenue_leak,
                audit_json, enrichment_json, notes, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                data.get("company", "Unknown Company"),
                data.get("domain", ""),
                data.get("website", ""),
                data.get("contact_name", ""),
                data.get("email", ""),
                data.get("phone", ""),
                data.get("role", ""),
                data.get("niche", ""),
                data.get("location", ""),
                int(data.get("score", 0)),
                data.get("tier", "COLD"),
                stage,
                data.get("revenue_leak", ""),
                json.dumps(data.get("audit", {})),
                json.dumps(data.get("enrichment", {})),
                data.get("notes", ""),
                now,
                now,
            ),
        )
        lead_id = cur.lastrowid
    log_event(lead_id, "LEAD_CREATED", f"Added {data.get('company', '')}")
    return get_lead(lead_id)


def get_lead(lead_id: int) -> Optional[Dict[str, Any]]:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM leads WHERE id = ?", (lead_id,)).fetchone()
        if not row:
            return None
        lead = _row_to_lead(row)
        seqs = conn.execute(
            "SELECT * FROM sequences WHERE lead_id = ? ORDER BY step_number ASC, variant ASC",
            (lead_id,),
        ).fetchall()
        lead["sequences"] = [dict(s) for s in seqs]
        evts = conn.execute(
            "SELECT * FROM events WHERE lead_id = ? ORDER BY id DESC LIMIT 20",
            (lead_id,),
        ).fetchall()
        lead["events"] = [dict(e) for e in evts]
        calls = conn.execute(
            "SELECT * FROM calls WHERE lead_id = ? ORDER BY id DESC LIMIT 20",
            (lead_id,),
        ).fetchall()
        lead["calls"] = []
        for c in calls:
            cd = dict(c)
            try:
                cd["transcript"] = json.loads(cd.pop("transcript_json") or "[]")
            except Exception:
                cd["transcript"] = []
            lead["calls"].append(cd)
        return lead


def find_lead_by_domain(domain: str) -> Optional[Dict[str, Any]]:
    if not domain:
        return None
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM leads WHERE lower(domain) = lower(?) LIMIT 1", (domain,)).fetchone()
        return _row_to_lead(row) if row else None


def ensure_microsite_slug(lead_id: int) -> str:
    import re as _re
    import secrets as _secrets
    lead = get_lead(lead_id)
    if not lead:
        return ""
    if lead.get("microsite_slug"):
        return lead["microsite_slug"]
    base = lead.get("domain") or lead.get("company") or "account"
    slug = _re.sub(r"[^a-z0-9]+", "-", base.lower()).strip("-")[:32] or "account"
    token = _secrets.token_hex(5)  # 10-char unguessable cryptographic token
    slug = f"{slug}-{token}"
    update_lead(lead_id, {"microsite_slug": slug})
    return slug


def get_lead_by_slug(slug: str) -> Optional[Dict[str, Any]]:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM leads WHERE microsite_slug = ? LIMIT 1", (slug,)).fetchone()
        if not row:
            return None
        lead_id = row["id"]
    return get_lead(lead_id)


def record_microsite_view(lead_id: int) -> int:
    now = _now()
    with get_conn() as conn:
        conn.execute(
            "UPDATE leads SET microsite_views = COALESCE(microsite_views, 0) + 1, last_viewed_at = ?, updated_at = ? WHERE id = ?",
            (now, now, lead_id),
        )
        views = conn.execute("SELECT microsite_views FROM leads WHERE id = ?", (lead_id,)).fetchone()[0]
    log_event(lead_id, "MICROSITE_VIEWED", f"Prospect opened personalized microsite (View #{views})")
    return int(views)


def save_call(data: Dict[str, Any]) -> Dict[str, Any]:
    now = _now()
    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO calls (lead_id, company, phone, mode, outcome, summary, transcript_json, slack_status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                data.get("lead_id"),
                data.get("company", "Unknown"),
                data.get("phone", ""),
                data.get("mode", "demo"),
                data.get("outcome", ""),
                data.get("summary", ""),
                json.dumps(data.get("transcript", [])),
                data.get("slack_status", "skipped"),
                now,
            ),
        )
        cid = cur.lastrowid
        row = conn.execute("SELECT * FROM calls WHERE id = ?", (cid,)).fetchone()
    d = dict(row)
    d["transcript"] = json.loads(d.pop("transcript_json") or "[]")
    if data.get("lead_id"):
        log_event(data["lead_id"], "AI_CALL_COMPLETED", f"{data.get('outcome','')} ({data.get('mode','demo')})")
    return d


def list_calls(limit: int = 30) -> List[Dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM calls ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["transcript"] = json.loads(d.pop("transcript_json") or "[]")
        except Exception:
            d["transcript"] = []
        out.append(d)
    return out


def list_leads(stage: Optional[str] = None, search: Optional[str] = None) -> List[Dict[str, Any]]:
    query = "SELECT * FROM leads WHERE 1=1"
    params: List[Any] = []
    if stage and stage in STAGES:
        query += " AND stage = ?"
        params.append(stage)
    if search:
        like = f"%{search.strip()}%"
        query += " AND (company LIKE ? OR domain LIKE ? OR niche LIKE ? OR location LIKE ?)"
        params.extend([like, like, like, like])
    query += " ORDER BY updated_at DESC, id DESC"
    with get_conn() as conn:
        rows = conn.execute(query, params).fetchall()
        return [_row_to_lead(r) for r in rows]


def update_lead(lead_id: int, updates: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    allowed = {
        "company", "domain", "website", "contact_name", "email", "phone", "role",
        "niche", "location", "score", "tier", "stage", "revenue_leak",
        "pdf_path", "audio_path", "video_path", "microsite_slug",
        "microsite_views", "last_viewed_at", "notes",
    }
    fields: List[str] = []
    values: List[Any] = []
    for k, v in updates.items():
        if k == "audit":
            fields.append("audit_json = ?")
            values.append(json.dumps(v))
        elif k == "enrichment":
            fields.append("enrichment_json = ?")
            values.append(json.dumps(v))
        elif k in allowed:
            fields.append(f"{k} = ?")
            values.append(v)
    if not fields:
        return get_lead(lead_id)
    fields.append("updated_at = ?")
    values.append(_now())
    values.append(lead_id)
    with get_conn() as conn:
        conn.execute(f"UPDATE leads SET {', '.join(fields)} WHERE id = ?", values)
    if "stage" in updates:
        log_event(lead_id, "STAGE_CHANGED", f"Moved to {updates['stage']}")
    return get_lead(lead_id)


def delete_lead(lead_id: int) -> bool:
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM leads WHERE id = ?", (lead_id,))
        return cur.rowcount > 0


def save_sequences(lead_id: int, steps: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    now = _now()
    with get_conn() as conn:
        conn.execute("DELETE FROM sequences WHERE lead_id = ?", (lead_id,))
        for st in steps:
            conn.execute(
                """
                INSERT INTO sequences (
                    lead_id, step_number, day_offset, channel, variant,
                    subject, body, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    lead_id,
                    int(st.get("step_number", 1)),
                    int(st.get("day_offset", 0)),
                    st.get("channel", "email"),
                    st.get("variant", "A"),
                    st.get("subject", ""),
                    st.get("body", ""),
                    st.get("status", "DRAFT"),
                    now,
                    now,
                ),
            )
        rows = conn.execute(
            "SELECT * FROM sequences WHERE lead_id = ? ORDER BY step_number ASC, variant ASC",
            (lead_id,),
        ).fetchall()
    log_event(lead_id, "SEQUENCE_GENERATED", f"Created {len(steps)} outreach touches")
    return [dict(r) for r in rows]


def update_sequence_status(seq_id: int, status: str) -> Optional[Dict[str, Any]]:
    with get_conn() as conn:
        conn.execute(
            "UPDATE sequences SET status = ?, updated_at = ? WHERE id = ?",
            (status, _now(), seq_id),
        )
        row = conn.execute("SELECT * FROM sequences WHERE id = ?", (seq_id,)).fetchone()
        if not row:
            return None
        d = dict(row)
    log_event(d["lead_id"], "SEQUENCE_STATUS", f"Step {d['step_number']} ({d['variant']}) -> {status}")
    return d


def get_sequence(seq_id: int) -> Optional[Dict[str, Any]]:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM sequences WHERE id = ?", (seq_id,)).fetchone()
        return dict(row) if row else None


def cancel_pending_sequences(lead_id: int) -> int:
    with get_conn() as conn:
        cur = conn.execute(
            "UPDATE sequences SET status = 'CANCELLED', updated_at = ? WHERE lead_id = ? AND status IN ('DRAFT', 'SCHEDULED')",
            (_now(), lead_id),
        )
        return cur.rowcount


def get_workspace_settings(include_secrets: bool = False) -> Dict[str, Any]:
    with get_conn() as conn:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(workspace_settings)").fetchall()}
        migrations = [
            ("sender_name", "TEXT DEFAULT 'Kova GTM'"),
            ("from_email", "TEXT DEFAULT ''"),
            ("reply_to_email", "TEXT DEFAULT ''"),
            ("email_provider", "TEXT DEFAULT 'auto'"),
            ("smtp_host", "TEXT DEFAULT ''"),
            ("smtp_port", "INTEGER DEFAULT 587"),
            ("smtp_user", "TEXT DEFAULT ''"),
            ("smtp_pass", "TEXT DEFAULT ''"),
            ("daily_send_cap", "INTEGER DEFAULT 40"),
            ("admin_passcode", "TEXT DEFAULT ''"),
        ]
        for col_name, col_def in migrations:
            if col_name not in cols:
                conn.execute(f"ALTER TABLE workspace_settings ADD COLUMN {col_name} {col_def}")
        row = conn.execute("SELECT * FROM workspace_settings WHERE id = 1").fetchone()
        if not row:
            now = _now()
            conn.execute(
                "INSERT OR IGNORE INTO workspace_settings (id, agency_name, brand_color, booking_url, default_service, updated_at) VALUES (1, 'Kova GTM', '#C85A2B', '', 'Full-Stack Tech & AI Services (Web, Mobile, AI, SEO, Cloud)', ?)",
                (now,),
            )
            row = conn.execute("SELECT * FROM workspace_settings WHERE id = 1").fetchone()
    d = dict(row)
    d["has_smtp_pass"] = bool((d.get("smtp_pass") or "").strip())
    d["has_admin_passcode"] = bool((d.get("admin_passcode") or "").strip())
    if not include_secrets:
        d["smtp_pass"] = ""
        d["admin_passcode"] = ""
    return d


def update_workspace_settings(updates: Dict[str, Any]) -> Dict[str, Any]:
    cur = get_workspace_settings(include_secrets=True)
    agency = (updates.get("agency_name") or cur["agency_name"]).strip()[:50] or "Kova GTM"
    color = (updates.get("brand_color") or cur["brand_color"]).strip()[:16] or "#C85A2B"
    booking = (updates.get("booking_url") if updates.get("booking_url") is not None else cur["booking_url"]).strip()[:240]
    service = (updates.get("default_service") or cur["default_service"]).strip()[:120]
    sender_name = (updates.get("sender_name") if updates.get("sender_name") is not None else cur.get("sender_name", agency)).strip()[:60] or agency
    from_email = (updates.get("from_email") if updates.get("from_email") is not None else cur.get("from_email", "")).strip()[:140]
    reply_to = (updates.get("reply_to_email") if updates.get("reply_to_email") is not None else cur.get("reply_to_email", "")).strip()[:140]
    provider = (updates.get("email_provider") or cur.get("email_provider") or "auto").strip().lower()
    if provider not in ("auto", "resend", "smtp"):
        provider = "auto"
    smtp_host = (updates.get("smtp_host") if updates.get("smtp_host") is not None else cur.get("smtp_host", "")).strip()[:120]
    smtp_port = int(updates.get("smtp_port") or cur.get("smtp_port") or 587)
    smtp_user = (updates.get("smtp_user") if updates.get("smtp_user") is not None else cur.get("smtp_user", "")).strip()[:140]
    new_pass = updates.get("smtp_pass")
    smtp_pass = new_pass.strip()[:140] if (isinstance(new_pass, str) and new_pass.strip()) else (cur.get("smtp_pass") or "")
    daily_cap = max(1, min(1000, int(updates.get("daily_send_cap") or cur.get("daily_send_cap") or 40)))
    if "admin_passcode" in updates and updates["admin_passcode"] is not None:
        raw_pin = str(updates["admin_passcode"]).strip()
        admin_pin = "" if raw_pin == "__CLEAR__" else (raw_pin[:80] if raw_pin else (cur.get("admin_passcode") or ""))
    else:
        admin_pin = cur.get("admin_passcode") or ""

    with get_conn() as conn:
        conn.execute(
            """
            UPDATE workspace_settings SET
                agency_name=?, brand_color=?, booking_url=?, default_service=?,
                sender_name=?, from_email=?, reply_to_email=?, email_provider=?,
                smtp_host=?, smtp_port=?, smtp_user=?, smtp_pass=?,
                daily_send_cap=?, admin_passcode=?, updated_at=?
            WHERE id = 1
            """,
            (agency, color, booking, service, sender_name, from_email, reply_to, provider, smtp_host, smtp_port, smtp_user, smtp_pass, daily_cap, admin_pin, _now()),
        )
    return get_workspace_settings(include_secrets=False)


def find_lead_by_email(email: str) -> Optional[Dict[str, Any]]:
    e = (email or "").strip().lower()
    if not e or "@" not in e:
        return None
    dom = e.split("@", 1)[1]
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM leads WHERE LOWER(email) = ? LIMIT 1", (e,)).fetchone()
        if not row and dom not in ("gmail.com", "yahoo.com", "outlook.com", "hotmail.com", "icloud.com"):
            row = conn.execute("SELECT * FROM leads WHERE LOWER(domain) = ? LIMIT 1", (dom,)).fetchone()
    return _row_to_lead(row) if row else None


def add_suppression(email: str, reason: str = "UNSUBSCRIBE") -> Dict[str, Any]:
    e = (email or "").strip().lower()
    if not e or "@" not in e:
        return {}
    now = _now()
    with get_conn() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO suppressions (email, reason, created_at) VALUES (?, ?, ?)",
            (e, reason[:80], now),
        )
        lead_rows = conn.execute("SELECT id FROM leads WHERE LOWER(email) = ?", (e,)).fetchall()
        for lr in lead_rows:
            conn.execute(
                "UPDATE sequences SET status = 'CANCELLED', updated_at = ? WHERE lead_id = ? AND status IN ('DRAFT', 'SCHEDULED')",
                (now, lr["id"]),
            )
            conn.execute("UPDATE leads SET stage = 'LOST', updated_at = ? WHERE id = ?", (now, lr["id"]))
        row = conn.execute("SELECT * FROM suppressions WHERE email = ?", (e,)).fetchone()
    return dict(row) if row else {}


def is_suppressed(email: str) -> bool:
    e = (email or "").strip().lower()
    if not e:
        return False
    with get_conn() as conn:
        row = conn.execute("SELECT 1 FROM suppressions WHERE email = ? LIMIT 1", (e,)).fetchone()
    return row is not None


def list_suppressions() -> List[Dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM suppressions ORDER BY id DESC").fetchall()
    return [dict(r) for r in rows]


def schedule_lead_campaign(lead_id: int, variant: str = "A") -> List[Dict[str, Any]]:
    """Schedule a lead's multi-step email drip sequence (Day 0, Day 3, Day 7) for automated delivery."""
    base = datetime.now(timezone.utc)
    now_iso = base.isoformat()
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM sequences WHERE lead_id = ? AND channel = 'email' ORDER BY step_number ASC",
            (lead_id,),
        ).fetchall()
        for r in rows:
            if r["status"] in ("SENT", "REPLIED", "CANCELLED"):
                continue
            # For Step 1 (A/B), schedule only the chosen variant so prospect never gets duplicate Step 1!
            if int(r["step_number"]) == 1 and r["variant"] != variant:
                continue
            due = (base + timedelta(days=int(r["day_offset"] or 0))).isoformat()
            conn.execute(
                "UPDATE sequences SET status = 'SCHEDULED', scheduled_at = ?, updated_at = ? WHERE id = ?",
                (due, now_iso, r["id"]),
            )
        updated = conn.execute(
            "SELECT * FROM sequences WHERE lead_id = ? ORDER BY step_number ASC, variant ASC",
            (lead_id,),
        ).fetchall()
    log_event(lead_id, "CAMPAIGN_SCHEDULED", f"Drip campaign scheduled (Variant {variant})")
    return [dict(r) for r in updated]


def get_due_scheduled_sequences(daily_cap: int = 40) -> Dict[str, Any]:
    """Fetch due SCHEDULED email touches while enforcing the daily warmup sending cap."""
    now = datetime.now(timezone.utc)
    today_prefix = now.strftime("%Y-%m-%d")
    now_iso = now.isoformat()
    with get_conn() as conn:
        sent_today = conn.execute(
            "SELECT COUNT(*) FROM sequences WHERE status IN ('SENT','REPLIED') AND sent_at LIKE ?",
            (f"{today_prefix}%",),
        ).fetchone()[0]
        remaining = max(0, int(daily_cap) - int(sent_today))
        if remaining <= 0:
            return {"sent_today": sent_today, "remaining_cap": 0, "due": []}
        rows = conn.execute(
            """
            SELECT s.*, l.email AS lead_email, l.company AS lead_company, l.microsite_slug
            FROM sequences s
            JOIN leads l ON s.lead_id = l.id
            WHERE s.status = 'SCHEDULED' AND s.channel = 'email'
              AND (s.scheduled_at = '' OR s.scheduled_at <= ?)
            ORDER BY s.scheduled_at ASC, s.id ASC
            LIMIT ?
            """,
            (now_iso, remaining),
        ).fetchall()
    return {"sent_today": sent_today, "remaining_cap": remaining, "due": [dict(r) for r in rows]}


def mark_sequence_sent(seq_id: int) -> Optional[Dict[str, Any]]:
    now = _now()
    with get_conn() as conn:
        conn.execute(
            "UPDATE sequences SET status = 'SENT', sent_at = ?, updated_at = ? WHERE id = ?",
            (now, now, seq_id),
        )
        row = conn.execute("SELECT * FROM sequences WHERE id = ?", (seq_id,)).fetchone()
    return dict(row) if row else None


def record_sequence_open(seq_id: int) -> None:
    with get_conn() as conn:
        row = conn.execute("SELECT lead_id, step_number FROM sequences WHERE id = ?", (seq_id,)).fetchone()
        if not row:
            return
        conn.execute(
            "UPDATE sequences SET opened_count = COALESCE(opened_count, 0) + 1, updated_at = ? WHERE id = ?",
            (_now(), seq_id),
        )
    log_event(row["lead_id"], "EMAIL_OPENED", f"Prospect opened Email Step {row['step_number']} (#{seq_id})")


def record_sequence_click(seq_id: int) -> None:
    with get_conn() as conn:
        row = conn.execute("SELECT lead_id, step_number FROM sequences WHERE id = ?", (seq_id,)).fetchone()
        if not row:
            return
        conn.execute(
            "UPDATE sequences SET clicked_count = COALESCE(clicked_count, 0) + 1, updated_at = ? WHERE id = ?",
            (_now(), seq_id),
        )
    log_event(row["lead_id"], "EMAIL_CLICKED", f"Prospect clicked audit link in Step {row['step_number']} (#{seq_id})")


def export_workspace_snapshot() -> Dict[str, Any]:
    with get_conn() as conn:
        leads = [dict(r) for r in conn.execute("SELECT * FROM leads ORDER BY id ASC").fetchall()]
        sequences = [dict(r) for r in conn.execute("SELECT * FROM sequences ORDER BY id ASC").fetchall()]
        calls = [dict(r) for r in conn.execute("SELECT * FROM calls ORDER BY id ASC").fetchall()]
        suppressions = [dict(r) for r in conn.execute("SELECT * FROM suppressions ORDER BY id ASC").fetchall()]
    settings = get_workspace_settings(include_secrets=False)
    return {
        "version": "kova-gtm-v3.5",
        "exported_at": _now(),
        "settings": settings,
        "leads": leads,
        "sequences": sequences,
        "calls": calls,
        "suppressions": suppressions,
    }


def import_workspace_snapshot(snapshot: Dict[str, Any]) -> Dict[str, Any]:
    leads_in = snapshot.get("leads") or []
    seqs_in = snapshot.get("sequences") or []
    supps_in = snapshot.get("suppressions") or []
    id_map: Dict[int, int] = {}
    now = _now()
    with get_conn() as conn:
        for l in leads_in:
            dom = (l.get("domain") or "").strip().lower()
            existing = conn.execute("SELECT id FROM leads WHERE domain != '' AND LOWER(domain) = ? LIMIT 1", (dom,)).fetchone() if dom else None
            if existing:
                id_map[int(l.get("id", 0))] = int(existing["id"])
                continue
            cur = conn.execute(
                """
                INSERT INTO leads (
                    company, domain, website, contact_name, email, phone, role, niche, location,
                    score, tier, stage, revenue_leak, audit_json, enrichment_json,
                    pdf_path, audio_path, video_path, microsite_slug, microsite_views,
                    last_viewed_at, notes, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    l.get("company", "Account"), l.get("domain", ""), l.get("website", ""),
                    l.get("contact_name", ""), l.get("email", ""), l.get("phone", ""), l.get("role", ""),
                    l.get("niche", ""), l.get("location", ""), int(l.get("score") or 0),
                    l.get("tier", "COLD"), l.get("stage", "NEW"), l.get("revenue_leak", ""),
                    l.get("audit_json") if isinstance(l.get("audit_json"), str) else json.dumps(l.get("audit") or {}),
                    l.get("enrichment_json") if isinstance(l.get("enrichment_json"), str) else json.dumps(l.get("enrichment") or {}),
                    l.get("pdf_path", ""), l.get("audio_path", ""), l.get("video_path", ""),
                    l.get("microsite_slug", ""), int(l.get("microsite_views") or 0),
                    l.get("last_viewed_at", ""), l.get("notes", ""), l.get("created_at") or now, now,
                ),
            )
            id_map[int(l.get("id", 0))] = cur.lastrowid

        restored_seqs = 0
        for s in seqs_in:
            new_lid = id_map.get(int(s.get("lead_id", -1)))
            if not new_lid:
                continue
            conn.execute(
                """
                INSERT INTO sequences (
                    lead_id, step_number, day_offset, channel, variant, subject, body, status,
                    scheduled_at, sent_at, opened_count, clicked_count, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    new_lid, int(s.get("step_number", 1)), int(s.get("day_offset", 0)),
                    s.get("channel", "email"), s.get("variant", "A"), s.get("subject", ""),
                    s.get("body", ""), s.get("status", "DRAFT"), s.get("scheduled_at", ""),
                    s.get("sent_at", ""), int(s.get("opened_count") or 0), int(s.get("clicked_count") or 0),
                    s.get("created_at") or now, now,
                ),
            )
            restored_seqs += 1

        for sp in supps_in:
            if sp.get("email"):
                conn.execute(
                    "INSERT OR IGNORE INTO suppressions (email, reason, created_at) VALUES (?, ?, ?)",
                    (sp["email"].strip().lower(), sp.get("reason", "UNSUBSCRIBE"), sp.get("created_at") or now),
                )
    if isinstance(snapshot.get("settings"), dict):
        update_workspace_settings(snapshot["settings"])
    return {"restored_leads": len(id_map), "restored_sequences": restored_seqs, "restored_suppressions": len(supps_in)}


def get_analytics() -> Dict[str, Any]:
    with get_conn() as conn:
        total = conn.execute("SELECT COUNT(*) FROM leads").fetchone()[0]
        hot = conn.execute("SELECT COUNT(*) FROM leads WHERE tier = 'HOT'").fetchone()[0]
        warm = conn.execute("SELECT COUNT(*) FROM leads WHERE tier = 'WARM'").fetchone()[0]
        avg_score = conn.execute("SELECT COALESCE(AVG(score), 0) FROM leads").fetchone()[0]
        by_stage = {
            r[0]: r[1]
            for r in conn.execute("SELECT stage, COUNT(*) FROM leads GROUP BY stage").fetchall()
        }
        seq_total = conn.execute("SELECT COUNT(*) FROM sequences").fetchone()[0]
        calls_total = conn.execute("SELECT COUNT(*) FROM calls").fetchone()[0]
        booked_total = conn.execute("SELECT COUNT(*) FROM leads WHERE stage IN ('BOOKED','WON')").fetchone()[0]
        seq_sent = conn.execute("SELECT COUNT(*) FROM sequences WHERE status IN ('SENT','REPLIED')").fetchone()[0]
        seq_replied = conn.execute("SELECT COUNT(*) FROM sequences WHERE status = 'REPLIED'").fetchone()[0]
        seq_scheduled = conn.execute("SELECT COUNT(*) FROM sequences WHERE status = 'SCHEDULED'").fetchone()[0]
        seq_opened = conn.execute("SELECT COUNT(*) FROM sequences WHERE COALESCE(opened_count, 0) > 0").fetchone()[0]
        seq_clicked = conn.execute("SELECT COUNT(*) FROM sequences WHERE COALESCE(clicked_count, 0) > 0").fetchone()[0]
        suppressed_total = conn.execute("SELECT COUNT(*) FROM suppressions").fetchone()[0]
        ab_stats = {}
        for var in ("A", "B"):
            v_sent = conn.execute(
                "SELECT COUNT(*) FROM sequences WHERE variant = ? AND status IN ('SENT','REPLIED')", (var,)
            ).fetchone()[0]
            v_rep = conn.execute(
                "SELECT COUNT(*) FROM sequences WHERE variant = ? AND status = 'REPLIED'", (var,)
            ).fetchone()[0]
            v_open = conn.execute(
                "SELECT COUNT(*) FROM sequences WHERE variant = ? AND COALESCE(opened_count, 0) > 0", (var,)
            ).fetchone()[0]
            ab_stats[var] = {
                "sent": v_sent,
                "opened": v_open,
                "replied": v_rep,
                "open_rate": round((v_open / v_sent * 100), 1) if v_sent else 0.0,
                "reply_rate": round((v_rep / v_sent * 100), 1) if v_sent else 0.0,
            }
        recent_events = [
            dict(r)
            for r in conn.execute(
                "SELECT e.*, l.company FROM events e LEFT JOIN leads l ON e.lead_id = l.id ORDER BY e.id DESC LIMIT 15"
            ).fetchall()
        ]
    return {
        "total_leads": total,
        "hot_leads": hot,
        "warm_leads": warm,
        "avg_score": round(float(avg_score), 1),
        "by_stage": {s: by_stage.get(s, 0) for s in STAGES},
        "sequences_total": seq_total,
        "sequences_sent": seq_sent,
        "sequences_scheduled": seq_scheduled,
        "sequences_opened": seq_opened,
        "sequences_clicked": seq_clicked,
        "suppressed_total": suppressed_total,
        "calls_total": calls_total,
        "booked_total": booked_total,
        "open_rate": round((seq_opened / seq_sent * 100), 1) if seq_sent else 0.0,
        "click_rate": round((seq_clicked / seq_sent * 100), 1) if seq_sent else 0.0,
        "reply_rate": round((seq_replied / seq_sent * 100), 1) if seq_sent else 0.0,
        "ab_stats": ab_stats,
        "recent_events": recent_events,
    }
