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


def test_email_hygiene_ranks_decision_maker_above_role_and_blocks_junk():
    from v3 import enricher

    pool = [
        "noreply@acmedental.com",
        "user@mailinator.com",
        "bug@sentry.io",
        "info@acmedental.com",
        "dr.sarah@acmedental.com",
        "acmedental@gmail.com",
    ]
    ranked, etype = enricher.clean_and_rank_emails(pool, "acmedental.com")
    assert etype == "DECISION_MAKER_CORP"
    assert ranked[0] == "dr.sarah@acmedental.com"
    assert ranked[1] == "info@acmedental.com"
    assert "noreply@acmedental.com" not in ranked
    assert "user@mailinator.com" not in ranked
    assert "bug@sentry.io" not in ranked


def test_decision_maker_extraction_and_social_junk_filter():
    from v3 import enricher

    dm1 = enricher.extract_decision_maker_from_html(
        "<div>Meet Our Team: Dr. Michael Torres, DDS leads our cosmetic practice.</div>", {}
    )
    assert dm1["name"] == "Dr. Michael Torres"
    assert "DDS" in dm1["role"]

    dm2 = enricher.extract_decision_maker_from_html(
        "<p>Marcus Vance — Founder & CEO of Helios Solar</p>", {}
    )
    assert dm2["name"] == "Marcus Vance"
    assert "Founder" in dm2["role"]

    assert auditor.is_valid_social_url("https://facebook.com/wix") is False
    assert auditor.is_valid_social_url("https://twitter.com/intent/tweet") is False
    assert auditor.is_valid_social_url("https://instagram.com/luminadentalaustin") is True


def test_uncontactable_lead_without_email_or_phone_never_marked_hot(monkeypatch):
    import asyncio
    import httpx
    from v3 import enricher

    html_no_contact = (
        "<html><head><title>Austin Dental Studio</title><meta name='viewport' content='width=device-width'></head>"
        "<body><h1>Cosmetic Dentistry in Austin TX</h1><p>" + ("Great dental implants and whitening. " * 25) + "</p>"
        "<footer>Copyright 2026 Austin Dental Studio</footer></body></html>"
    )

    class FakeResp:
        status_code = 200
        text = html_no_contact
        headers = {}
        url = "https://nocontactdental.example"

    class FakeClient:
        def __init__(self, *a, **kw): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): pass
        async def get(self, url, **kw): return FakeResp()

    async def fake_fp(*a, **kw): return {"reviews_found": [], "linkedin_mentions": [], "discovered_socials": {}}
    async def fake_ai(*a, **kw): return {}
    async def fake_mx(dom): return False

    monkeypatch.setattr(httpx, "AsyncClient", FakeClient)
    monkeypatch.setattr(auditor, "search_footprint", fake_fp)
    monkeypatch.setattr(auditor, "build_ai_opportunity_audit", fake_ai)
    monkeypatch.setattr(enricher, "verify_domain_mx", fake_mx)

    res = asyncio.run(enricher.deep_enrich_website("https://nocontactdental.example", "Austin Dental Studio", "Dental Clinics", "Austin, TX"))
    assert res["tier"] != "HOT"
    assert res["opportunity_score"] <= 58
    assert res["qualification_breakdown"]["verdict"] == "NEEDS_CONTACT_ENRICHMENT"


def test_defensible_niche_roi_math():
    from v3 import enricher

    solar_roi = enricher.estimate_defensible_roi("Solar Installers", has_paid_ads=True, review_count=3, missing_chat=True, missing_booking=True)
    medspa_roi = enricher.estimate_defensible_roi("Med Spas", has_paid_ads=False, review_count=0, missing_chat=True, missing_booking=False)
    assert solar_roi["avg_ticket_usd"] > medspa_roi["avg_ticket_usd"]
    assert "uncaptured after-hours inquiries/mo" in solar_roi["roi_formula"]


def test_drip_campaign_open_click_tracking_and_unsubscribe_suppression(client, monkeypatch):
    from v3 import mailer, router

    sent_log = []

    async def fake_send(to_email, subject, body, html_body="", unsubscribe_url=""):
        if mailer.db.is_suppressed(to_email):
            raise RuntimeError("Blocked: suppressed")
        sent_log.append({"to": to_email, "html": html_body, "unsub": unsubscribe_url})
        return {"sent": True, "provider": "mock", "from_email": "sales@agency.io", "message_id": "m1"}

    monkeypatch.setattr(router, "send_outreach_email", fake_send)

    lead = client.post("/api/v3/leads", json={
        "company": "Drip Dental",
        "website": "https://dripdental.example",
        "email": "dr.cole@dripdental.example",
    }).json()
    lid = lead["id"]

    sch = client.post(f"/api/v3/leads/{lid}/schedule-campaign", json={"variant": "A"})
    assert sch.status_code == 200
    assert sch.json()["scheduled_touches"] >= 1

    # Run due drip queue (Day 0 step should fire immediately)
    run_res = client.post("/api/v3/campaigns/run-due")
    assert run_res.status_code == 200
    assert run_res.json()["sent_now"] == 1
    seq_id = run_res.json()["sent_sequence_ids"][0]
    assert "track/open/" in sent_log[0]["html"]
    assert "unsubscribe" in sent_log[0]["unsub"]

    # Open pixel & Click redirect
    op = client.get(f"/api/v3/track/open/{seq_id}.gif")
    assert op.status_code == 200
    assert op.headers["content-type"] == "image/gif"

    clk = client.get(f"/api/v3/track/click/{seq_id}?u=/p/test", follow_redirects=False)
    assert clk.status_code == 302

    refreshed = client.get(f"/api/v3/leads/{lid}").json()
    seq_obj = next(s for s in refreshed["sequences"] if s["id"] == seq_id)
    assert seq_obj["opened_count"] == 1
    assert seq_obj["clicked_count"] == 1

    # 1-Click Unsubscribe adds to permanent Do-Not-Contact list & blocks future sends
    unsub = client.get("/api/v3/unsubscribe?email=dr.cole@dripdental.example")
    assert unsub.status_code == 200
    supps = client.get("/api/v3/suppressions").json()["suppressions"]
    assert any(s["email"] == "dr.cole@dripdental.example" for s in supps)

    blocked = client.post(f"/api/v3/sequences/{seq_id}/send", json={"to_email": "dr.cole@dripdental.example"})
    assert blocked.status_code == 400


def test_inbound_reply_webhook_classifies_and_stops_drip(client):
    lead = client.post("/api/v3/leads", json={
        "company": "Inbound Solar",
        "website": "https://inboundsolar.example",
        "email": "ceo@inboundsolar.example",
    }).json()
    client.post(f"/api/v3/leads/{lead['id']}/schedule-campaign", json={"variant": "A"})

    wh = client.post("/api/v3/webhooks/inbound-reply", json={
        "from_email": "CEO <ceo@inboundsolar.example>",
        "subject": "Re: Audit",
        "text": "Sounds great, I am interested! Let's book a call Thursday.",
    })
    assert wh.status_code == 200
    assert wh.json()["classification"]["category"] == "INTERESTED"
    assert wh.json()["cancelled_touches"] >= 1
    assert client.get(f"/api/v3/leads/{lead['id']}").json()["stage"] == "REPLIED"


def test_csv_bulk_import_and_deduplication(client):
    csv_data = (
        "Company Name,Website,Contact,Email Address,Phone,Industry,City\n"
        "Alpha MedSpa,https://alphamedspa.example,Lisa Ray,lisa@alphamedspa.example,512-555-0101,Med Spas,Austin\n"
        "Alpha MedSpa Dup,https://www.alphamedspa.example,Lisa Ray,lisa@alphamedspa.example,512-555-0101,Med Spas,Austin\n"
        "Beta Roofing,https://betaroofing.example,Tom Hall,tom@betaroofing.example,512-555-0102,Roofing,Dallas\n"
    )
    imp = client.post("/api/v3/leads/import-csv", json={"csv_text": csv_data})
    assert imp.status_code == 200
    assert imp.json()["imported_count"] == 2
    assert imp.json()["skipped_duplicates"] == 1


def test_microsite_lead_capture_booking_and_snapshot_backup_restore(client):
    lead = client.post("/api/v3/leads", json={
        "company": "Capture Clinic",
        "website": "https://captureclinic.example",
    }).json()
    slug = lead["microsite_slug"]

    bk = client.post(f"/api/v3/microsite/{slug}/book", json={
        "name": "Dr. Amir Khan",
        "email": "amir@captureclinic.example",
        "phone": "+1 512-555-0999",
        "preferred_time": "Friday 3pm",
    })
    assert bk.status_code == 200
    updated = client.get(f"/api/v3/leads/{lead['id']}").json()
    assert updated["stage"] == "BOOKED"
    assert updated["contact_name"] == "Dr. Amir Khan"
    assert updated["email"] == "amir@captureclinic.example"
    assert "Friday 3pm" in updated["notes"]

    snap = client.get("/api/v3/snapshot/export").json()
    assert len(snap["leads"]) >= 1
    client.delete(f"/api/v3/leads/{lead['id']}")
    rest = client.post("/api/v3/snapshot/restore", json=snap)
    assert rest.status_code == 200
    assert rest.json()["restored_leads"] >= 1


def test_admin_passcode_lock_blocks_unauthorized_writes(client):
    lead = client.post("/api/v3/leads", json={"company": "Locked Co", "website": "https://locked.example"}).json()
    up = client.put("/api/v3/settings", json={"admin_passcode": "pin-9988"})
    assert up.status_code == 200
    assert up.json()["has_admin_passcode"] is True

    # Delete without passcode -> 401
    unauth = client.delete(f"/api/v3/leads/{lead['id']}")
    assert unauth.status_code == 401

    # Delete with valid X-Workspace-Passcode -> 200
    ok = client.delete(f"/api/v3/leads/{lead['id']}", headers={"X-Workspace-Passcode": "pin-9988"})
    assert ok.status_code == 200


def test_v3_frontend_js_renders_leads_table_and_clean_company_names():
    import pathlib
    import re
    import shutil
    import subprocess
    import tempfile
    import auditor

    # 1. Verify generic SEO / location titles fall back to clean brand or domain
    assert auditor._clean_company_name("Dentists in New York, NY | Manhattan Smile Studio", "manhattansmile.com", location="New York, United States", niche="Dental Clinics") == "Manhattan Smile Studio"
    assert auditor._clean_company_name("New York", "nydentalgroup.com", location="New York, United States", niche="Dental Clinics") == "Nydentalgroup"
    assert auditor._clean_company_name("Dental clinics in New York, NY", "jayisaac.io", location="New York, United States", niche="Dental Clinics") == "Jayisaac"

    # 1b. Verify 0-100% Business Activity Pulse scoring differentiates Highly Active vs Stale vs Dead
    from v3 import enricher as _enr
    p_high = _enr.compute_activity_pulse(
        fresh={"activity_status": "ACTIVE_VERIFIED", "last_active_days": 4, "copyright_year": 2026, "freshness_evidence": ["Sitemap last updated 2026-12-20"]},
        has_paid_ads=True,
        ad_pixels=["Meta Pixel", "Google Ads"],
        socials_count=3,
        reviews_count=4,
        pages_crawled_count=3,
        has_chat_or_booking_or_wa=True,
        has_hiring=True,
        ttfb_ms=320,
    )
    assert p_high["activity_score"] >= 80
    assert p_high["activity_level"] == "VERY_HIGH"
    assert "4d ago" in p_high["last_seen_label"]

    p_stale = _enr.compute_activity_pulse(
        fresh={"activity_status": "STALE_INACTIVE", "last_active_days": 320, "copyright_year": 2021, "freshness_evidence": ["Latest public post/review ~45 weeks ago"]},
        has_paid_ads=False,
        ad_pixels=[],
        socials_count=1,
        reviews_count=0,
        pages_crawled_count=1,
        has_chat_or_booking_or_wa=False,
        has_hiring=False,
        ttfb_ms=2100,
    )
    assert p_stale["activity_score"] <= 36
    assert p_stale["activity_level"] == "LOW"

    # 2. Verify v3.html defines esc(), getActivityPulse(), and buildTableHTML() renders Activity Pulse without JS ReferenceError
    html_path = pathlib.Path(__file__).resolve().parent.parent / "v3.html"
    v3_text = html_path.read_text(encoding="utf-8")
    assert "function esc(" in v3_text
    assert "function getActivityPulse(" in v3_text
    assert "Activity Pulse" in v3_text
    assert "white-space: pre-wrap" in v3_text

    if shutil.which("node"):
        m = re.search(r"<script>(.*)</script>", v3_text, re.S)
        assert m is not None
        js = m.group(1)
        harness = (
            "const document={documentElement:{getAttribute:()=>'light',setAttribute:()=>{},style:{setProperty:()=>{},removeProperty:()=>{}}},"
            "addEventListener:()=>{},getElementById:()=>null,querySelectorAll:()=>[],querySelector:()=>null};\n"
            "const localStorage={getItem:()=>null,setItem:()=>{},removeItem:()=>{}};\n"
            "const window={location:{origin:'http://localhost:8000'}};\n"
            "const fetch=()=>Promise.resolve({json:()=>Promise.resolve({})});\n"
            + js
            + "\nconst tbl = buildTableHTML([{id:7,company:'Manhattan Smile Studio',domain:'manhattansmile.com',"
            "email:'dr@manhattansmile.com',phone:'212-555-0199',score:88,tier:'HOT',stage:'AUDITED',"
            "revenue_leak:'$6,400/mo',microsite_slug:'manhattan-smile-7',"
            "enrichment:{mx_valid:true,ad_pixels:['Meta Pixel'],activity_status:'ACTIVE_VERIFIED',activity_score:91,activity_label:'Highly Active',last_seen_label:'Active 4d ago',decision_maker:{name:'Dr. Cole',role:'Founder'}}}], false);\n"
            "if (!tbl.includes('<table>') || !tbl.includes('Activity Pulse') || !tbl.includes('91%') || !tbl.includes('Active 4d ago')) { process.exit(3); }\n"
        )
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as tf:
            tf.write(harness)
            tf_path = tf.name
        res = subprocess.run(["node", tf_path], capture_output=True, text=True)
        pathlib.Path(tf_path).unlink(missing_ok=True)
        assert res.returncode == 0, f"JS execution failed: {res.stderr}"
