import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import auditor
import main
from v3 import database as db
from v3 import enricher
from v3 import router as v3_router


@pytest.fixture()
def client(tmp_path, monkeypatch):
    # Isolate SQLite DB and media output per test so production data is never touched
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test_gtm.db")
    monkeypatch.setattr(enricher, "AUDITS_DIR", tmp_path / "audits")
    v3_router._RATE_BUCKETS.clear()
    db.init_db()
    return TestClient(main.app)


def test_health_and_v3_ui(client):
    h = client.get("/health")
    assert h.status_code == 200
    assert h.json()["status"] == "ok"

    ui = client.get("/v3")
    assert ui.status_code == 200
    assert "Kova GTM" in ui.text


def test_company_name_cleanup():
    assert auditor._clean_company_name("Contact | Austin Dental", "austindental.com") == "Austin Dental"
    assert auditor._clean_company_name("Contact Us", "apex-solar.com") == "Apex Solar"
    assert auditor._clean_company_name("Home - Welcome", "bright_roofing.io") == "Bright Roofing"


def test_lead_crud_and_cryptographic_microsite_slug(client):
    r = client.post("/api/v3/leads", json={
        "company": "Apex Solar",
        "website": "https://apexsolar.com",
        "niche": "Solar",
        "location": "Austin, TX",
    })
    assert r.status_code == 200
    lead = r.json()
    slug = lead["microsite_slug"]
    assert slug.startswith("apexsolar-com-")
    # Verify 10-char hex token instead of sequential numeric ID
    token = slug.split("-")[-1]
    assert re.fullmatch(r"[0-9a-f]{10}", token), f"Expected 10-char hex token, got {slug}"

    # Delete works
    d = client.delete(f"/api/v3/leads/{lead['id']}")
    assert d.status_code == 200
    assert client.get(f"/api/v3/leads/{lead['id']}").status_code == 404


def test_demo_call_honesty_does_not_fake_booked_stage(client):
    lead = client.post("/api/v3/leads", json={"company": "Honest Dental", "website": "https://honestdental.com"}).json()
    assert lead["stage"] == "NEW"

    c = client.post(f"/api/v3/leads/{lead['id']}/call", json={"mode": "demo"})
    assert c.status_code == 200
    call = c.json()
    assert call["outcome"] == "SIMULATED_DEMO_CALL"
    assert len(call["transcript"]) >= 4

    # Stage must NOT be artificially promoted to BOOKED by a simulated demo call
    refreshed = client.get(f"/api/v3/leads/{lead['id']}").json()
    assert refreshed["stage"] == "NEW"

    ana = client.get("/api/v3/analytics").json()
    assert ana["booked_total"] == 0


def test_microsite_preview_does_not_inflate_views(client):
    lead = client.post("/api/v3/leads", json={"company": "Preview Test Co", "website": "https://previewtest.com"}).json()
    slug = lead["microsite_slug"]

    # Owner preview should NOT increment views
    p1 = client.get(f"/api/v3/microsite/{slug}?preview=1")
    assert p1.status_code == 200
    assert p1.json()["microsite_views"] == 0
    assert p1.json()["is_preview"] is True

    # Real prospect visit SHOULD increment views
    v1 = client.get(f"/api/v3/microsite/{slug}")
    assert v1.status_code == 200
    assert v1.json()["microsite_views"] == 1

    # Walkthrough booking click moves lead to BOOKED
    b = client.post(f"/api/v3/microsite/{slug}/book")
    assert b.status_code == 200
    assert client.get(f"/api/v3/leads/{lead['id']}").json()["stage"] == "BOOKED"


def test_public_microsite_chat_rate_limit(client, monkeypatch):
    async def fake_reply(lead, msg, history):
        return "Mock AI receptionist reply."

    monkeypatch.setattr(v3_router, "chat_with_prospect_receptionist", fake_reply)
    lead = client.post("/api/v3/leads", json={"company": "Rate Limit Co", "website": "https://ratelimit.com"}).json()
    slug = lead["microsite_slug"]

    for _ in range(12):
        res = client.post(f"/api/v3/microsite/{slug}/chat", json={"message": "Hello"})
        assert res.status_code == 200

    # 13th request within 60s must be blocked with 429
    blocked = client.post(f"/api/v3/microsite/{slug}/chat", json={"message": "Spam"})
    assert blocked.status_code == 429
    assert "Retry-After" in blocked.headers


def test_pdf_generation_and_exports(client, tmp_path):
    lead = client.post("/api/v3/leads", json={"company": "PDF Test Co", "website": "https://pdftest.com"}).json()
    url = enricher.generate_audit_pdf(lead, {
        "domain": "pdftest.com",
        "url": "https://pdftest.com",
        "opportunity_score": 84,
        "tier": "HOT",
        "revenue_leak": "$6,000 - $15,000 / mo",
        "ttfb_ms": 320,
        "tech_stack": ["Next.js / React"],
        "ad_pixels": ["Meta Pixel"],
        "socials": {"linkedin": "https://linkedin.com/company/pdftest"},
        "missing_socials": ["instagram", "tiktok"],
        "reviews_found": [],
        "gaps": ["No 24/7 AI Chat widget detected"],
    })
    assert url.endswith(".pdf")
    pdf_file = tmp_path / "audits" / Path(url).name
    assert pdf_file.exists() and pdf_file.read_bytes().startswith(b"%PDF-")

    assert client.get("/api/v3/export?format=csv").status_code == 200
    assert client.get("/api/v3/export?format=json").status_code == 200


def test_send_sequence_email_and_unconfigured_guard(client, monkeypatch):
    lead = client.post("/api/v3/leads", json={"company": "Mailer Co", "website": "https://mailer.co", "email": "owner@mailer.co"}).json()
    seqs = db.save_sequences(lead["id"], [
        {"step_number": 1, "day_offset": 0, "channel": "email", "variant": "A", "subject": "Quick audit", "body": "Hi there", "status": "DRAFT"},
        {"step_number": 2, "day_offset": 3, "channel": "email", "variant": "A", "subject": "Follow-up", "body": "Checking in", "status": "DRAFT"},
    ])
    seq_id = seqs[0]["id"]

    # Unconfigured env must fail honestly with 400
    monkeypatch.delenv("RESEND_API_KEY", raising=False)
    monkeypatch.delenv("SMTP_HOST", raising=False)
    st = client.get("/api/v3/mailer/status").json()
    assert st["configured"] is False
    fail = client.post(f"/api/v3/sequences/{seq_id}/send", json={})
    assert fail.status_code == 400

    # Mocked real send updates sequence -> SENT and lead -> OUTREACH
    async def fake_send(to_email, subject, body):
        assert to_email == "owner@mailer.co"
        assert "/p/" in body
        return {"sent": True, "provider": "resend", "message_id": "re_test_123"}

    monkeypatch.setattr(v3_router, "send_outreach_email", fake_send)
    ok = client.post(f"/api/v3/sequences/{seq_id}/send", json={})
    assert ok.status_code == 200
    assert ok.json()["message_id"] == "re_test_123"
    refreshed = client.get(f"/api/v3/leads/{lead['id']}").json()
    assert refreshed["stage"] == "OUTREACH"
    assert refreshed["sequences"][0]["status"] == "SENT"


def test_ai_reply_classifier_unsubscribe_cancels_pending_touches(client, monkeypatch):
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    lead = client.post("/api/v3/leads", json={"company": "OptOut Co", "website": "https://optout.co"}).json()
    db.save_sequences(lead["id"], [
        {"step_number": 1, "day_offset": 0, "channel": "email", "variant": "A", "subject": "Hi", "body": "Hello", "status": "SENT"},
        {"step_number": 2, "day_offset": 3, "channel": "email", "variant": "A", "subject": "Bump", "body": "Checking in", "status": "DRAFT"},
    ])

    res = client.post(f"/api/v3/leads/{lead['id']}/classify-reply", json={"reply_text": "Please unsubscribe and remove me from your list."})
    assert res.status_code == 200
    data = res.json()
    assert data["category"] == "UNSUBSCRIBE"
    assert data["cancelled_touches"] == 1
    assert data["lead"]["stage"] == "LOST"
    statuses = [s["status"] for s in data["lead"]["sequences"]]
    assert statuses == ["SENT", "CANCELLED"]


def test_telemetry_and_writer_critic_refiner_loop(client, monkeypatch):
    from v3 import outreach, telemetry

    telemetry.record_llm_trace("writer_agent_draft", "openai/gpt-oss-120b", latency_ms=420, prompt_tokens=300, completion_tokens=200)
    telemetry.record_llm_trace("critic_quality_score", "openai/gpt-oss-120b", latency_ms=0, quality_score=8.8)

    t = client.get("/api/v3/telemetry").json()
    assert t["total_calls"] == 2
    assert t["total_tokens"] == 500
    assert t["avg_quality_score"] == 8.8
    assert t["total_cost_usd"] > 0

    # Verify Writer -> Critic (<8.0) triggers automatic Refiner pass
    scores = iter([
        {"score": 6.5, "verdict": "REVISE", "criteria": {}, "critiques": ["Shorten intro"]},
        {"score": 8.9, "verdict": "PASS", "criteria": {}, "critiques": ["Crisp and personalized"]},
    ])

    async def fake_critique(lead, steps):
        return next(scores)

    async def fake_groq(sys_p, user_p, temperature=0.5, operation="llm", lead_id=None):
        import json as _json
        return _json.dumps(outreach._fallback_sequence(lead_dict, {})), {}

    lead_dict = client.post("/api/v3/leads", json={"company": "Critic Test Co", "website": "https://critictest.com"}).json()
    monkeypatch.setattr(outreach, "critique_sequence", fake_critique)
    monkeypatch.setattr(outreach, "_call_groq", fake_groq)

    seq_res = client.post(f"/api/v3/leads/{lead_dict['id']}/sequence")
    assert seq_res.status_code == 200
    report = seq_res.json()["critic_report"]
    assert report["initial_score"] == 6.5
    assert report["final_score"] == 8.9
    assert report["revised"] is True


def test_white_label_settings_and_seed_demo(client):
    up = client.put("/api/v3/settings", json={
        "agency_name": "Nova Growth AI",
        "brand_color": "#2563EB",
        "booking_url": "https://cal.com/novagrowth/15min",
    })
    assert up.status_code == 200
    assert up.json()["agency_name"] == "Nova Growth AI"
    assert up.json()["brand_color"] == "#2563EB"

    seed = client.post("/api/v3/seed-demo")
    assert seed.status_code == 200
    assert seed.json()["seeded"] == 3
    slug = seed.json()["leads"][0]["microsite_slug"]
    ms = client.get(f"/api/v3/microsite/{slug}?preview=1").json()
    assert ms["workspace_settings"]["agency_name"] == "Nova Growth AI"


def test_discover_leads_scales_up_to_1000(client, monkeypatch):
    import asyncio
    captured = {}

    async def fake_search(query, max_results=10):
        captured.setdefault("queries", []).append(query)
        idx = len(captured["queries"])
        return [
            {"url": f"https://clinic-{idx}-{j}.example.com", "title": f"Clinic {idx}-{j}", "content": "Test"}
            for j in range(max_results)
        ]

    monkeypatch.setattr(auditor, "_tavily_search", fake_search)
    res = asyncio.run(auditor.discover_leads("Dental Clinics", "Austin, TX", limit=1000))
    assert res["requested_limit"] == 1000
    assert res["count"] > 100
    assert len(captured["queries"]) > 10

    # FastAPI query param rejects > 1000
    bad = client.get("/api/v3/stream-discover?niche=Dental&location=Austin&limit=1001")
    assert bad.status_code == 422


def test_dead_or_broken_website_never_marked_hot():
    import asyncio
    from v3 import enricher

    # Unreachable / non-existent domain must NEVER be scored HOT
    res = asyncio.run(enricher.deep_enrich_website("https://this-domain-does-not-exist-99999.invalid", "Dead Biz"))
    assert res["tier"] == "DISQUALIFIED"
    assert res["opportunity_score"] <= 15
    assert res["activity_status"] == "DEAD_OR_UNREACHABLE"


def test_stale_45_week_old_business_detected_as_inactive():
    from v3 import enricher

    stale = enricher._analyze_freshness(
        body="<html><body><footer>Copyright 2020 Old Biz</footer></body></html>",
        sitemap_text="",
        last_mod_header="",
        reviews=[{"title": "Instagram", "snippet": "Last posted 48 weeks ago"}],
    )
    assert stale["activity_status"] == "STALE_INACTIVE"
    assert stale["last_active_days"] >= 300


def test_custom_company_sender_email_and_smtp_settings(client):
    up = client.put("/api/v3/settings", json={
        "sender_name": "Sami from Sharkstack",
        "from_email": "sami@sharkstack.io",
        "reply_to_email": "reply@sharkstack.io",
        "email_provider": "smtp",
        "smtp_host": "smtp.gmail.com",
        "smtp_port": 587,
        "smtp_user": "sami@sharkstack.io",
        "smtp_pass": "secret-app-pass-123",
    })
    assert up.status_code == 200
    data = up.json()
    assert data["from_email"] == "sami@sharkstack.io"
    assert data["has_smtp_pass"] is True
    assert data["smtp_pass"] == ""  # Never echo raw password back

    st = client.get("/api/v3/mailer/status").json()
    assert st["configured"] is True
    assert st["provider"] == "smtp"
    assert "sami@sharkstack.io" in st["from_email"]
    assert st["reply_to_email"] == "reply@sharkstack.io"
