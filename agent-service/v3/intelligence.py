import asyncio
import html
import os
import re
import time
from typing import Any, Dict, List

import httpx

import auditor as _auditor
from .enricher import AD_PIXELS, BOOKING_SIGS, CHAT_SIGS, WHATSAPP_SIGS, clean_domain

GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")


async def scrape_site_context(website: str) -> str:
    """Extract clean visible text from the prospect's site to train their embedded AI Receptionist."""
    domain = clean_domain(website)
    if not domain:
        return ""
    url = website if website.startswith(("http://", "https://")) else f"https://{domain}"
    try:
        async with httpx.AsyncClient(
            timeout=10.0,
            follow_redirects=True,
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/124.0 Safari/537.36"},
        ) as client:
            r = await client.get(url)
            if r.status_code >= 400:
                return ""
            raw = r.text[:180_000]
    except Exception:
        return ""

    # Strip scripts, styles, nav noise
    cleaned = re.sub(r"<(script|style|noscript|svg)[^>]*>.*?</\1>", " ", raw, flags=re.I | re.S)
    cleaned = re.sub(r"<[^>]+>", " ", cleaned)
    cleaned = html.unescape(re.sub(r"\s+", " ", cleaned)).strip()
    return cleaned[:4200]


async def _quick_audit_competitor(item: Dict[str, Any]) -> Dict[str, Any]:
    url = item.get("website") or ""
    domain = clean_domain(url)
    comp = {
        "company": item.get("company") or domain,
        "domain": domain,
        "website": url,
        "reachable": False,
        "ttfb_ms": 0,
        "has_chat": False,
        "has_booking": False,
        "has_whatsapp": False,
        "ad_pixels": [],
        "social_count": 0,
    }
    if not url:
        return comp
    t0 = time.perf_counter()
    try:
        async with httpx.AsyncClient(
            timeout=9.0,
            follow_redirects=True,
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/124.0 Safari/537.36"},
        ) as client:
            r = await client.get(url)
            comp["ttfb_ms"] = int((time.perf_counter() - t0) * 1000)
            comp["reachable"] = r.status_code < 400
            body = r.text[:160_000]
            low = body.lower()
            comp["has_chat"] = any(s in low for s in CHAT_SIGS)
            comp["has_booking"] = any(s in low for s in BOOKING_SIGS)
            comp["has_whatsapp"] = any(s in low for s in WHATSAPP_SIGS)
            for name, pats in AD_PIXELS.items():
                if any(re.search(p, body, re.I) for p in pats):
                    comp["ad_pixels"].append(name)
            comp["social_count"] = sum(
                1 for pat in _auditor.SOCIAL_PATTERNS.values() if re.search(pat, body, re.I)
            )
    except Exception:
        pass
    return comp


async def detect_buying_triggers(lead: Dict[str, Any], enrichment: Dict[str, Any]) -> List[Dict[str, str]]:
    """High-Intent Buying Trigger Radar: Ad-Spend Bleeder, Hiring Signals, Reputation Velocity."""
    triggers: List[Dict[str, str]] = []
    pixels = enrichment.get("ad_pixels") or []
    has_paid_ads = any(p in ("Meta Pixel", "Google Ads", "TikTok Pixel", "LinkedIn Insight") for p in pixels)
    has_chat = bool(enrichment.get("has_chat_widget"))
    has_booking = bool(enrichment.get("has_booking_link"))

    if has_paid_ads and (not has_chat or not has_booking):
        triggers.append({
            "badge": "AD-SPEND BLEEDER",
            "severity": "CRITICAL",
            "title": "Paying for Ads Without Automated Lead Capture",
            "detail": f"Active ad tracking ({', '.join(pixels)}) detected, but missing {'24/7 chat' if not has_chat else ''}{' & ' if (not has_chat and not has_booking) else ''}{'instant booking' if not has_booking else ''}. Paid clicks are leaking after hours.",
        })
    elif not has_chat and not has_booking:
        triggers.append({
            "badge": "AFTER-HOURS LEAK",
            "severity": "HIGH",
            "title": "Zero Automated Conversion Funnel on Site",
            "detail": "Visitors arriving outside business hours have no AI qualifier or instant calendar to book.",
        })

    # Live Hiring / Growth Signal via Tavily
    company = (lead.get("company") or "").strip()
    location = (lead.get("location") or "").strip()
    if company and company.lower() not in ("contact", "contact us", "home"):
        try:
            jobs = await _auditor._tavily_search(
                f'"{company}" {location} hiring OR careers OR "front desk" OR receptionist OR sales',
                max_results=3,
            )
            if jobs:
                triggers.append({
                    "badge": "HIRING SIGNAL",
                    "severity": "HIGH",
                    "title": "Active Staffing / Growth Footprint Detected",
                    "detail": f"Found {len(jobs)} hiring/careers mentions (e.g., {jobs[0].get('title','')[:75]}). Strong budget & workflow automation fit.",
                })
        except Exception:
            pass

    reviews = enrichment.get("reviews_found") or []
    if len(reviews) >= 3:
        triggers.append({
            "badge": "REPUTATION VELOCITY",
            "severity": "MEDIUM",
            "title": f"{len(reviews)} Active Review Channels Need Automation",
            "detail": "Strong public review footprint across Google/Yelp/Trustpilot — ideal for automated AI review replies & referral reactivation.",
        })

    if int(enrichment.get("ttfb_ms") or 0) > 1500:
        triggers.append({
            "badge": "SLOW FUNNEL",
            "severity": "MEDIUM",
            "title": f"Slow Page Response ({enrichment.get('ttfb_ms')}ms TTFB)",
            "detail": "High latency increases bounce rate before visitors even see your offer.",
        })

    return triggers


async def run_competitor_xray(lead: Dict[str, Any], enrichment: Dict[str, Any]) -> Dict[str, Any]:
    """Find 2 real local competitors in the same niche & location and benchmark them side-by-side."""
    niche = (lead.get("niche") or "local business").strip()
    location = (lead.get("location") or "United States").strip()
    own_domain = clean_domain(lead.get("website") or lead.get("domain") or "")

    rivals: List[Dict[str, Any]] = []
    try:
        disc = await _auditor.discover_leads(niche=niche, location=location, limit=6)
        candidates = [
            c for c in (disc.get("leads") or [])
            if clean_domain(c.get("website") or c.get("domain") or "") != own_domain
        ][:2]
        if candidates:
            rivals = list(await asyncio.gather(*[_quick_audit_competitor(c) for c in candidates]))
    except Exception:
        pass

    # Build FOMO headline
    rivals_with_chat = sum(1 for r in rivals if r.get("has_chat"))
    rivals_with_ads = sum(1 for r in rivals if r.get("ad_pixels"))
    rivals_with_book = sum(1 for r in rivals if r.get("has_booking"))
    fomo_points = []
    if rivals_with_chat and not enrichment.get("has_chat_widget"):
        fomo_points.append(f"{rivals_with_chat} of {len(rivals)} nearby {niche} competitors already capture leads with live/AI chat.")
    if rivals_with_book and not enrichment.get("has_booking_link"):
        fomo_points.append(f"{rivals_with_book} local rival(s) offer instant online booking while your visitors wait for a callback.")
    if rivals_with_ads and not enrichment.get("ad_pixels"):
        fomo_points.append(f"{rivals_with_ads} competitor(s) run retargeting pixels to recapture bounced traffic.")
    if not fomo_points:
        fomo_points.append(f"Deploying 24/7 AI qualification + instant booking puts {lead.get('company')} ahead of local {niche} competitors in {location}.")

    # Also scrape site context for the live AI Receptionist sandbox + detect buying triggers
    site_context, triggers = await asyncio.gather(
        scrape_site_context(lead.get("website") or ""),
        detect_buying_triggers(lead, enrichment),
    )

    return {
        "competitors": rivals,
        "fomo_summary": " ".join(fomo_points),
        "buying_triggers": triggers,
        "site_context": site_context,
    }


async def chat_with_prospect_receptionist(
    lead: Dict[str, Any],
    user_message: str,
    history: List[Dict[str, str]],
) -> str:
    """Live AI Receptionist trained specifically on THIS prospect's website & services."""
    company = lead.get("company") or "our business"
    niche = lead.get("niche") or "service provider"
    location = lead.get("location") or ""
    phone = lead.get("phone") or ""
    website = lead.get("website") or ""
    enr = lead.get("enrichment") or {}
    site_context = (enr.get("site_context") or enr.get("ai_summary") or "")[:3200]

    sys_prompt = (
        f"You are the friendly, ultra-competent 24/7 AI Receptionist for {company} ({niche} in {location}). "
        f"Website: {website}. Phone: {phone or 'available on request'}.\n"
        f"REAL WEBSITE CONTEXT FOR {company}:\n{site_context or 'General local business services.'}\n\n"
        "RULES:\n"
        "1. Answer visitor questions naturally in 2-3 short sentences using ONLY facts from the context above (never invent fake prices or addresses).\n"
        "2. Always guide the visitor warmly toward booking an appointment or leaving their name & phone/email.\n"
        "3. Sound like a real top-tier front-desk concierge, not a robotic bot."
    )

    messages = [{"role": "system", "content": sys_prompt}]
    for h in (history or [])[-6:]:
        role = "assistant" if h.get("role") == "assistant" else "user"
        messages.append({"role": role, "content": str(h.get("content", ""))[:500]})
    messages.append({"role": "user", "content": user_message[:600]})

    api_key = os.getenv("GROQ_API_KEY", "").strip()
    if api_key and "your_" not in api_key.lower():
        try:
            async with httpx.AsyncClient(timeout=20.0) as client:
                r = await client.post(
                    "https://api.groq.com/openai/v1/chat/completions",
                    headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                    json={
                        "model": os.getenv("GROQ_MODEL", GROQ_MODEL),
                        "temperature": 0.4,
                        "max_tokens": 220,
                        "messages": messages,
                    },
                )
                if r.status_code == 200:
                    return r.json()["choices"][0]["message"]["content"].strip()
        except Exception:
            pass

    return (
        f"Hi! Thanks for reaching out to {company}. I'd love to help with that and get you scheduled right away — "
        f"what day and time works best for you, and what's the best phone number or email to send your confirmation?"
    )
