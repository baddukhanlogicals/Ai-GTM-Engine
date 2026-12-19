import html
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List
from urllib.parse import urlparse

import httpx
from fpdf import FPDF
import auditor as _auditor

MEDIA_DIR = Path(__file__).resolve().parent.parent / "media"
AUDITS_DIR = MEDIA_DIR / "audits"

AD_PIXELS = {
    "Meta Pixel": [r"fbevents\.js", r"fbq\(", r"facebook\.com/tr\?"],
    "Google Ads": [r"googleadservices\.com", r"gtag\(['\"]config['\"],\s*['\"]AW-"],
    "Google Analytics 4": [r"googletagmanager\.com/gtag/js", r"G-[A-Z0-9]{6,}"],
    "TikTok Pixel": [r"analytics\.tiktok\.com", r"ttq\.load"],
    "LinkedIn Insight": [r"snap\.licdn\.com", r"_linkedin_partner_id"],
}

TECH_STACK = {
    "WordPress": [r"wp-content/", r"wp-includes/"],
    "Shopify": [r"cdn\.shopify\.com", r"Shopify\.theme"],
    "Webflow": [r"webflow\.com", r"w-webflow-badge"],
    "Wix": [r"wixstatic\.com", r"wix\.com"],
    "Next.js / React": [r"/_next/static", r"__NEXT_DATA__"],
    "Stripe": [r"js\.stripe\.com"],
    "HubSpot": [r"js\.hs-scripts\.com", r"hs-analytics"],
    "Cloudflare": [r"cloudflare", r"cf-ray"],
}

CHAT_SIGS = ["intercom", "drift", "tidio", "crisp.chat", "tawk.to", "livechat", "zendesk", "botpress", "voiceflow", "chatbase", "manychat", "freshchat"]
BOOKING_SIGS = ["calendly.com", "acuityscheduling", "cal.com", "setmore.com", "fresha.com", "booksy.com", "squareup.com/appointments", "mindbody", "opentable.com"]
WHATSAPP_SIGS = ["wa.me/", "api.whatsapp.com", "whatsapp.com/send"]


def clean_domain(url_or_domain: str) -> str:
    raw = (url_or_domain or "").strip()
    if not raw:
        return ""
    if not raw.startswith(("http://", "https://")):
        raw = "https://" + raw
    host = (urlparse(raw).netloc or "").lower()
    return host[4:] if host.startswith("www.") else host


def _safe_ascii(text: str) -> str:
    return (text or "").encode("latin-1", "replace").decode("latin-1")


async def deep_enrich_website(
    website: str,
    company: str = "",
    niche: str = "",
    location: str = "",
) -> Dict[str, Any]:
    domain = clean_domain(website)
    url = f"https://{domain}" if domain else ""
    result: Dict[str, Any] = {
        "domain": domain,
        "url": url,
        "reachable": False,
        "ssl": False,
        "status_code": 0,
        "ttfb_ms": 0,
        "title": "",
        "site_name": "",
        "meta_description": "",
        "has_h1": False,
        "mobile_viewport": False,
        "has_og_tags": False,
        "ad_pixels": [],
        "tech_stack": [],
        "has_chat_widget": False,
        "has_booking_link": False,
        "has_whatsapp": False,
        "emails_found": [],
        "phones_found": [],
        "socials": {},
        "missing_socials": [],
        "reviews_found": [],
        "linkedin_mentions": [],
        "ai_summary": "",
        "ai_needs": [],
        "recommended_services": [],
        "pitch_hook": "",
        "call_script": {},
        "gaps": [],
        "opportunity_score": 50,
        "tier": "WARM",
        "revenue_leak": "$2,500 - $5,000 / mo",
    }

    body = ""
    headers_str = ""
    if url:
        t0 = time.perf_counter()
        try:
            async with httpx.AsyncClient(
                timeout=12.0,
                follow_redirects=True,
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0 Safari/537.36"},
            ) as client:
                resp = await client.get(url)
                result["ttfb_ms"] = int((time.perf_counter() - t0) * 1000)
                result["status_code"] = resp.status_code
                result["reachable"] = resp.status_code < 400
                result["ssl"] = str(resp.url).startswith("https://")
                body = resp.text[:250_000]
                headers_str = " ".join(f"{k}:{v}" for k, v in resp.headers.items()).lower()
        except Exception as exc:
            result["error"] = f"{type(exc).__name__}: {str(exc)[:120]}"

    socials_on_site: Dict[str, str] = {}
    if body:
        low = body.lower()
        m_title = re.search(r"<title[^>]*>(.*?)</title>", body, re.I | re.S)
        if m_title:
            result["title"] = html.unescape(re.sub(r"\s+", " ", m_title.group(1))).strip()[:140]
        m_og = re.search(r'<meta[^>]+property=["\']og:site_name["\'][^>]+content=["\'](.*?)["\']', body, re.I | re.S)
        if m_og:
            result["site_name"] = html.unescape(m_og.group(1)).strip()[:80]
        if not result["site_name"]:
            result["site_name"] = _auditor._clean_company_name(result["title"], domain)
        m_desc = re.search(r'<meta[^>]+name=["\']description["\'][^>]+content=["\'](.*?)["\']', body, re.I | re.S)
        if m_desc:
            result["meta_description"] = html.unescape(m_desc.group(1)).strip()[:220]
        result["has_h1"] = bool(re.search(r"<h1[\s>]", body, re.I))
        result["mobile_viewport"] = 'name="viewport"' in low or "name='viewport'" in low
        result["has_og_tags"] = 'property="og:' in low or "property='og:" in low

        for name, patterns in AD_PIXELS.items():
            if any(re.search(p, body, re.I) for p in patterns):
                result["ad_pixels"].append(name)

        combined = low + " " + headers_str
        for name, patterns in TECH_STACK.items():
            if any(re.search(p, combined, re.I) for p in patterns):
                result["tech_stack"].append(name)

        result["has_chat_widget"] = any(sig in low for sig in CHAT_SIGS)
        result["has_booking_link"] = any(sig in low for sig in BOOKING_SIGS)
        result["has_whatsapp"] = any(sig in low for sig in WHATSAPP_SIGS)

        emails = sorted(set(re.findall(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", body)))
        emails = [e for e in emails if not any(bad in e.lower() for bad in ("example.com", "sentry", "wixpress", ".png", ".jpg", ".svg"))]
        result["emails_found"] = emails[:5]

        phones = sorted(set(re.findall(r"(?:\+?1[-.\s]?)?\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}", body)))
        result["phones_found"] = phones[:4]

        for platform, pat in _auditor.SOCIAL_PATTERNS.items():
            m = re.search(pat, body, flags=re.I)
            if m:
                socials_on_site[platform] = m.group(0).rstrip('"\',)')

    # v2 Multi-Signal Footprint: Google/Yelp/Trustpilot Reviews + LinkedIn + Social Accounts + AI Audit Report
    footprint: Dict[str, Any] = {}
    ai_report: Dict[str, Any] = {}
    try:
        footprint = await _auditor.search_footprint(
            company=company or domain,
            domain=domain,
            location=location or "",
        )
        web_compat = {
            "reachable": result["reachable"],
            "domain": domain,
            "has_chat_widget": result["has_chat_widget"],
            "has_online_booking": result["has_booking_link"],
            "has_whatsapp": result["has_whatsapp"],
            "socials_on_site": socials_on_site,
            "emails": result["emails_found"],
            "phones": result["phones_found"],
        }
        ai_report = await _auditor.build_ai_opportunity_audit(
            company=company or domain,
            niche=niche or "Business",
            location=location or "",
            website_audit=web_compat,
            footprint=footprint,
        )
    except Exception:
        pass

    all_socials = {**footprint.get("discovered_socials", {}), **socials_on_site}
    missing_socials = [p for p in ["linkedin", "instagram", "facebook", "youtube", "tiktok", "x"] if p not in all_socials]
    result["socials"] = all_socials
    result["missing_socials"] = missing_socials
    result["reviews_found"] = footprint.get("reviews_found", [])
    result["linkedin_mentions"] = footprint.get("linkedin_mentions", [])
    result["ai_summary"] = ai_report.get("summary", "")
    result["ai_needs"] = ai_report.get("ai_needs", [])
    result["recommended_services"] = ai_report.get("recommended_services", [])
    result["pitch_hook"] = ai_report.get("pitch_hook", "")
    result["call_script"] = ai_report.get("call_script", {})

    # Gaps & Opportunity Scoring
    gaps: List[str] = []
    score = 45
    if not result["has_chat_widget"]:
        gaps.append("No 24/7 AI Chat / Lead Capture widget detected (losing after-hours visitors)")
        score += 18
    if not result["has_booking_link"]:
        gaps.append("No instant self-serve booking calendar (Calendly/Cal.com) on homepage")
        score += 14
    if not result["has_whatsapp"]:
        gaps.append("No instant WhatsApp / SMS lead-response trigger")
        score += 8
    if not result["ad_pixels"]:
        gaps.append("No retargeting pixels (Meta/Google Ads) detected — zero retargeting funnel")
        score += 10
    if result["ttfb_ms"] > 1800:
        gaps.append(f"Slow server response ({result['ttfb_ms']}ms TTFB) hurting ad conversion rate")
        score += 7
    if result["reviews_found"]:
        gaps.append(f"Active review footprint ({len(result['reviews_found'])} listings found) — pitch AI Review & Reputation Automation")
        score += 5
    if len(missing_socials) >= 4:
        gaps.append(f"Missing presence on {', '.join(missing_socials[:4])} — AI content & social growth opportunity")
        score += 5
    if not gaps:
        gaps.append("Strong baseline stack — pitch advanced AI voice qualification & CRM reactivation")

    score = min(98, max(35, score))
    result["gaps"] = gaps
    result["opportunity_score"] = score
    result["tier"] = "HOT" if score >= 78 else ("WARM" if score >= 60 else "COLD")
    if score >= 82:
        result["revenue_leak"] = "$6,000 - $15,000 / mo"
    elif score >= 68:
        result["revenue_leak"] = "$3,000 - $7,500 / mo"
    else:
        result["revenue_leak"] = "$1,500 - $3,000 / mo"

    return result


def generate_audit_pdf(lead: Dict[str, Any], enrichment: Dict[str, Any]) -> str:
    AUDITS_DIR.mkdir(parents=True, exist_ok=True)
    slug = re.sub(r"[^a-z0-9]+", "_", (enrichment.get("domain") or lead.get("company") or "lead").lower()).strip("_") or "lead"
    out_path = AUDITS_DIR / f"{slug}_audit.pdf"

    pdf = FPDF()
    pdf.set_auto_page_break(auto=True, margin=15)
    pdf.add_page()

    # Header banner
    pdf.set_fill_color(15, 23, 42)
    pdf.rect(0, 0, 210, 38, "F")
    pdf.set_text_color(56, 189, 248)
    pdf.set_font("Helvetica", "B", 10)
    pdf.set_xy(14, 9)
    pdf.cell(0, 6, "AI GTM ENGINE v3  |  EXECUTIVE CONVERSION & DIGITAL FOOTPRINT AUDIT")

    pdf.set_text_color(255, 255, 255)
    pdf.set_font("Helvetica", "B", 18)
    pdf.set_xy(14, 17)
    pdf.cell(0, 10, _safe_ascii(lead.get("company", "Target Account")[:55]))

    pdf.set_font("Helvetica", "", 9)
    pdf.set_text_color(148, 163, 184)
    pdf.set_xy(14, 28)
    pdf.cell(0, 6, _safe_ascii(f"Website: {enrichment.get('url') or lead.get('website', 'N/A')}   |   Generated: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}"))

    # KPI Row
    kpis = [
        ("GTM SCORE", f"{enrichment.get('opportunity_score', 0)} / 100", (14, 165, 233)),
        ("LEAD TIER", str(enrichment.get("tier", "WARM")), (239, 68, 68) if enrichment.get("tier") == "HOT" else (245, 158, 11)),
        ("EST. REV LEAK", str(enrichment.get("revenue_leak", "N/A")), (16, 185, 129)),
        ("SPEED (TTFB)", f"{enrichment.get('ttfb_ms', 0)} ms", (99, 102, 241)),
    ]
    x = 14
    for label, val, rgb in kpis:
        pdf.set_fill_color(241, 245, 249)
        pdf.rect(x, 46, 43, 22, "F")
        pdf.set_fill_color(*rgb)
        pdf.rect(x, 46, 43, 2.5, "F")
        pdf.set_xy(x + 3, 50)
        pdf.set_font("Helvetica", "B", 7)
        pdf.set_text_color(100, 116, 139)
        pdf.cell(37, 4, label)
        pdf.set_xy(x + 3, 56)
        pdf.set_font("Helvetica", "B", 11)
        pdf.set_text_color(15, 23, 42)
        pdf.cell(37, 8, _safe_ascii(val))
        x += 46

    # Tech, Socials & Reviews Section
    pdf.set_xy(14, 76)
    pdf.set_font("Helvetica", "B", 12)
    pdf.set_text_color(15, 23, 42)
    pdf.cell(182, 8, "1. Technical, Social & Review Footprint", ln=True)
    pdf.set_x(14)
    pdf.set_font("Helvetica", "", 10)
    pdf.set_text_color(51, 65, 85)
    tech = ", ".join(enrichment.get("tech_stack") or []) or "Custom / Undetected"
    pixels = ", ".join(enrichment.get("ad_pixels") or []) or "None detected"
    socials_found = ", ".join((enrichment.get("socials") or {}).keys()) or "None detected"
    missing_soc = ", ".join(enrichment.get("missing_socials") or []) or "None"
    rev_count = len(enrichment.get("reviews_found") or [])
    pdf.multi_cell(
        182, 6,
        _safe_ascii(
            f"- Tech Stack: {tech}\n"
            f"- Ad / Analytics Pixels: {pixels}\n"
            f"- Social Media Found: {socials_found}  |  Missing: {missing_soc}\n"
            f"- Online Review Listings Found (Google/Yelp/Trustpilot): {rev_count}\n"
            f"- 24/7 AI Chat: {'Detected' if enrichment.get('has_chat_widget') else 'MISSING'}  |  "
            f"Booking: {'Detected' if enrichment.get('has_booking_link') else 'MISSING'}  |  "
            f"WhatsApp: {'Detected' if enrichment.get('has_whatsapp') else 'MISSING'}"
        ),
    )

    # Conversion Gaps
    pdf.ln(4)
    pdf.set_x(14)
    pdf.set_font("Helvetica", "B", 12)
    pdf.set_text_color(15, 23, 42)
    pdf.cell(182, 8, "2. High-Impact Conversion Gaps Identified", ln=True)
    pdf.set_font("Helvetica", "", 10)
    pdf.set_text_color(185, 28, 28)
    for idx, gap in enumerate((enrichment.get("gaps") or [])[:6], 1):
        pdf.set_x(14)
        pdf.multi_cell(182, 6, _safe_ascii(f"  {idx}. {gap}"))

    # Recommended AI Automation Roadmap
    pdf.ln(5)
    pdf.set_x(14)
    pdf.set_font("Helvetica", "B", 12)
    pdf.set_text_color(15, 23, 42)
    pdf.cell(182, 8, "3. Recommended 14-Day AI GTM Automation Plan", ln=True)
    pdf.set_x(14)
    pdf.set_font("Helvetica", "", 10)
    pdf.set_text_color(30, 41, 59)
    pdf.multi_cell(
        182, 6,
        _safe_ascii(
            "Phase 1 (Days 1-3): Deploy 24/7 AI Lead Qualifier + Instant Calendar Booking on homepage & WhatsApp.\n"
            "Phase 2 (Days 4-7): Connect CRM + automated 3-touch speed-to-lead SMS/Email & AI Review Replies.\n"
            "Phase 3 (Days 8-14): Activate Meta/Google retargeting pixel + AI database reactivation for dormant leads."
        ),
    )

    pdf.output(str(out_path))
    return f"/api/v3/media/audits/{out_path.name}"
