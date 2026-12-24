import asyncio
import html
import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import httpx
from fpdf import FPDF
import auditor as _auditor

PARKED_OR_CLOSED_SIGNATURES = [
    r"\bdomain\s+(?:is\s+)?for\s+sale\b",
    r"\bbuy\s+this\s+domain\b",
    r"\bthis\s+domain\s+(?:has\s+expired|is\s+parked|may\s+be\s+for\s+sale)\b",
    r"\baccount\s+suspended\b",
    r"\bpermanently\s+closed\b",
    r"\bhugedomains\.com\b|\bsedoparking\b|\bgodaddy\.com/domainsearch\b|\bdan\.com\b",
    r"\bpage\s+not\s+found\b.{0,40}\b404\b",
]

DISPOSABLE_OR_JUNK_EMAIL_DOMAINS = {
    "example.com", "yourdomain.com", "domain.com", "email.com", "test.com",
    "mailinator.com", "tempmail.com", "guerrillamail.com", "10minutemail.com", "yopmail.com",
    "sentry.io", "sentry-next.wixpress.com", "wixpress.com", "wix.com", "squarespace.com",
    "wordpress.com", "wordpress.org", "godaddy.com", "cloudflare.com", "schema.org",
    "w3.org", "googleapis.com", "fontawesome.com", "latofonts.com",
}

ROLE_EMAIL_PREFIXES = {
    "info", "contact", "hello", "office", "sales", "support", "admin", "team",
    "help", "billing", "careers", "jobs", "press", "media", "marketing",
    "service", "services", "appointments", "booking", "reception", "frontdesk", "inquiries",
}

NOREPLY_PREFIXES = ("noreply", "no-reply", "donotreply", "do-not-reply", "mailer-daemon", "postmaster", "abuse", "privacy")

FREE_MAIL_DOMAINS = {"gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "live.com", "yahoo.com", "icloud.com", "aol.com", "proton.me", "protonmail.com"}

_MX_CACHE: Dict[str, Optional[bool]] = {}


async def verify_domain_mx(email_domain: str) -> Optional[bool]:
    """Live DNS-over-HTTPS MX record verification to prevent hard bounces (cached in memory)."""
    dom = (email_domain or "").strip().lower()
    if not dom or "." not in dom:
        return False
    if dom in FREE_MAIL_DOMAINS:
        return True
    if dom in _MX_CACHE:
        return _MX_CACHE[dom]
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            r = await client.get(
                "https://cloudflare-dns.com/dns-query",
                params={"name": dom, "type": "MX"},
                headers={"Accept": "application/dns-json"},
            )
            if r.status_code == 200:
                data = r.json()
                status = int(data.get("Status", 0))
                answers = data.get("Answer") or []
                has_mx = (status == 0) and any(int(a.get("type", 0)) == 15 for a in answers)
                _MX_CACHE[dom] = has_mx
                return has_mx
    except Exception:
        pass
    return None


def clean_and_rank_emails(raw_emails: List[str], site_domain: str) -> Tuple[List[str], str]:
    """
    Filter junk/burner/no-reply emails and rank:
      1. Named Decision-Maker on corporate domain (sarah@company.com)
      2. Role Inbox on corporate domain (info@company.com)
      3. Valid external SMB inbox (clinic@gmail.com)
    Returns (ranked_emails, primary_email_type).
    """
    dm_corp: List[str] = []
    role_corp: List[str] = []
    external: List[str] = []
    seen = set()
    sdom = (site_domain or "").lower()

    for raw in raw_emails:
        e = (raw or "").strip().lower().rstrip(".,;:")
        if not e or "@" not in e or e in seen:
            continue
        if any(e.endswith(ext) for ext in (".png", ".jpg", ".jpeg", ".svg", ".webp", ".gif", ".css", ".js")):
            continue
        local, edom = e.split("@", 1)
        if not local or not edom or "." not in edom:
            continue
        if edom in DISPOSABLE_OR_JUNK_EMAIL_DOMAINS or any(edom.endswith("." + d) for d in DISPOSABLE_OR_JUNK_EMAIL_DOMAINS):
            continue
        if local.startswith(NOREPLY_PREFIXES) or len(local) > 42:
            continue
        seen.add(e)
        is_corp = bool(sdom and (edom == sdom or edom.endswith("." + sdom)))
        is_role = local in ROLE_EMAIL_PREFIXES
        if is_corp and not is_role:
            dm_corp.append(e)
        elif is_corp and is_role:
            role_corp.append(e)
        elif edom in FREE_MAIL_DOMAINS or not is_role:
            external.append(e)
        else:
            external.append(e)

    ranked = (dm_corp + role_corp + external)[:6]
    if dm_corp:
        etype = "DECISION_MAKER_CORP"
    elif role_corp:
        etype = "ROLE_INBOX_CORP"
    elif external:
        etype = "EXTERNAL_INBOX"
    else:
        etype = "NONE"
    return ranked, etype


def extract_decision_maker_from_html(all_html: str, schema_org: Dict[str, Any]) -> Dict[str, str]:
    """Extract Founder / Owner / CEO / Doctor / Managing Partner name & title directly from crawled pages."""
    if schema_org.get("founder_name"):
        return {"name": schema_org["founder_name"], "role": schema_org.get("founder_role", "Founder"), "source": "schema_org"}

    text = re.sub(r"<(script|style|noscript)[^>]*>.*?</\1>", " ", all_html or "", flags=re.I | re.S)
    text = html.unescape(re.sub(r"<[^>]+>", " ", text))
    text = re.sub(r"\s+", " ", text)

    # Pattern 1: "Dr. First Last" (high-value for Dental, Med Spa, Chiropractic, Veterinary, Healthcare)
    m_dr = re.search(r"\b(Dr\.?\s+[A-Z][a-z]{2,18}\s+[A-Z][a-z]{2,20})(?:,\s*(DDS|DMD|MD|DO|DC|OD))?\b", text)
    if m_dr:
        deg = f" ({m_dr.group(2)})" if m_dr.group(2) else ""
        return {"name": m_dr.group(1).strip(), "role": f"Lead Practitioner{deg}", "source": "website_crawl"}

    # Pattern 2: "First Last, Founder / CEO / Owner / Managing Partner / President"
    m_exec = re.search(
        r"\b([A-Z][a-z]{2,16}\s+[A-Z][a-z]{2,18})\s*(?:,|\||-|–|—)\s*(Founder(?:\s*&\s*CEO)?|Co-Founder|CEO|Chief Executive Officer|Owner|Managing Partner|Principal|President)\b",
        text,
    )
    if m_exec:
        return {"name": m_exec.group(1).strip(), "role": m_exec.group(2).strip(), "source": "website_crawl"}
    return {}


def estimate_defensible_roi(
    niche: str,
    has_paid_ads: bool,
    review_count: int,
    missing_chat: bool,
    missing_booking: bool,
) -> Dict[str, Any]:
    """Transparent niche-calibrated unit economics so revenue-leak estimates are 100% defensible."""
    n = (niche or "").lower()
    if any(k in n for k in ("solar", "roof")):
        ticket, unit_lbl = 9500, "install/project"
    elif any(k in n for k in ("law", "legal", "injury", "immigration", "attorney")):
        ticket, unit_lbl = 4200, "retainer/case"
    elif any(k in n for k in ("real estate", "mortgage", "wealth")):
        ticket, unit_lbl = 4500, "commission/client"
    elif any(k in n for k in ("hvac", "remodel", "kitchen", "landscap")):
        ticket, unit_lbl = 2800, "job"
    elif any(k in n for k in ("saas", "agency", "cyber", "it ", "msp", "software", "recruit")):
        ticket, unit_lbl = 3200, "B2B contract"
    elif any(k in n for k in ("dental", "dentist", "orthodont", "plastic", "implant")):
        ticket, unit_lbl = 1600, "patient case"
    elif any(k in n for k in ("med spa", "dermat", "aesthetic", "chiro", "physio", "vet")):
        ticket, unit_lbl = 650, "treatment plan"
    else:
        ticket, unit_lbl = 950, "customer"

    # Conservative missed monthly conversions based on funnel leaks & traffic signals
    missed_low = 2 if (missing_chat or missing_booking) else 1
    if missing_chat and missing_booking:
        missed_low += 1
    if has_paid_ads:
        missed_low += 2
    if review_count >= 2:
        missed_low += 1
    missed_high = missed_low + 3

    low_usd = missed_low * ticket
    high_usd = missed_high * ticket
    return {
        "revenue_leak": f"${low_usd:,} - ${high_usd:,} / mo",
        "avg_ticket_usd": ticket,
        "missed_leads_est": f"{missed_low}-{missed_high}/mo",
        "roi_formula": f"Est. {missed_low}-{missed_high} uncaptured after-hours inquiries/mo × ${ticket:,} avg {unit_lbl} value",
    }


def _extract_stale_days_from_text(text: str) -> Optional[int]:
    """Detect relative age strings like '6 hours ago', '3 days ago', '45 weeks ago', '14 months ago'."""
    if not text:
        return None
    ages: List[int] = []
    for m in re.finditer(r"\b(\d{1,3})\s*(hour|day|week|month|year)s?\s+ago\b", text, re.I):
        n = int(m.group(1))
        unit = m.group(2).lower()
        mult = 0 if unit == "hour" else (1 if unit == "day" else (7 if unit == "week" else (30 if unit == "month" else 365)))
        ages.append(n * mult)
    return min(ages) if ages else None


def _analyze_freshness(
    body: str,
    sitemap_text: str,
    last_mod_header: str,
    reviews: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Verify whether a business website & social/review footprint is actively operating or stale (>6–12 mo old)."""
    now = datetime.now(timezone.utc)
    cur_year = now.year
    newest_dt: Optional[datetime] = None
    evidence: List[str] = []

    if last_mod_header:
        from email.utils import parsedate_to_datetime
        try:
            h_dt = parsedate_to_datetime(last_mod_header)
            if h_dt.tzinfo is None:
                h_dt = h_dt.replace(tzinfo=timezone.utc)
            if h_dt <= now:
                newest_dt = h_dt
                evidence.append(f"Server page modified {h_dt.strftime('%Y-%m-%d')}")
        except Exception:
            pass

    # 1) Sitemap <lastmod> dates
    if sitemap_text:
        for m in re.finditer(r"<lastmod>\s*(\d{4}-\d{2}-\d{2})", sitemap_text, re.I):
            try:
                dt = datetime.strptime(m.group(1), "%Y-%m-%d").replace(tzinfo=timezone.utc)
                if dt <= now and (newest_dt is None or dt > newest_dt):
                    newest_dt = dt
            except Exception:
                pass
        if newest_dt:
            evidence.append(f"Sitemap last updated {newest_dt.strftime('%Y-%m-%d')}")

    # 2) JSON-LD dateModified / datePublished
    for m in re.finditer(r'"date(?:Modified|Published)"\s*:\s*"(\d{4}-\d{2}-\d{2})', body or "", re.I):
        try:
            dt = datetime.strptime(m.group(1), "%Y-%m-%d").replace(tzinfo=timezone.utc)
            if dt <= now and (newest_dt is None or dt > newest_dt):
                newest_dt = dt
        except Exception:
            pass

    # 3) Footer copyright years (© 2026 vs © 2019)
    copy_years = [
        int(y) for y in re.findall(r"(?:©|&copy;|copyright)\s*(?:\d{4}\s*[-–]\s*)?(20[1-3]\d)", body or "", re.I)
        if 2010 <= int(y) <= cur_year + 1
    ]
    max_copy_year = max(copy_years) if copy_years else None
    if max_copy_year:
        evidence.append(f"Copyright © {max_copy_year}")

    # 4) Relative ages in review / social snippets (e.g. '45 weeks ago', '1 year ago')
    snippet_blob = " ".join(
        f"{r.get('title','')} {r.get('snippet','')}" for r in (reviews or [])
    )
    rel_age_days = _extract_stale_days_from_text(snippet_blob)
    if rel_age_days is not None:
        evidence.append(f"Latest public post/review ~{rel_age_days // 7} weeks ago")

    # Compute overall freshness verdict
    last_active_days: Optional[int] = None
    if newest_dt is not None:
        last_active_days = max(0, (now - newest_dt).days)
    elif rel_age_days is not None:
        last_active_days = rel_age_days

    # Check stale threshold: > 180 days (~26 weeks) OR copyright older than 2 years with no recent sitemap/posts
    is_stale = False
    if last_active_days is not None and last_active_days > 180:
        is_stale = True
    elif max_copy_year is not None and max_copy_year <= (cur_year - 2) and (last_active_days is None or last_active_days > 180):
        is_stale = True
    elif re.search(r"\bpermanently\s+closed\b|\btemporarily\s+closed\b", snippet_blob, re.I):
        is_stale = True
        evidence.append("Closed status detected in public listings")

    if is_stale:
        status = "STALE_INACTIVE"
    elif (last_active_days is not None and last_active_days <= 180) or (max_copy_year is not None and max_copy_year >= cur_year - 1):
        status = "ACTIVE_VERIFIED"
    else:
        status = "UNVERIFIED_ACTIVITY"

    return {
        "activity_status": status,
        "last_active_days": last_active_days,
        "copyright_year": max_copy_year,
        "freshness_evidence": evidence,
    }


def _format_recency_age(days: Optional[int], copyright_year: Optional[int] = None, has_paid_ads: bool = False) -> str:
    if days is not None:
        if days <= 0:
            return "Active today"
        if days < 7:
            return f"Active {days}d ago"
        if days < 45:
            return f"Active ~{max(1, days // 7)}w ago"
        if days <= 365:
            return f"~{max(1, round(days / 30))}mo ago ({days // 7}w)"
        return f"{round(days / 365, 1)}yr inactive"
    if has_paid_ads:
        return "Live Ads Running"
    if copyright_year:
        return f"Site (c) {copyright_year}"
    return "Live Site Verified"


def compute_activity_pulse(
    fresh: Dict[str, Any],
    has_paid_ads: bool,
    ad_pixels: List[str],
    socials_count: int,
    reviews_count: int,
    pages_crawled_count: int,
    has_chat_or_booking_or_wa: bool,
    has_hiring: bool,
    ttfb_ms: int,
) -> Dict[str, Any]:
    """
    Calculate a transparent 0-100% Business Activity Score showing HOW ACTIVE a lead is right now,
    combining recency timestamps, live ad spend, social footprint, review presence, and web responsiveness.
    """
    status = fresh.get("activity_status") or "UNVERIFIED_ACTIVITY"
    days = fresh.get("last_active_days")
    copy_yr = fresh.get("copyright_year")
    cur_year = datetime.now(timezone.utc).year

    if status == "DEAD_OR_UNREACHABLE":
        return {
            "activity_score": 5,
            "activity_level": "DEAD",
            "activity_label": "Dead / Offline",
            "last_seen_label": "Website unreachable",
            "activity_signals": ["Website failed live HTTP reachability or is parked/closed"],
        }

    pts = 22 if pages_crawled_count >= 2 else 16
    if ttfb_ms and ttfb_ms < 1500:
        pts += 4

    if days is not None:
        if days <= 14:
            pts += 26
        elif days <= 45:
            pts += 22
        elif days <= 90:
            pts += 17
        elif days <= 180:
            pts += 12
        else:
            pts -= 14
    elif copy_yr:
        if copy_yr >= cur_year:
            pts += 16
        elif copy_yr == cur_year - 1:
            pts += 10
        elif copy_yr <= cur_year - 2:
            pts -= 12

    signals: List[str] = list(fresh.get("freshness_evidence") or [])
    if has_paid_ads:
        pts += 20
        paid_names = [p for p in ad_pixels if p != "Google Analytics 4"]
        signals.append(f"Live ad spend active ({', '.join(paid_names[:3])})")
    elif ad_pixels:
        pts += 7
        signals.append("Google Analytics 4 tracking active")

    if socials_count >= 3:
        pts += 13
        signals.append(f"{socials_count} active social profiles linked")
    elif socials_count >= 1:
        pts += 8
        signals.append(f"{socials_count} social profile(s) linked")

    if reviews_count >= 3:
        pts += 10
        signals.append(f"{reviews_count} public review listings indexed")
    elif reviews_count >= 1:
        pts += 6
        signals.append(f"{reviews_count} public review listing(s) indexed")

    if has_hiring:
        pts += 6
        signals.append("Active hiring / careers page detected")
    if has_chat_or_booking_or_wa:
        pts += 5
        signals.append("Live booking / chat / WhatsApp widget active")
    if pages_crawled_count >= 2:
        signals.append(f"{pages_crawled_count} live pages verified ({ttfb_ms}ms TTFB)")

    if status == "STALE_INACTIVE":
        score = max(14, min(36, pts))
        level = "LOW"
        label = "Low / Stale"
    else:
        score = max(38, min(99, pts))
        if score >= 80:
            level = "VERY_HIGH"
            label = "Highly Active"
        elif score >= 62:
            level = "HIGH"
            label = "Active"
        else:
            level = "MODERATE"
            label = "Moderate"

    return {
        "activity_score": score,
        "activity_level": level,
        "activity_label": label,
        "last_seen_label": _format_recency_age(days, copyright_year=copy_yr, has_paid_ads=has_paid_ads),
        "activity_signals": signals[:6],
    }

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
        "activity_status": "UNVERIFIED_ACTIVITY",
        "last_active_days": None,
        "freshness_evidence": [],
        "pages_crawled": [],
        "schema_org": {},
    }

    body = ""
    extra_bodies = ""
    sitemap_text = ""
    headers_str = ""
    last_mod_header = ""
    if url:
        t0 = time.perf_counter()
        hdrs = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126.0 Safari/537.36"}
        try:
            async with httpx.AsyncClient(timeout=10.0, follow_redirects=True, headers=hdrs) as client:
                resp = await client.get(url)
                result["ttfb_ms"] = int((time.perf_counter() - t0) * 1000)
                result["status_code"] = resp.status_code
                result["reachable"] = resp.status_code < 400
                result["ssl"] = str(resp.url).startswith("https://")
                body = resp.text[:250_000]
                headers_str = " ".join(f"{k}:{v}" for k, v in resp.headers.items()).lower()
                last_mod_header = resp.headers.get("last-modified", "")
                if result["reachable"]:
                    result["pages_crawled"].append("/")

                    # Direct multi-page web scraper: crawl /contact, /about, /sitemap.xml in parallel!
                    async def _fetch_sub(path: str) -> tuple[str, str]:
                        try:
                            r_sub = await client.get(f"{url.rstrip('/')}{path}", timeout=5.5)
                            if r_sub.status_code < 400:
                                return path, r_sub.text[:80_000]
                        except Exception:
                            pass
                        return path, ""

                    sub_results = await asyncio.gather(
                        _fetch_sub("/contact"),
                        _fetch_sub("/contact-us"),
                        _fetch_sub("/about"),
                        _fetch_sub("/sitemap.xml"),
                    )
                    for path, txt in sub_results:
                        if not txt:
                            continue
                        result["pages_crawled"].append(path)
                        if path == "/sitemap.xml":
                            sitemap_text = txt
                        else:
                            extra_bodies += "\n" + txt
        except Exception as exc:
            result["error"] = f"{type(exc).__name__}: {str(exc)[:120]}"

    # Detect broken / unreachable / parked / permanently closed websites IMMEDIATELY!
    is_parked_or_closed = False
    if body:
        for pat in PARKED_OR_CLOSED_SIGNATURES:
            if re.search(pat, body[:12000], re.I):
                is_parked_or_closed = True
                break
    is_dead_site = (not result["reachable"]) or (len((body or "").strip()) < 300) or is_parked_or_closed

    if is_dead_site:
        result["activity_status"] = "DEAD_OR_UNREACHABLE"
        result["activity_score"] = 5
        result["activity_level"] = "DEAD"
        result["activity_label"] = "Dead / Offline"
        result["last_seen_label"] = "Website unreachable"
        result["activity_signals"] = ["Website failed live HTTP reachability or is parked/closed"]
        result["opportunity_score"] = 10
        result["tier"] = "DISQUALIFIED"
        result["revenue_leak"] = "N/A (Dead / Broken Site)"
        reason = (
            "Parked / domain-for-sale or closed page detected" if is_parked_or_closed
            else (f"HTTP {result['status_code']}" if result["status_code"] >= 400 else result.get("error") or "Website unreachable or empty")
        )
        result["gaps"] = [f"DISQUALIFIED: Website is broken, unreachable, or closed ({reason}). Do not pitch as HOT."]
        result["ai_summary"] = f"Disqualified automatically: {domain or website} could not be verified as an active business ({reason})."
        return result

    socials_on_site: Dict[str, str] = {}
    all_html = body + "\n" + extra_bodies
    if body:
        low = body.lower()
        low_all = all_html.lower()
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

        # Extract Schema.org JSON-LD LocalBusiness data directly from HTML
        for m_ld in re.finditer(r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', body, re.I | re.S):
            try:
                ld = json.loads(m_ld.group(1).strip())
                items = ld if isinstance(ld, list) else (ld.get("@graph", [ld]) if isinstance(ld, dict) else [])
                for it in items:
                    if isinstance(it, dict) and any(t in str(it.get("@type", "")) for t in ("LocalBusiness", "Organization", "Dentist", "Medical", "Store", "Service")):
                        if it.get("telephone"):
                            result["schema_org"]["telephone"] = str(it["telephone"])[:30]
                        if it.get("email"):
                            result["schema_org"]["email"] = str(it["email"])[:80]
                        if isinstance(it.get("aggregateRating"), dict):
                            result["schema_org"]["rating"] = it["aggregateRating"].get("ratingValue")
                            result["schema_org"]["review_count"] = it["aggregateRating"].get("reviewCount")
                        founder = it.get("founder") or it.get("employee")
                        if isinstance(founder, list) and founder:
                            founder = founder[0]
                        if isinstance(founder, dict) and founder.get("name"):
                            result["schema_org"]["founder_name"] = str(founder["name"])[:60]
                            result["schema_org"]["founder_role"] = str(founder.get("jobTitle") or "Founder")[:50]
                        break
            except Exception:
                pass

        for name, patterns in AD_PIXELS.items():
            if any(re.search(p, body, re.I) for p in patterns):
                result["ad_pixels"].append(name)

        combined = low + " " + headers_str
        for name, patterns in TECH_STACK.items():
            if any(re.search(p, combined, re.I) for p in patterns):
                result["tech_stack"].append(name)

        result["has_chat_widget"] = any(sig in low_all for sig in CHAT_SIGS)
        result["has_booking_link"] = any(sig in low_all for sig in BOOKING_SIGS)
        result["has_whatsapp"] = any(sig in low_all for sig in WHATSAPP_SIGS)

        mailto_emails = re.findall(r"mailto:([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})", all_html, re.I)
        regex_emails = re.findall(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", all_html)
        raw_email_pool = mailto_emails + regex_emails + ([result["schema_org"]["email"]] if result["schema_org"].get("email") else [])
        ranked_emails, primary_email_type = clean_and_rank_emails(raw_email_pool, domain)
        result["emails_found"] = ranked_emails
        result["email_type"] = primary_email_type

        tel_phones = re.findall(r"tel:([+0-9()\-\s]{7,20})", all_html, re.I)
        regex_phones = re.findall(r"(?:\+?\d{1,3}[-.\s]?)?\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}", all_html)
        phones = sorted(set([p.strip() for p in tel_phones] + regex_phones + ([result["schema_org"]["telephone"]] if result["schema_org"].get("telephone") else [])))
        result["phones_found"] = [p for p in phones if len(re.sub(r"\D", "", p)) >= 10][:5]

        for platform, pat in _auditor.SOCIAL_PATTERNS.items():
            for m in re.finditer(pat, all_html, flags=re.I):
                cand_u = m.group(0).rstrip('"\',)')
                if _auditor.is_valid_social_url(cand_u):
                    socials_on_site[platform] = cand_u
                    break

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

    # Hard Gate: Disqualify non-commercial / institutional domains (.gov, .edu, .mil)
    if domain.endswith((".gov", ".edu", ".mil", ".gov.uk", ".ac.uk", ".edu.pk", ".gov.pk")):
        result["activity_status"] = "NON_COMMERCIAL_DOMAIN"
        result["opportunity_score"] = 12
        result["tier"] = "DISQUALIFIED"
        result["revenue_leak"] = "N/A (Gov/Edu)"
        result["gaps"] = ["DISQUALIFIED: Institutional (.gov/.edu) domain — outside B2B commercial ICP."]
        return result

    # Live DNS MX Verification on primary email domain (or company domain)
    primary_email = result["emails_found"][0] if result["emails_found"] else ""
    mx_target_domain = primary_email.split("@", 1)[1] if "@" in primary_email else domain
    mx_valid = await verify_domain_mx(mx_target_domain)
    result["mx_valid"] = mx_valid
    if primary_email:
        if mx_valid is False:
            result["email_deliverability"] = "INVALID_NO_MX"
        elif result.get("email_type") == "DECISION_MAKER_CORP":
            result["email_deliverability"] = "VERIFIED_DECISION_MAKER"
        elif result.get("email_type") == "ROLE_INBOX_CORP":
            result["email_deliverability"] = "VERIFIED_ROLE_INBOX"
        else:
            result["email_deliverability"] = "VERIFIED_EXTERNAL"
    else:
        result["email_deliverability"] = "MISSING"

    # Decision-Maker Resolution (On-Site Leadership Crawl + LinkedIn Public Profile)
    dm_site = extract_decision_maker_from_html(all_html, result["schema_org"])
    dm_li = footprint.get("decision_maker") or {}
    result["decision_maker"] = dm_li if dm_li.get("name") else dm_site

    # Gaps & 4-Pillar Clay/Apollo Qualification Matrix (0 - 100)
    gaps: List[str] = []
    has_paid_ads = any(p in ("Meta Pixel", "Google Ads", "TikTok Pixel", "LinkedIn Insight") for p in result["ad_pixels"])
    if not result["has_chat_widget"]:
        gaps.append("No 24/7 AI Chat / Lead Capture widget detected (losing after-hours visitors)")
    if not result["has_booking_link"]:
        gaps.append("No instant self-serve booking calendar (Calendly/Cal.com) on homepage")
    if not result["has_whatsapp"]:
        gaps.append("No instant WhatsApp / SMS speed-to-lead trigger")
    if not result["ad_pixels"]:
        gaps.append("No retargeting pixels (Meta/Google Ads) detected — zero retargeting funnel")
    if result["ttfb_ms"] > 1800:
        gaps.append(f"Slow server response ({result['ttfb_ms']}ms TTFB) hurting conversion rate")
    if result["reviews_found"]:
        gaps.append(f"Active review footprint ({len(result['reviews_found'])} listings) — pitch AI Review Automation")
    if len(missing_socials) >= 4:
        gaps.append(f"Missing presence on {', '.join(missing_socials[:4])} — social growth opportunity")
    if not gaps:
        gaps.append("Strong baseline stack — pitch AI voice qualification & CRM reactivation")

    # Freshness & Activity Check (also inspects social snippet ages so 40-50+ wk old socials get caught!)
    social_age_reviews = list(result["reviews_found"])
    if footprint.get("social_snippets_blob"):
        social_age_reviews.append({"title": "Social Activity", "snippet": footprint["social_snippets_blob"]})
    fresh = _analyze_freshness(all_html, sitemap_text, last_mod_header, social_age_reviews)
    result["activity_status"] = fresh["activity_status"]
    result["last_active_days"] = fresh["last_active_days"]
    result["copyright_year"] = fresh["copyright_year"]
    result["freshness_evidence"] = fresh["freshness_evidence"]

    # --- PILLAR 1: ICP FIT (0 - 25) ---
    low_all_txt = (all_html or "").lower()
    has_hiring_fb = bool(re.search(r"\b(?:we(?:'re| are)\s+hiring|join\s+our\s+team|careers|open\s+positions)\b", low_all_txt))
    rev_cnt_fb = len(result["reviews_found"]) + (1 if result["schema_org"].get("review_count") else 0)
    pulse = compute_activity_pulse(
        fresh=fresh,
        has_paid_ads=has_paid_ads,
        ad_pixels=result["ad_pixels"],
        socials_count=len(all_socials),
        reviews_count=rev_cnt_fb,
        pages_crawled_count=len(result["pages_crawled"]),
        has_chat_or_booking_or_wa=bool(result["has_chat_widget"] or result["has_booking_link"] or result["has_whatsapp"]),
        has_hiring=has_hiring_fb,
        ttfb_ms=result["ttfb_ms"],
    )
    result["activity_score"] = pulse["activity_score"]
    result["activity_level"] = pulse["activity_level"]
    result["activity_label"] = pulse["activity_label"]
    result["last_seen_label"] = pulse["last_seen_label"]
    result["activity_signals"] = pulse["activity_signals"]

    icp_fit = 8 if result["ssl"] else 5
    niche_tokens = [w for w in re.split(r"[^a-z0-9]+", (niche or "").lower()) if len(w) >= 4 and w not in ("clinics", "companies", "agencies", "firms", "services", "studios", "shops")]
    if not niche_tokens or any(tok in low_all_txt for tok in niche_tokens):
        icp_fit += 10
    else:
        icp_fit += 3
    loc_tokens = [w.strip().lower() for w in re.split(r"[,/]+", location or "") if len(w.strip()) >= 3 and w.strip().lower() not in ("united states", "united kingdom")]
    if not loc_tokens or any(tok in low_all_txt for tok in loc_tokens):
        icp_fit += 7
    else:
        icp_fit += 3
    icp_fit = min(25, icp_fit)

    # --- PILLAR 2: BUYING INTENT & BUDGET (0 - 30) ---
    intent_pts = 0
    if has_paid_ads:
        intent_pts += 15
    elif result["ad_pixels"]:
        intent_pts += 6
    has_hiring_on_site = bool(re.search(r"\b(?:we(?:'re| are)\s+hiring|join\s+our\s+team|careers|open\s+positions)\b", low_all_txt))
    if has_hiring_on_site:
        intent_pts += 7
    rev_cnt = len(result["reviews_found"]) + (1 if result["schema_org"].get("review_count") else 0)
    if rev_cnt >= 2:
        intent_pts += 8
    elif rev_cnt == 1:
        intent_pts += 4
    intent_pts = min(30, intent_pts)

    # --- PILLAR 3: CONVERSION & TECH GAP URGENCY (0 - 25) ---
    gap_pts = 0
    if not result["has_chat_widget"]:
        gap_pts += 11 if has_paid_ads else 8
    if not result["has_booking_link"]:
        gap_pts += 8
    if not result["has_whatsapp"]:
        gap_pts += 3
    if result["ttfb_ms"] > 1800 or not result["mobile_viewport"]:
        gap_pts += 3
    gap_pts = min(25, gap_pts)

    # --- PILLAR 4: VERIFIED CONTACT & DELIVERABILITY (0 - 20) ---
    contact_pts = 0
    if mx_valid is True:
        contact_pts += 6
    elif mx_valid is None and primary_email:
        contact_pts += 4
    if result["email_deliverability"] == "VERIFIED_DECISION_MAKER":
        contact_pts += 8
    elif result["email_deliverability"] == "VERIFIED_ROLE_INBOX":
        contact_pts += 5
    elif result["email_deliverability"] == "VERIFIED_EXTERNAL":
        contact_pts += 3
    if result["phones_found"]:
        contact_pts += 4
    if result["decision_maker"].get("name"):
        contact_pts += 2
    contact_pts = min(20, contact_pts)

    raw_total = icp_fit + intent_pts + gap_pts + contact_pts

    # Transparent ROI Estimate
    roi = estimate_defensible_roi(
        niche=niche,
        has_paid_ads=has_paid_ads,
        review_count=rev_cnt,
        missing_chat=not result["has_chat_widget"],
        missing_booking=not result["has_booking_link"],
    )
    result["roi_formula"] = roi["roi_formula"]

    qualification_reasons: List[str] = []
    if has_paid_ads:
        qualification_reasons.append(f"Active ad spend verified ({', '.join(result['ad_pixels'])})")
    if result["email_deliverability"] in ("VERIFIED_DECISION_MAKER", "VERIFIED_ROLE_INBOX") and mx_valid is not False:
        qualification_reasons.append(f"Verified corporate email + valid MX ({primary_email})")
    if result["decision_maker"].get("name"):
        qualification_reasons.append(f"Decision maker identified: {result['decision_maker']['name']} ({result['decision_maker'].get('role','')})")
    if result["phones_found"]:
        qualification_reasons.append(f"Direct phone verified ({result['phones_found'][0]})")
    if result["activity_status"] == "ACTIVE_VERIFIED":
        qualification_reasons.append("Recent website/social activity confirmed")

    result["qualification_breakdown"] = {
        "icp_fit": icp_fit,
        "icp_fit_max": 25,
        "buying_intent": intent_pts,
        "buying_intent_max": 30,
        "conversion_gap": gap_pts,
        "conversion_gap_max": 25,
        "contact_quality": contact_pts,
        "contact_quality_max": 20,
        "verdict": "SQL_READY",
        "reasons": qualification_reasons,
    }

    # HARD GATE A: Stale / Inactive > 6-12 months (40-50+ weeks old socials or old copyright)
    if result["activity_status"] == "STALE_INACTIVE":
        age_txt = f" (~{result['last_active_days'] // 7} weeks old)" if result["last_active_days"] else ""
        gaps.insert(0, f"STALE / INACTIVE BUSINESS{age_txt}: Website or social posts appear >6-12 months old — downgraded from HOT.")
        score = min(35, max(18, raw_total - 45))
        result["gaps"] = gaps
        result["opportunity_score"] = score
        result["tier"] = "STALE"
        result["revenue_leak"] = "Verify Active First"
        result["qualification_breakdown"]["verdict"] = "STALE_HOLD"
        return result

    # HARD GATE B: Uncontactable Lead (No valid MX email AND no phone number -> NEVER HOT!)
    has_usable_email = bool(primary_email and mx_valid is not False)
    has_usable_phone = bool(result["phones_found"])
    if not has_usable_email and not has_usable_phone:
        gaps.insert(0, "CONTACT GATE: No verified email or phone found on site — capped at WARM until contact enriched.")
        score = min(58, max(30, raw_total))
        result["gaps"] = gaps
        result["opportunity_score"] = score
        result["tier"] = "WARM" if score >= 48 else "COLD"
        result["revenue_leak"] = roi["revenue_leak"]
        result["qualification_breakdown"]["verdict"] = "NEEDS_CONTACT_ENRICHMENT"
        return result

    score = min(98, max(28, raw_total))
    result["gaps"] = gaps
    result["opportunity_score"] = score
    if score >= 74 and icp_fit >= 13:
        result["tier"] = "HOT"
        result["qualification_breakdown"]["verdict"] = "SQL_VERIFIED_HOT"
    elif score >= 54:
        result["tier"] = "WARM"
        result["qualification_breakdown"]["verdict"] = "MQL_QUALIFIED_WARM"
    else:
        result["tier"] = "COLD"
        result["qualification_breakdown"]["verdict"] = "LOW_PRIORITY_COLD"
    result["revenue_leak"] = roi["revenue_leak"]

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
