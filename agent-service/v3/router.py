import base64
import csv
import io
import json
import os
import time
from collections import defaultdict, deque
from pathlib import Path
from typing import Any, Dict, List, Optional

import edge_tts
import httpx
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field

import auditor as _auditor
from . import database as db
from .enricher import clean_domain, deep_enrich_website, generate_audit_pdf, MEDIA_DIR
from .intelligence import (
    chat_with_prospect_receptionist,
    detect_buying_triggers,
    run_competitor_xray,
    scrape_site_context,
)
from .mailer import classify_prospect_reply, get_mailer_status, send_outreach_email
from .media_pitch import generate_personalized_pitch
from .outreach import (
    generate_multistep_sequence,
    generate_multistep_sequence_with_critic,
    handle_objection,
)
from .telemetry import get_telemetry_summary, init_telemetry_table

router = APIRouter(prefix="/api/v3", tags=["AI GTM Engine v3"])
db.init_db()
init_telemetry_table()


def _auto_seed_if_empty_prod() -> None:
    """Prevent empty 0-lead screens after ephemeral Render restarts (skipped during pytest)."""
    if os.getenv("PYTEST_CURRENT_TEST"):
        return
    try:
        if not db.list_leads():
            import asyncio
            try:
                loop = asyncio.get_running_loop()
                loop.create_task(api_seed_demo())
            except RuntimeError:
                pass
    except Exception:
        pass

# Lightweight sliding-window IP rate limiter to protect LLM/TTS quota on public endpoints
_RATE_BUCKETS: Dict[str, deque] = defaultdict(deque)


def _enforce_rate_limit(request: Request, bucket: str, max_requests: int = 12, window_sec: int = 60) -> None:
    ip = (request.client.host if request.client else "unknown") or "unknown"
    key = f"{bucket}:{ip}"
    now = time.monotonic()
    q = _RATE_BUCKETS[key]
    while q and (now - q[0]) > window_sec:
        q.popleft()
    if len(q) >= max_requests:
        raise HTTPException(
            status_code=429,
            detail=f"Rate limit exceeded ({max_requests} requests per {window_sec}s). Please wait a moment.",
            headers={"Retry-After": str(window_sec)},
        )
    q.append(now)


class CreateLeadIn(BaseModel):
    company: str
    website: str = ""
    contact_name: str = ""
    email: str = ""
    phone: str = ""
    role: str = ""
    niche: str = ""
    location: str = ""
    notes: str = ""


class StageUpdateIn(BaseModel):
    stage: str


class SequenceStatusIn(BaseModel):
    status: str = Field(..., pattern="^(DRAFT|SCHEDULED|SENT|REPLIED|BOUNCED|CANCELLED)$")


class SendSequenceIn(BaseModel):
    to_email: str = ""
    include_microsite_link: bool = True


class ClassifyReplyIn(BaseModel):
    reply_text: str


class WorkspaceSettingsIn(BaseModel):
    agency_name: Optional[str] = None
    brand_color: Optional[str] = None
    booking_url: Optional[str] = None
    default_service: Optional[str] = None
    sender_name: Optional[str] = None
    from_email: Optional[str] = None
    reply_to_email: Optional[str] = None
    email_provider: Optional[str] = None
    smtp_host: Optional[str] = None
    smtp_port: Optional[int] = None
    smtp_user: Optional[str] = None
    smtp_pass: Optional[str] = None


class TestEmailIn(BaseModel):
    to_email: str


class BatchAuditIn(BaseModel):
    limit: int = Field(default=10, ge=1, le=50)


class ObjectionIn(BaseModel):
    prospect_reply: str


class PitchIn(BaseModel):
    voice: str = "en-US-AndrewNeural"


class CallTriggerIn(BaseModel):
    lead_id: Optional[int] = None
    company: str = ""
    phone: str = ""
    website: str = ""
    opener: str = ""
    value_pitch: str = ""
    cta: str = "Would you be open to a quick 10-minute walkthrough this week?"
    mode: str = "demo"  # demo | vapi | retell


class MicrositeChatIn(BaseModel):
    message: str
    history: List[Dict[str, str]] = Field(default_factory=list)


class LiveVoiceTurnIn(BaseModel):
    lead_id: Optional[int] = None
    company: str = "Target Company"
    service_focus: str = "Full-Stack Tech & AI Services"
    agent_role: str = "sales_rep"  # sales_rep | receptionist
    voice: str = "en-US-AndrewNeural"
    user_speech: str = ""
    history: List[Dict[str, str]] = Field(default_factory=list)
    is_opening: bool = False
    skip_tts: bool = False


class LiveVoiceSaveIn(BaseModel):
    lead_id: Optional[int] = None
    company: str = "Target Company"
    phone: str = ""
    service_focus: str = "Full-Stack Tech & AI Services"
    outcome: str = "LIVE_DEMO_COMPLETED"
    transcript: List[Dict[str, str]] = Field(default_factory=list)


async def _execute_ai_call(
    company: str,
    phone: str,
    gaps: List[str],
    revenue_leak: str,
    opener: str = "",
    value_pitch: str = "",
    cta: str = "Would you be open to a quick 10-minute walkthrough this week?",
    mode: str = "demo",
    lead_id: Optional[int] = None,
) -> Dict[str, Any]:
    top_gap = gaps[0] if gaps else "after-hours lead capture and instant booking"
    opener_txt = opener.strip() or f"Hi, this is Alex calling for {company}. Quick question — I noticed a conversion leak on your website and wanted to share a 30-second fix."
    pitch_txt = value_pitch.strip() or (
        f"We ran an automated audit on {company} and noticed: {top_gap}. "
        f"For similar businesses, plugging that with a 24/7 AI lead qualifier recovers {revenue_leak or '$3,000-$7,500/mo'}."
    )

    if mode == "demo":
        outcome = "SIMULATED_DEMO_CALL"
        transcript = [
            {"speaker": "AI Agent (Alex) [Simulated]", "text": opener_txt},
            {"speaker": "Prospect [Simulated]", "text": "Okay, you have 30 seconds — what did you spot on our site?"},
            {"speaker": "AI Agent (Alex) [Simulated]", "text": pitch_txt},
            {"speaker": "Prospect [Simulated]", "text": "Honestly, we do miss leads after hours. Can you send that PDF audit over?"},
            {"speaker": "AI Agent (Alex) [Simulated]", "text": f"Sending your PDF audit + 25s walkthrough right now. {cta}"},
            {"speaker": "Prospect [Simulated]", "text": "Sounds good, send the link and we'll take a look."},
        ]
        summary = f"[SIMULATED DEMO] Call preview generated for {company}. Highlighted: {top_gap}. (Does not auto-book CRM stage.)"
    else:
        outcome = f"QUEUED_{mode.upper()}"
        transcript = [{"speaker": "System", "text": f"Prepared outbound voice payload for {mode.upper()} to {phone or 'N/A'}."}]
        summary = f"Outbound call queued via {mode.upper()} for {company} ({phone or 'No phone'})."

    slack_status = "skipped"
    slack_url = os.getenv("ALERT_WEBHOOK_URL", "").strip()
    if slack_url.startswith("https://hooks.slack.com/"):
        msg = (
            f"*[AI GTM v3 CALL | {outcome}]* {company}\n"
            f"*Phone:* {phone or 'Not provided'} | *Mode:* {mode}\n"
            f"*Gap Pitched:* {top_gap}\n"
            f"*Summary:* {summary}"
        )
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                r = await client.post(slack_url, json={"text": msg})
                slack_status = "sent_slack" if r.status_code == 200 else f"error_{r.status_code}"
        except Exception as exc:
            slack_status = f"error: {type(exc).__name__}"

    saved = db.save_call({
        "lead_id": lead_id,
        "company": company,
        "phone": phone,
        "mode": mode,
        "outcome": outcome,
        "summary": summary,
        "transcript": transcript,
        "slack_status": slack_status,
    })
    if lead_id and outcome == "INTERESTED_DEMO_BOOKED":
        db.update_lead(lead_id, {"stage": "BOOKED"})
    return saved


@router.get("/analytics")
async def api_analytics():
    return db.get_analytics()


@router.get("/telemetry")
async def api_telemetry(limit: int = Query(30, ge=1, le=100)):
    return get_telemetry_summary(limit=limit)


@router.get("/settings")
async def api_get_settings():
    return db.get_workspace_settings()


@router.put("/settings")
async def api_update_settings(payload: WorkspaceSettingsIn):
    return db.update_workspace_settings(payload.model_dump(exclude_none=True))


@router.post("/mailer/test")
async def api_test_mailer(payload: TestEmailIn):
    """Send a quick test email using the active Sender Email / SMTP / Resend settings."""
    try:
        res = await send_outreach_email(
            to_email=payload.to_email.strip(),
            subject="Kova GTM — Sender Email Connection Verified",
            body="Your Kova GTM outbound sender configuration is live and working properly.",
        )
        return res
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/seed-demo")
async def api_seed_demo():
    """Populate 3 realistic demo accounts (ideal for fresh Render deploys & recruiter walkthroughs)."""
    samples = [
        {
            "company": "Lumina Dental Studio",
            "domain": "luminadental.example",
            "website": "https://luminadental.example",
            "contact_name": "Dr. Sarah Jenkins",
            "email": "sarah@luminadental.example",
            "phone": "+1 (512) 555-0182",
            "niche": "Dental Clinic",
            "location": "Austin, TX",
            "score": 91,
            "tier": "HOT",
            "stage": "OUTREACH",
            "revenue_leak": "$6,000 - $15,000 / mo",
            "enrichment": {
                "ttfb_ms": 1840, "ssl": True, "has_chat_widget": False, "has_booking_link": False, "has_whatsapp": False,
                "tech_stack": ["WordPress"], "ad_pixels": ["Meta Pixel", "Google Ads"],
                "socials": {"instagram": "https://instagram.com", "facebook": "https://facebook.com"},
                "missing_socials": ["linkedin", "youtube", "tiktok", "x"],
                "reviews_found": [{"title": "Lumina Dental - Google Reviews (4.8★)", "url": "https://google.com", "snippet": "Great cosmetic dentistry, sometimes hard to reach after 5pm."}],
                "ai_summary": "Running paid Meta & Google Ads without 24/7 AI chat or online booking — prime high-intent conversion opportunity.",
                "pitch_hook": "You're paying for Meta & Google Ads clicks that land on a site with no after-hours booking.",
                "gaps": ["No 24/7 AI Chat / Lead Capture widget detected", "No instant self-serve booking calendar on homepage"],
                "buying_triggers": [{"badge": "AD-SPEND BLEEDER", "severity": "CRITICAL", "title": "Paying for Ads Without Automated Lead Capture", "detail": "Meta Pixel & Google Ads active, but missing 24/7 chat & online booking."}],
                "competitors": [
                    {"company": "Austin Modern Smiles", "domain": "austinmodernsmiles.example", "has_chat": True, "has_booking": True, "ad_pixels": ["Meta Pixel"], "social_count": 4, "ttfb_ms": 420},
                    {"company": "Barton Creek Dental", "domain": "bartoncreekdental.example", "has_chat": True, "has_booking": False, "ad_pixels": ["Google Ads"], "social_count": 3, "ttfb_ms": 610},
                ],
                "fomo_summary": "2 of 2 nearby Dental Clinic competitors already capture leads with live/AI chat.",
                "site_context": "Lumina Dental Studio in Austin TX offers teeth whitening, Invisalign, dental implants, and emergency dental care. Open Mon-Fri 8am-5pm.",
            },
        },
        {
            "company": "Helios Solar Group",
            "domain": "heliossolar.example",
            "website": "https://heliossolar.example",
            "contact_name": "Marcus Vance",
            "email": "marcus@heliossolar.example",
            "phone": "+1 (480) 555-0147",
            "niche": "Solar Installers",
            "location": "Phoenix, AZ",
            "score": 84,
            "tier": "HOT",
            "stage": "AUDITED",
            "revenue_leak": "$6,000 - $15,000 / mo",
            "enrichment": {
                "ttfb_ms": 920, "ssl": True, "has_chat_widget": False, "has_booking_link": True, "has_whatsapp": False,
                "tech_stack": ["Webflow", "HubSpot"], "ad_pixels": ["Google Ads", "Google Analytics 4"],
                "socials": {"linkedin": "https://linkedin.com", "instagram": "https://instagram.com", "youtube": "https://youtube.com"},
                "missing_socials": ["facebook", "tiktok", "x"],
                "reviews_found": [{"title": "Helios Solar - Trustpilot Reviews", "url": "https://trustpilot.com", "snippet": "Fast installation team, responsive quotes."}],
                "ai_summary": "Strong Webflow + HubSpot foundation with Google Ads, but missing instant AI qualification and WhatsApp speed-to-lead.",
                "gaps": ["No 24/7 AI Chat / Lead Capture widget detected", "No instant WhatsApp / SMS lead-response trigger"],
                "buying_triggers": [{"badge": "HIRING SIGNAL", "severity": "HIGH", "title": "Scaling Outbound Sales Team", "detail": "Active sales & SDR hiring signals indicate budget for AI automation."}],
                "site_context": "Helios Solar Group installs residential & commercial solar panels and battery storage across Phoenix, AZ with $0-down financing.",
            },
        },
        {
            "company": "Velvet Glow MedSpa",
            "domain": "velvetglow.example",
            "website": "https://velvetglow.example",
            "contact_name": "Elena Rostova",
            "email": "elena@velvetglow.example",
            "phone": "+1 (305) 555-0194",
            "niche": "Med Spa",
            "location": "Miami, FL",
            "score": 76,
            "tier": "WARM",
            "stage": "REPLIED",
            "revenue_leak": "$3,000 - $7,500 / mo",
            "enrichment": {
                "ttfb_ms": 1150, "ssl": True, "has_chat_widget": False, "has_booking_link": False, "has_whatsapp": True,
                "tech_stack": ["Shopify"], "ad_pixels": ["Meta Pixel", "TikTok Pixel"],
                "socials": {"instagram": "https://instagram.com", "tiktok": "https://tiktok.com"},
                "missing_socials": ["linkedin", "facebook", "youtube", "x"],
                "reviews_found": [],
                "ai_summary": "Heavy Instagram/TikTok ad spend with WhatsApp, ready for automated AI appointment booking and database reactivation.",
                "gaps": ["No instant self-serve booking calendar on homepage", "No 24/7 AI Chat / Lead Capture widget detected"],
                "buying_triggers": [{"badge": "AD-SPEND BLEEDER", "severity": "CRITICAL", "title": "Meta & TikTok Ads Without Instant Booking", "detail": "High-intent social ad clicks cannot self-book treatments."}],
                "site_context": "Velvet Glow MedSpa in Miami offers HydraFacials, laser hair removal, Botox, and skin rejuvenation packages.",
            },
        },
    ]
    created = []
    for item in samples:
        existing = db.find_lead_by_domain(item["domain"])
        if existing:
            db.ensure_microsite_slug(existing["id"])
            created.append(existing)
            continue
        lead = db.create_lead(item)
        slug = db.ensure_microsite_slug(lead["id"])
        pdf_url = generate_audit_pdf(lead, item["enrichment"])
        lead = db.update_lead(lead["id"], {"pdf_path": pdf_url, "microsite_slug": slug})
        created.append(lead)
    return {"seeded": len(created), "leads": created}


@router.post("/leads/{lead_id}/autopilot")
async def api_lead_autopilot(lead_id: int):
    """One-click Full Auto-Pilot: Deep Audit + PDF + Competitor X-Ray + Writer->Critic Sequence + 720p Pitch Video."""
    lead = db.get_lead(lead_id)
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")

    enr = await deep_enrich_website(
        lead.get("website", ""),
        lead.get("company", ""),
        niche=lead.get("niche", ""),
        location=lead.get("location", ""),
    )
    xray = await run_competitor_xray(lead, enr)
    enr["competitors"] = xray["competitors"]
    enr["fomo_summary"] = xray["fomo_summary"]
    enr["buying_triggers"] = xray["buying_triggers"]
    if xray.get("site_context"):
        enr["site_context"] = xray["site_context"]

    pdf_url = generate_audit_pdf(lead, enr)
    slug = db.ensure_microsite_slug(lead_id)

    seq_out = await generate_multistep_sequence_with_critic(lead, enr)
    db.save_sequences(lead_id, seq_out["sequences"])
    enr["critic_report"] = seq_out["critic_report"]

    updates: Dict[str, Any] = {
        "domain": enr.get("domain") or lead.get("domain", ""),
        "score": enr.get("opportunity_score", 50),
        "tier": enr.get("tier", "WARM"),
        "revenue_leak": enr.get("revenue_leak", ""),
        "enrichment": enr,
        "pdf_path": pdf_url,
        "microsite_slug": slug,
        "stage": "OUTREACH" if lead.get("stage") in ("NEW", "AUDITED") else lead.get("stage"),
    }
    if not lead.get("email") and enr.get("emails_found"):
        updates["email"] = enr["emails_found"][0]
    if not lead.get("phone") and enr.get("phones_found"):
        updates["phone"] = enr["phones_found"][0]
    dm = enr.get("decision_maker") or {}
    if not lead.get("contact_name") and dm.get("name"):
        updates["contact_name"] = dm["name"]
    if not lead.get("role") and dm.get("role"):
        updates["role"] = dm["role"]

    try:
        pitch = await generate_personalized_pitch(lead, enr)
        updates["audio_path"] = pitch["audio_url"]
        updates["video_path"] = pitch["video_url"]
    except Exception:
        pass

    final_lead = db.update_lead(lead_id, updates)
    db.log_event(lead_id, "AUTOPILOT_COMPLETE", f"Audit ({updates['score']}/100) + X-Ray + Critic ({seq_out['critic_report']['final_score']}/10) + Pitch ready")
    return final_lead


@router.get("/leads")
async def api_list_leads(stage: Optional[str] = None, search: Optional[str] = None):
    return {"leads": db.list_leads(stage=stage, search=search), "stages": db.STAGES}


@router.post("/leads")
async def api_create_lead(payload: CreateLeadIn):
    data = payload.model_dump()
    data["domain"] = clean_domain(payload.website)
    lead = db.create_lead(data)
    db.ensure_microsite_slug(lead["id"])
    return db.get_lead(lead["id"])


@router.get("/leads/{lead_id}")
async def api_get_lead(lead_id: int):
    lead = db.get_lead(lead_id)
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")
    return lead


@router.patch("/leads/{lead_id}/stage")
async def api_update_stage(lead_id: int, payload: StageUpdateIn):
    if payload.stage not in db.STAGES:
        raise HTTPException(status_code=400, detail=f"Invalid stage. Must be one of {db.STAGES}")
    lead = db.update_lead(lead_id, {"stage": payload.stage})
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")
    return lead


@router.delete("/leads/{lead_id}")
async def api_delete_lead(lead_id: int):
    if not db.delete_lead(lead_id):
        raise HTTPException(status_code=404, detail="Lead not found")
    return {"deleted": True, "id": lead_id}


@router.post("/leads/batch-audit")
async def api_batch_audit(payload: BatchAuditIn = BatchAuditIn()):
    """Audit up to N unaudited (score=0) leads concurrently (5 at a time) so HOT/WARM/COLD, leaks, PDFs & microsites populate fast."""
    import asyncio as _asyncio

    unaudited = [l for l in db.list_leads() if (l.get("score") or 0) == 0][: payload.limit]
    if not unaudited:
        return {"audited": 0, "leads": []}

    sem = _asyncio.Semaphore(5)

    async def _audit_one(lead: Dict[str, Any]) -> Dict[str, Any]:
        async with sem:
            try:
                enr = await deep_enrich_website(
                    lead.get("website", ""),
                    lead.get("company", ""),
                    niche=lead.get("niche", ""),
                    location=lead.get("location", ""),
                )
                enr["buying_triggers"] = await detect_buying_triggers(lead, enr)
                enr["site_context"] = await scrape_site_context(lead.get("website", ""))
                pdf_url = generate_audit_pdf(lead, enr)
                slug = db.ensure_microsite_slug(lead["id"])
                upd: Dict[str, Any] = {
                    "domain": enr.get("domain") or lead.get("domain", ""),
                    "score": enr.get("opportunity_score", 50),
                    "tier": enr.get("tier", "WARM"),
                    "revenue_leak": enr.get("revenue_leak", ""),
                    "enrichment": enr,
                    "pdf_path": pdf_url,
                    "microsite_slug": slug,
                    "stage": "AUDITED" if lead.get("stage") == "NEW" else lead.get("stage"),
                }
                if not lead.get("email") and enr.get("emails_found"):
                    upd["email"] = enr["emails_found"][0]
                if not lead.get("phone") and enr.get("phones_found"):
                    upd["phone"] = enr["phones_found"][0]
                dm = enr.get("decision_maker") or {}
                if not lead.get("contact_name") and dm.get("name"):
                    upd["contact_name"] = dm["name"]
                if not lead.get("role") and dm.get("role"):
                    upd["role"] = dm["role"]
                return db.update_lead(lead["id"], upd)
            except Exception:
                return lead

    updated_leads = list(await _asyncio.gather(*[_audit_one(l) for l in unaudited]))
    return {"audited": len(updated_leads), "leads": updated_leads}


@router.post("/leads/{lead_id}/deep-audit")
async def api_deep_audit(lead_id: int):
    lead = db.get_lead(lead_id)
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")
    enrichment = await deep_enrich_website(
        lead.get("website", ""),
        lead.get("company", ""),
        niche=lead.get("niche", ""),
        location=lead.get("location", ""),
    )
    enrichment["buying_triggers"] = await detect_buying_triggers(lead, enrichment)
    enrichment["site_context"] = await scrape_site_context(lead.get("website", ""))
    pdf_url = generate_audit_pdf(lead, enrichment)
    slug = db.ensure_microsite_slug(lead_id)
    updates: Dict[str, Any] = {
        "domain": enrichment.get("domain") or lead.get("domain", ""),
        "score": enrichment.get("opportunity_score", 50),
        "tier": enrichment.get("tier", "WARM"),
        "revenue_leak": enrichment.get("revenue_leak", ""),
        "enrichment": enrichment,
        "pdf_path": pdf_url,
        "microsite_slug": slug,
    }
    if not lead.get("email") and enrichment.get("emails_found"):
        updates["email"] = enrichment["emails_found"][0]
    if not lead.get("phone") and enrichment.get("phones_found"):
        updates["phone"] = enrichment["phones_found"][0]
    dm = enrichment.get("decision_maker") or {}
    if not lead.get("contact_name") and dm.get("name"):
        updates["contact_name"] = dm["name"]
    if not lead.get("role") and dm.get("role"):
        updates["role"] = dm["role"]
    if (lead.get("company") or "").strip().lower() in _auditor.GENERIC_TITLES and enrichment.get("site_name"):
        updates["company"] = enrichment["site_name"]
    if lead.get("stage") == "NEW":
        updates["stage"] = "AUDITED"
    updated = db.update_lead(lead_id, updates)
    db.log_event(lead_id, "DEEP_AUDIT", f"Score {updates['score']}/100 ({updates['tier']}) + PDF generated")
    return updated


@router.post("/leads/{lead_id}/sequence")
async def api_generate_sequence(lead_id: int):
    lead = db.get_lead(lead_id)
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")
    enrichment = dict(lead.get("enrichment") or {})
    out = await generate_multistep_sequence_with_critic(lead, enrichment)
    saved = db.save_sequences(lead_id, out["sequences"])
    enrichment["critic_report"] = out["critic_report"]
    updates: Dict[str, Any] = {"enrichment": enrichment}
    if lead.get("stage") in ("NEW", "AUDITED"):
        updates["stage"] = "OUTREACH"
    db.update_lead(lead_id, updates)
    db.log_event(
        lead_id,
        "CRITIC_REVIEW",
        f"Sequence scored {out['critic_report']['final_score']}/10"
        + (" (auto-refined)" if out["critic_report"]["revised"] else " (passed)"),
    )
    return {"lead_id": lead_id, "sequences": saved, "critic_report": out["critic_report"]}


@router.get("/mailer/status")
async def api_mailer_status():
    return get_mailer_status()


@router.post("/sequences/{seq_id}/send")
async def api_send_sequence_email(seq_id: int, request: Request, payload: SendSequenceIn = SendSequenceIn()):
    _enforce_rate_limit(request, "send_email", max_requests=15, window_sec=60)
    seq = db.get_sequence(seq_id)
    if not seq:
        raise HTTPException(status_code=404, detail="Sequence touch not found")
    lead = db.get_lead(seq["lead_id"])
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")

    to_email = (payload.to_email or lead.get("email") or "").strip()
    if not to_email or "@" not in to_email:
        raise HTTPException(status_code=400, detail="No valid recipient email found. Enter a recipient email to send.")

    body = seq["body"]
    if payload.include_microsite_link and lead.get("microsite_slug"):
        base_url = str(request.base_url).rstrip("/")
        body += f"\n\nView your private audit & live AI receptionist demo:\n{base_url}/p/{lead['microsite_slug']}"

    try:
        delivery = await send_outreach_email(to_email=to_email, subject=seq["subject"], body=body)
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    db.update_sequence_status(seq_id, "SENT")
    if lead.get("stage") in ("NEW", "AUDITED"):
        db.update_lead(lead["id"], {"stage": "OUTREACH"})
    db.log_event(lead["id"], "EMAIL_SENT", f"Sent Step {seq['step_number']} ({seq['variant']}) to {to_email} via {delivery['provider']}")
    return {"sent": True, "to_email": to_email, "sequence_id": seq_id, **delivery}


@router.post("/leads/{lead_id}/classify-reply")
async def api_classify_reply(lead_id: int, payload: ClassifyReplyIn):
    lead = db.get_lead(lead_id)
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")
    result = await classify_prospect_reply(lead, payload.reply_text)

    rec_stage = result.get("recommended_stage")
    if rec_stage in db.STAGES:
        db.update_lead(lead_id, {"stage": rec_stage})

    cancelled = 0
    if result.get("cancel_pending_touches"):
        cancelled = db.cancel_pending_sequences(lead_id)

    db.log_event(
        lead_id,
        "REPLY_CLASSIFIED",
        f"{result.get('category')} ({int(float(result.get('confidence', 0.85))*100)}%) -> Stage: {rec_stage}"
        + (f" • Cancelled {cancelled} pending touch(es)" if cancelled else ""),
    )
    return {**result, "cancelled_touches": cancelled, "lead": db.get_lead(lead_id)}


@router.patch("/sequences/{seq_id}/status")
async def api_update_sequence_status(seq_id: int, payload: SequenceStatusIn):
    updated = db.update_sequence_status(seq_id, payload.status)
    if not updated:
        raise HTTPException(status_code=404, detail="Sequence step not found")
    if payload.status == "REPLIED":
        db.update_lead(updated["lead_id"], {"stage": "REPLIED"})
    return updated


@router.post("/leads/{lead_id}/objection")
async def api_handle_objection(lead_id: int, payload: ObjectionIn):
    lead = db.get_lead(lead_id)
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")
    res = await handle_objection(lead, payload.prospect_reply)
    db.log_event(lead_id, "OBJECTION_HANDLED", payload.prospect_reply[:90])
    return res


@router.post("/leads/{lead_id}/generate-pitch")
async def api_generate_pitch(lead_id: int, payload: PitchIn = PitchIn()):
    lead = db.get_lead(lead_id)
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")
    enrichment = lead.get("enrichment") or {}
    res = await generate_personalized_pitch(lead, enrichment, voice=payload.voice)
    updated = db.update_lead(lead_id, {"audio_path": res["audio_url"], "video_path": res["video_url"]})
    db.log_event(lead_id, "AI_PITCH_GENERATED", "Generated neural voiceover + 720p waveform pitch video")
    return {"lead": updated, "pitch": res}


@router.get("/calls")
async def api_list_calls():
    return {"calls": db.list_calls()}


@router.post("/calls")
async def api_trigger_call(payload: CallTriggerIn):
    lead = db.get_lead(payload.lead_id) if payload.lead_id else None
    enrichment = (lead.get("enrichment") or {}) if lead else {}
    company = payload.company or (lead.get("company") if lead else "Target Prospect")
    phone = payload.phone or (lead.get("phone") if lead else "")
    return await _execute_ai_call(
        company=company,
        phone=phone,
        gaps=enrichment.get("gaps") or [],
        revenue_leak=enrichment.get("revenue_leak") or "",
        opener=payload.opener,
        value_pitch=payload.value_pitch,
        cta=payload.cta,
        mode=payload.mode,
        lead_id=payload.lead_id,
    )


@router.post("/leads/{lead_id}/call")
async def api_call_lead(lead_id: int, payload: CallTriggerIn = CallTriggerIn()):
    lead = db.get_lead(lead_id)
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")
    enrichment = lead.get("enrichment") or {}
    return await _execute_ai_call(
        company=lead.get("company", "Target Account"),
        phone=payload.phone or lead.get("phone", ""),
        gaps=enrichment.get("gaps") or [],
        revenue_leak=enrichment.get("revenue_leak") or lead.get("revenue_leak", ""),
        opener=payload.opener,
        value_pitch=payload.value_pitch,
        cta=payload.cta,
        mode=payload.mode,
        lead_id=lead_id,
    )


@router.get("/stream-discover")
async def api_stream_discover(
    niche: str = Query(...),
    location: str = Query(...),
    limit: int = Query(10, ge=1, le=1000),
    auto_audit: bool = Query(True),
    auto_sequence: bool = Query(False),
    mode: str = Query("hybrid"),
    exclude_stale: bool = Query(True),
):
    """Hybrid Direct Web Scraper + AI Lead Discovery with dead-site & stale-activity (>6-12 mo) filtering."""
    async def event_gen():
        def sse(step: str, msg: str, data: Any = None):
            payload = {"step": step, "message": msg}
            if data is not None:
                payload["data"] = data
            return f"data: {json.dumps(payload)}\n\n"

        mode_label = "Direct Python Web Scraper (Zero Paid API)" if mode == "scrape_only" else "Hybrid (Direct Web Scraper + AI Search)"
        yield sse("search", f"[{mode_label}] Hunting live {niche} businesses in {location} (limit {limit})...")
        try:
            disc = await _auditor.discover_leads(niche=niche, location=location, limit=limit, mode=mode)
            raw_leads = disc.get("leads") or []
        except Exception as exc:
            yield sse("error", f"Discovery failed: {type(exc).__name__}: {exc}")
            return

        if not raw_leads:
            yield sse("done", "No new businesses returned. Try a broader state/city or niche.", {"leads": []})
            return

        yield sse("found", f"Found {len(raw_leads)} candidate businesses. Crawling & verifying live activity...")
        saved_leads: List[Dict[str, Any]] = []
        skipped_dead = 0
        for idx, item in enumerate(raw_leads, 1):
            domain = clean_domain(item.get("website") or item.get("domain", ""))
            existing = db.find_lead_by_domain(domain) if domain else None
            if existing:
                lead = existing
                yield sse("import", f"[{idx}/{len(raw_leads)}] {lead['company']} already in CRM (#{lead['id']}).")
            else:
                lead = db.create_lead({
                    "company": item.get("company") or domain or "Unknown Business",
                    "website": item.get("website") or (f"https://{domain}" if domain else ""),
                    "domain": domain,
                    "niche": niche,
                    "location": location,
                    "notes": item.get("snippet", ""),
                    "stage": "NEW",
                })
                yield sse("import", f"[{idx}/{len(raw_leads)}] Saved {lead['company']} ({domain}) to CRM.")

            if auto_audit:
                yield sse("audit", f"[{idx}/{len(raw_leads)}] Multi-page crawling {lead['company']} (/, /contact, /about, /sitemap.xml)...")
                try:
                    enr = await deep_enrich_website(
                        lead.get("website", ""),
                        lead.get("company", ""),
                        niche=niche,
                        location=location,
                    )
                    if exclude_stale and enr.get("tier") in ("DISQUALIFIED", "STALE"):
                        skipped_dead += 1
                        if not existing:
                            db.delete_lead(lead["id"])
                        yield sse("audit_warn", f"   ⛔ Skipped {lead['company']} — {enr.get('tier')} ({enr.get('activity_status')})")
                        continue

                    enr["buying_triggers"] = await detect_buying_triggers(lead, enr)
                    enr["site_context"] = await scrape_site_context(lead.get("website", ""))
                    pdf_url = generate_audit_pdf(lead, enr)
                    slug = db.ensure_microsite_slug(lead["id"])
                    upd: Dict[str, Any] = {
                        "score": enr.get("opportunity_score", 50),
                        "tier": enr.get("tier", "WARM"),
                        "revenue_leak": enr.get("revenue_leak", ""),
                        "enrichment": enr,
                        "pdf_path": pdf_url,
                        "microsite_slug": slug,
                        "stage": "AUDITED" if lead.get("stage") == "NEW" else lead.get("stage"),
                    }
                    if not lead.get("email") and enr.get("emails_found"):
                        upd["email"] = enr["emails_found"][0]
                    if not lead.get("phone") and enr.get("phones_found"):
                        upd["phone"] = enr["phones_found"][0]
                    lead = db.update_lead(lead["id"], upd)
                    yield sse("audited", f"   → {lead['company']}: {lead['score']}/100 ({lead['tier']} · {enr.get('activity_status')}) • {len(enr.get('pages_crawled') or [])} pages crawled", {"lead": lead})
                except Exception as exc:
                    yield sse("audit_warn", f"   → Audit skipped for {lead['company']}: {type(exc).__name__}")

            if auto_sequence and lead.get("tier") in ("HOT", "WARM"):
                try:
                    steps = await generate_multistep_sequence(lead, lead.get("enrichment") or {})
                    db.save_sequences(lead["id"], steps)
                    lead = db.update_lead(lead["id"], {"stage": "OUTREACH"})
                    yield sse("sequenced", f"   → Generated 3-touch sequence for {lead['company']}.")
                except Exception:
                    pass

            saved_leads.append(lead)

        skip_note = f" ({skipped_dead} dead/stale businesses auto-filtered out!)" if skipped_dead else ""
        yield sse("done", f"Discovery complete! {len(saved_leads)} verified active leads ready{skip_note}", {"leads": saved_leads})

    return StreamingResponse(event_gen(), media_type="text/event-stream")


@router.get("/stream-pipeline")
async def api_stream_pipeline(
    company: str = Query(...),
    website: str = Query(""),
    contact_name: str = Query(""),
    phone: str = Query(""),
    niche: str = Query(""),
    location: str = Query(""),
    generate_video: bool = Query(True),
):
    """Single Lead Lab: Real-time SSE full autonomous GTM pipeline for a custom lead."""
    async def event_gen():
        def sse(step: str, msg: str, data: Any = None):
            payload = {"step": step, "message": msg}
            if data is not None:
                payload["data"] = data
            return f"data: {json.dumps(payload)}\n\n"

        yield sse("init", f"Creating CRM record for {company}...")
        lead = db.create_lead({
            "company": company,
            "website": website,
            "domain": clean_domain(website),
            "contact_name": contact_name,
            "phone": phone,
            "niche": niche,
            "location": location,
            "stage": "NEW",
        })
        lead_id = lead["id"]
        yield sse("created", f"Lead #{lead_id} saved to SQLite CRM.", {"lead_id": lead_id})

        yield sse("audit", f"Crawling {website or company} for tech stack, ad pixels, speed & conversion gaps...")
        enrichment = await deep_enrich_website(website, company, niche=niche, location=location)
        enrichment["buying_triggers"] = await detect_buying_triggers(lead, enrichment)
        enrichment["site_context"] = await scrape_site_context(website)
        pdf_url = generate_audit_pdf(lead, enrichment)
        slug = db.ensure_microsite_slug(lead_id)
        updates: Dict[str, Any] = {
            "domain": enrichment.get("domain") or lead.get("domain", ""),
            "score": enrichment.get("opportunity_score", 50),
            "tier": enrichment.get("tier", "WARM"),
            "revenue_leak": enrichment.get("revenue_leak", ""),
            "enrichment": enrichment,
            "pdf_path": pdf_url,
            "microsite_slug": slug,
            "stage": "AUDITED",
        }
        if enrichment.get("emails_found"):
            updates["email"] = enrichment["emails_found"][0]
        if not phone and enrichment.get("phones_found"):
            updates["phone"] = enrichment["phones_found"][0]
        dm = enrichment.get("decision_maker") or {}
        if not contact_name and dm.get("name"):
            updates["contact_name"] = dm["name"]
            updates["role"] = dm.get("role", "")
        lead = db.update_lead(lead_id, updates)
        yield sse("audited", f"Audit complete: {updates['score']}/100 ({updates['tier']}) • PDF ready.", {"pdf_url": pdf_url, "score": updates["score"], "tier": updates["tier"]})

        yield sse("sequence", "Generating 3-touch email sequence (A/B variants) + LinkedIn DM...")
        steps = await generate_multistep_sequence(lead, enrichment)
        db.save_sequences(lead_id, steps)
        db.update_lead(lead_id, {"stage": "OUTREACH"})
        yield sse("sequenced", f"Generated {len(steps)} multi-channel touches.", {"count": len(steps)})

        if generate_video:
            yield sse("pitch", "Synthesizing personalized AI voiceover & rendering 720p pitch video...")
            try:
                pitch = await generate_personalized_pitch(lead, enrichment)
                db.update_lead(lead_id, {"audio_path": pitch["audio_url"], "video_path": pitch["video_url"]})
                yield sse("pitched", "AI Voice Note & Pitch Video ready!", pitch)
            except Exception as exc:
                yield sse("pitch_warn", f"Pitch video skipped: {type(exc).__name__}")

        final_lead = db.get_lead(lead_id)
        yield sse("done", f"Autonomous GTM pipeline complete for {company}!", {"lead": final_lead})

    return StreamingResponse(event_gen(), media_type="text/event-stream")


@router.get("/export")
async def api_export(format: str = Query("csv", pattern="^(csv|json)$")):
    leads = db.list_leads()
    if format == "json":
        buf = io.BytesIO(json.dumps(leads, indent=2).encode("utf-8"))
        return StreamingResponse(
            buf,
            media_type="application/json",
            headers={"Content-Disposition": "attachment; filename=ai_gtm_leads.json"},
        )
    out = io.StringIO()
    cols = ["id", "company", "domain", "website", "contact_name", "email", "phone", "niche", "location", "score", "tier", "stage", "revenue_leak", "pdf_path", "video_path", "created_at"]
    writer = csv.DictWriter(out, fieldnames=cols, extrasaction="ignore")
    writer.writeheader()
    for l in leads:
        writer.writerow(l)
    return StreamingResponse(
        io.BytesIO(out.getvalue().encode("utf-8")),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=ai_gtm_leads.csv"},
    )


@router.post("/voice-call/turn")
async def api_live_voice_turn(payload: LiveVoiceTurnIn, request: Request):
    """Real-time two-way voice agent turn: Groq conversational reply + instant neural edge-tts MP3 (base64)."""
    _enforce_rate_limit(request, "voice_turn", max_requests=25, window_sec=60)
    lead = db.get_lead(payload.lead_id) if payload.lead_id else None
    enr = (lead.get("enrichment") or {}) if lead else {}
    company = (lead.get("company") if lead else "") or payload.company or "your company"
    gaps = enr.get("gaps") or ["website conversion & lead capture optimization"]
    leak = enr.get("revenue_leak") or "$3,000-$7,500/mo"
    site_ctx = (enr.get("site_context") or enr.get("ai_summary") or "")[:1800]

    if payload.agent_role == "receptionist":
        sys_prompt = (
            f"You are a warm, natural human-sounding 24/7 AI Receptionist for {company}. "
            f"Website context: {site_ctx or 'Local service business'}. "
            "Keep every spoken reply concise (1 to 2 natural sentences, under 35 words) with NO markdown, NO bullet points, NO emojis — this is spoken aloud on a live phone call. "
            "Help the caller and guide them toward booking an appointment."
        )
    else:
        sys_prompt = (
            f"You are Alex, an elite, friendly, consultative B2B tech advisor calling {company} on a live phone call. "
            f"You represent a top-tier agency offering: {payload.service_focus} (web/mobile apps, AI automation, SEO/ads, SaaS & cloud systems). "
            f"Real findings from {company}'s audit: {'; '.join(gaps[:2])}. Estimated leak: {leak}. "
            "RULES: Speak naturally like a real person on a phone call. Keep EVERY reply strictly 1 to 2 short spoken sentences (under 35 words). "
            "NO markdown, NO asterisks, NO bullet lists. Handle objections smoothly and guide toward a quick 10-minute walkthrough."
        )

    messages: List[Dict[str, str]] = [{"role": "system", "content": sys_prompt}]
    for h in (payload.history or [])[-8:]:
        role = "assistant" if h.get("role") == "assistant" else "user"
        messages.append({"role": role, "content": str(h.get("content", ""))[:400]})

    if payload.is_opening:
        if payload.agent_role == "receptionist":
            messages.append({"role": "user", "content": "[Call connected. Greet the caller naturally as the receptionist for this company in 1 short sentence.]"})
        else:
            messages.append({"role": "user", "content": "[Call connected. Deliver a natural, non-pushy 1-sentence cold call opener mentioning one quick insight you spotted on their website.]"})
    else:
        messages.append({"role": "user", "content": payload.user_speech[:500]})

    t0 = time.perf_counter()
    reply_text = ""
    api_key = os.getenv("GROQ_API_KEY", "").strip()
    # Use Groq's ultra-low-latency llama-3.1-8b-instant (~180ms) for natural real-time phone voice turns!
    voice_model = os.getenv("GROQ_VOICE_MODEL", "llama-3.1-8b-instant")
    if api_key and "your_" not in api_key.lower():
        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                r = await client.post(
                    "https://api.groq.com/openai/v1/chat/completions",
                    headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                    json={
                        "model": voice_model,
                        "temperature": 0.5,
                        "max_tokens": 75,
                        "messages": messages,
                    },
                )
                if r.status_code == 200:
                    reply_text = r.json()["choices"][0]["message"]["content"].strip()
        except Exception:
            pass

    if not reply_text:
        if payload.agent_role == "receptionist":
            reply_text = f"Hi there, thanks for calling {company}! How can I help you today, or would you like to book an appointment?"
        else:
            reply_text = f"Hi, this is Alex calling for {company}. I spotted a quick tech and conversion gap on your website — do you have thirty seconds?"

    # Clean any stray markdown symbols before TTS
    clean_speech = reply_text.replace("*", "").replace("#", "").replace("`", "").strip()

    # Fast neural MP3 synthesis (skipped if client uses instant browser SpeechSynthesis, capped at 3.5s)
    audio_b64 = ""
    if not payload.skip_tts:
        import asyncio as _asyncio
        try:
            async def _synth() -> bytes:
                comm = edge_tts.Communicate(clean_speech, voice=payload.voice or "en-US-AndrewNeural", rate="+6%")
                chunks = bytearray()
                async for chunk in comm.stream():
                    if chunk["type"] == "audio":
                        chunks.extend(chunk["data"])
                return bytes(chunks)

            raw_mp3 = await _asyncio.wait_for(_synth(), timeout=3.5)
            audio_b64 = base64.b64encode(raw_mp3).decode("ascii")
        except Exception:
            audio_b64 = ""

    return {
        "reply": clean_speech,
        "audio_base64": audio_b64,
        "voice": payload.voice,
        "latency_ms": int((time.perf_counter() - t0) * 1000),
    }


@router.post("/voice-call/save")
async def api_live_voice_save(payload: LiveVoiceSaveIn):
    saved = db.save_call({
        "lead_id": payload.lead_id,
        "company": payload.company,
        "phone": payload.phone or "Live Browser Voice Demo",
        "mode": f"live_voice ({payload.service_focus})",
        "outcome": payload.outcome,
        "summary": f"Live interactive two-way voice demo completed for {payload.company} ({len(payload.transcript)} turns).",
        "transcript": payload.transcript,
        "slack_status": "local_live_demo",
    })
    return saved


@router.post("/leads/{lead_id}/xray")
async def api_competitor_xray(lead_id: int):
    lead = db.get_lead(lead_id)
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")
    enrichment = dict(lead.get("enrichment") or {})
    xray = await run_competitor_xray(lead, enrichment)
    enrichment["competitors"] = xray["competitors"]
    enrichment["fomo_summary"] = xray["fomo_summary"]
    enrichment["buying_triggers"] = xray["buying_triggers"]
    if xray.get("site_context"):
        enrichment["site_context"] = xray["site_context"]
    slug = db.ensure_microsite_slug(lead_id)
    updated = db.update_lead(lead_id, {"enrichment": enrichment, "microsite_slug": slug})
    db.log_event(
        lead_id,
        "COMPETITOR_XRAY",
        f"Benchmarked against {len(xray['competitors'])} local rivals • {len(xray['buying_triggers'])} buying triggers",
    )
    return updated


@router.get("/microsite/{slug}")
async def api_get_microsite(slug: str, preview: bool = Query(False)):
    lead = db.get_lead_by_slug(slug)
    if not lead:
        raise HTTPException(status_code=404, detail="Microsite not found")
    if not preview:
        views = db.record_microsite_view(lead["id"])
        lead["microsite_views"] = views
        slack_url = os.getenv("ALERT_WEBHOOK_URL", "").strip()
        if slack_url.startswith("https://hooks.slack.com/"):
            try:
                async with httpx.AsyncClient(timeout=5.0) as client:
                    await client.post(
                        slack_url,
                        json={"text": f"*[LIVE VIEW ALERT #{views}]* {lead['company']} just opened their personalized Kova GTM microsite!"},
                    )
            except Exception:
                pass
    lead["is_preview"] = preview
    lead["workspace_settings"] = db.get_workspace_settings()
    return lead


@router.post("/microsite/{slug}/chat")
async def api_microsite_chat(slug: str, payload: MicrositeChatIn, request: Request):
    _enforce_rate_limit(request, "microsite_chat", max_requests=12, window_sec=60)
    lead = db.get_lead_by_slug(slug)
    if not lead:
        raise HTTPException(status_code=404, detail="Microsite not found")
    reply = await chat_with_prospect_receptionist(lead, payload.message, payload.history)
    db.log_event(lead["id"], "AI_BOT_TESTED", f"Prospect tested AI Receptionist: '{payload.message[:60]}'")
    return {"reply": reply}


@router.post("/microsite/{slug}/book")
async def api_microsite_book(slug: str):
    lead = db.get_lead_by_slug(slug)
    if not lead:
        raise HTTPException(status_code=404, detail="Microsite not found")
    db.update_lead(lead["id"], {"stage": "BOOKED"})
    db.log_event(lead["id"], "WALKTHROUGH_BOOKED", f"{lead['company']} clicked Book Walkthrough on their microsite!")
    return {"booked": True, "lead_id": lead["id"]}


@router.get("/media/{folder}/{filename}")
async def api_serve_media(folder: str, filename: str):
    if folder not in ("audits", "pitches"):
        raise HTTPException(status_code=403, detail="Forbidden")
    safe_name = Path(filename).name
    target = MEDIA_DIR / folder / safe_name
    if not target.exists():
        raise HTTPException(status_code=404, detail="Media file not found")
    return FileResponse(str(target))
