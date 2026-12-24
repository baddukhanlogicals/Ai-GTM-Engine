import os
import re
import json
import html
from urllib.parse import urlparse, quote_plus
from typing import Dict, Any, List, Optional
import httpx

GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()
TAVILY_API_KEY = os.getenv("TAVILY_API_KEY", "").strip()
GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b").strip()

SOCIAL_PATTERNS = {
    "linkedin": r"https?://(?:www\.)?linkedin\.com/(?:company|in)/[A-Za-z0-9._\-/%]+",
    "instagram": r"https?://(?:www\.)?instagram\.com/[A-Za-z0-9._\-]+",
    "facebook": r"https?://(?:www\.)?facebook\.com/[A-Za-z0-9._\-]+",
    "youtube": r"https?://(?:www\.)?youtube\.com/(?:@|channel/|c/|user/)[A-Za-z0-9._\-]+",
    "tiktok": r"https?://(?:www\.)?tiktok\.com/@[A-Za-z0-9._\-]+",
    "x": r"https?://(?:www\.)?(?:twitter\.com|x\.com)/[A-Za-z0-9._\-]+",
}

CHAT_SIGNATURES = [
    "intercom", "drift", "tidio", "crisp.chat", "tawk.to", "livechatinc",
    "zendesk", "hubspot", "hs-scripts", "botpress", "voiceflow", "chatbase",
    "manychat", "freshchat", "olark", "smartsupp", "jivochat"
]

BOOKING_SIGNATURES = [
    "calendly.com", "acuityscheduling", "mindbody", "squareup.com/appointments",
    "setmore.com", "fresha.com", "booksy.com", "cal.com", "youcanbook.me",
    "vagaro.com", "zocdoc.com", "opentable.com", "resy.com"
]

WHATSAPP_SIGNATURES = ["wa.me/", "api.whatsapp.com", "whatsapp.com/send"]


JUNK_SOCIAL_HANDLES = {
    "wix", "squarespace", "wordpress", "godaddy", "elementor", "webflow", "shopify",
    "sharer", "share", "intent", "home", "explore", "reel", "reels", "p", "watch",
    "hashtag", "login", "signup", "privacy", "terms", "help", "about", "company", "in",
}


def is_valid_social_url(url: str) -> bool:
    u = (url or "").strip().rstrip("/")
    if not u or len(u) < 18:
        return False
    tail = u.split("/")[-1].split("?")[0].lower().lstrip("@")
    if not tail or tail in JUNK_SOCIAL_HANDLES or len(tail) < 2:
        return False
    if any(bad in u.lower() for bad in ("/sharer", "intent/tweet", "wix.com", "wordpress.com", "squarespace")):
        return False
    return True


def _extract_person_from_linkedin_title(title: str, company: str) -> Optional[Dict[str, str]]:
    """Parse 'Dr. Sarah Jenkins - Founder & Lead Dentist - Lumina Dental | LinkedIn'."""
    clean = re.sub(r"\s*\|\s*LinkedIn.*$", "", title or "", flags=re.I).strip()
    parts = [p.strip() for p in re.split(r"\s+[-–—]\s+", clean) if p.strip()]
    if not parts:
        return None
    cand_name = parts[0]
    if not re.match(r"^(?:Dr\.?\s+)?[A-Z][a-zA-Z'.\-]+\s+[A-Z][a-zA-Z'.\-]+(?:\s+[A-Z][a-zA-Z'.\-]+)?$", cand_name):
        return None
    if company and cand_name.lower() == company.lower():
        return None
    role = parts[1][:70] if len(parts) >= 2 else "Decision Maker"
    return {"name": cand_name, "role": role}


GENERIC_TITLES = {
    "contact", "contact us", "home", "homepage", "welcome", "about", "about us",
    "index", "services", "our services", "book now", "appointment", "appointments",
    "blog", "news", "faq", "pricing", "locations", "team", "our team", "login",
}


def _humanize_domain(domain: str) -> str:
    stem = (domain or "").split(".")[0]
    parts = [p for p in re.split(r"[-_]+", stem) if p]
    return " ".join(p.capitalize() for p in parts) if parts else domain


def _is_generic_seo_or_location_name(candidate: str, location: str = "", niche: str = "") -> bool:
    low = (candidate or "").strip().lower()
    if not low or low in GENERIC_TITLES:
        return True
    loc_parts = {p.strip().lower() for p in re.split(r"[,/]+", location or "") if p.strip()}
    if low in loc_parts:
        return True
    # Reject bare "City, ST" like "New York, NY" or "Austin, TX"
    if re.match(r"^[a-z .'-]+,\s*[a-z]{2,3}$", low):
        return True
    # Reject generic SEO category phrases like "Dentists in New York, NY" or "Best Dental Clinics Near..."
    if re.match(r"^(?:best\s+|top\s+|local\s+|affordable\s+|trusted\s+|find\s+)?[a-z0-9 &/'-]{3,40}\s+(?:in|near|around|serving)\s+[a-z0-9 ,.'-]+$", low):
        return True
    if niche and low == niche.strip().lower():
        return True
    return False


def _clean_company_name(title: str, domain: str, location: str = "", niche: str = "") -> str:
    raw = (title or "").strip()
    if raw.lower().startswith(("http://", "https://")):
        return _humanize_domain(domain)[:80]
    segments = [s.strip() for s in re.split(r"\s[\|\-–—:]\s", raw) if s.strip()]
    for seg in segments:
        cleaned = re.sub(r"^(?:contact\s+us\s*[-:|]?\s*|contact\s+|about\s+us\s*[-:|]?\s*|welcome\s+to\s+)", "", seg, flags=re.I).strip()
        if cleaned and len(cleaned) >= 3 and not _is_generic_seo_or_location_name(cleaned, location=location, niche=niche):
            return cleaned[:80]
    return _humanize_domain(domain)[:80]


def _clean_domain(url_or_domain: str) -> str:
    raw = (url_or_domain or "").strip()
    if not raw:
        return ""
    if not raw.startswith(("http://", "https://")):
        raw = "https://" + raw
    parsed = urlparse(raw)
    host = (parsed.netloc or "").lower()
    return host[4:] if host.startswith("www.") else host


async def _tavily_search(query: str, max_results: int = 5) -> List[Dict[str, Any]]:
    api_key = os.getenv("TAVILY_API_KEY", TAVILY_API_KEY).strip()
    if not api_key:
        return []
    payload = {
        "api_key": api_key,
        "query": query,
        "search_depth": "basic",
        "max_results": max_results,
        "include_answer": False,
    }
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            r = await client.post("https://api.tavily.com/search", json=payload)
            if r.status_code == 200:
                return r.json().get("results", []) or []
    except Exception:
        pass
    return []


async def _direct_ddg_scrape(query: str, max_results: int = 12) -> List[Dict[str, Any]]:
    """Direct zero-API Python web scraper using DuckDuckGo HTML search."""
    from urllib.parse import parse_qs, unquote
    results: List[Dict[str, Any]] = []
    try:
        async with httpx.AsyncClient(
            timeout=12.0,
            follow_redirects=True,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
                "Accept-Language": "en-US,en;q=0.9",
            },
        ) as client:
            r = await client.post("https://html.duckduckgo.com/html/", data={"q": query})
            if r.status_code != 200:
                return []
            body = r.text
            blocks = re.findall(
                r'<a[^>]+class="result__a"[^>]+href="([^"]+)"[^>]*>(.*?)</a>.*?(?:<a[^>]+class="result__snippet"[^>]*>(.*?)</a>|<div[^>]+class="result__snippet"[^>]*>(.*?)</div>)?',
                body,
                flags=re.I | re.S,
            )
            for raw_href, raw_title, snip1, snip2 in blocks[:max_results]:
                href = html.unescape(raw_href)
                if "uddg=" in href:
                    qs = parse_qs(urlparse(href).query)
                    href = unquote(qs.get("uddg", [href])[0])
                if not href.startswith(("http://", "https://")):
                    continue
                title = html.unescape(re.sub(r"<[^>]+>", "", raw_title)).strip()
                snippet = html.unescape(re.sub(r"<[^>]+>", "", snip1 or snip2 or "")).strip()
                results.append({"url": href, "title": title, "content": snippet, "source": "direct_scraper"})
    except Exception:
        pass
    return results


async def discover_leads(
    niche: str,
    location: str,
    limit: int = 10,
    mode: str = "hybrid",
) -> Dict[str, Any]:
    """
    Hybrid & Direct Web Scraper lead discovery (supports 1 to 1,000 leads):
    - mode='scrape_only': 100% Direct Python Web Scraper (zero paid search APIs).
    - mode='hybrid': Runs Direct Python Web Scraper + Tavily in parallel for maximum real business coverage.
    - Automatically filters out directories, aggregators, and permanently-closed businesses.
    """
    import asyncio as _asyncio

    limit = max(1, min(limit, 1000))
    blocked_domains = {
        "yelp.com", "tripadvisor.com", "yellowpages.com", "bbb.org", "angi.com",
        "thumbtack.com", "clutch.co", "trustpilot.com", "facebook.com", "instagram.com",
        "linkedin.com", "youtube.com", "tiktok.com", "reddit.com", "wikipedia.org",
        "glassdoor.com", "indeed.com", "mapquest.com", "foursquare.com", "expertise.com",
        "bark.com", "yell.com", "checkatrade.com", "houzz.com", "zocdoc.com",
        "healthgrades.com", "webmd.com", "google.com", "bing.com", "yahoo.com",
        "apple.com", "amazon.com", "pinterest.com", "x.com", "twitter.com",
        "forbes.com", "bloomberg.com", "medium.com", "quora.com", "maptons.com",
        "nextdoor.com", "manta.com", "superpages.com", "chamberofcommerce.com",
        "substack.com", "github.com", "wordpress.org", "wix.com", "squarespace.com",
        "godaddy.com", "blogspot.com", "linktr.ee", "eventbrite.com", "meetup.com",
        "craigslist.org", "nytimes.com", "bbc.com", "cnn.com", "patch.com",
        "timeout.com", "thrillist.com", "groupon.com", "coursera.org", "udemy.com",
        "webflow.io", "webflow.com", "framer.website", "framer.ai", "framer.app",
        "netlify.app", "vercel.app", "github.io", "pages.dev", "herokuapp.com",
        "onrender.com", "wixsite.com", "wordpress.com", "themeforest.net", "dribbble.com",
    }

    base_modifiers = [
        f'{niche} in {location} official website contact',
        f'best {niche} "{location}" phone email',
        f'top rated {niche} {location} book appointment',
        f'local {niche} near {location} website',
        f'licensed {niche} {location} services quote',
        f'affordable {niche} {location} reviews contact',
        f'trusted {niche} specialists in {location}',
        f'leading {niche} company {location} about us',
        f'{niche} {location} downtown north south east west',
        f'independent {niche} {location} schedule consultation',
        f'family owned {niche} in {location}',
        f'boutique {niche} {location} official site',
        f'emergency {niche} {location} contact number',
        f'commercial {niche} {location} request quote',
        f'residential {niche} {location} free estimate',
        f'modern {niche} {location} services pricing',
        f'certified {niche} {location} team contact',
        f'premium {niche} {location} client reviews',
        f'new {niche} clinic agency office {location}',
        f'{niche} provider directory {location} .com',
    ]

    # Expand with A-Z/regional queries when requesting large batches (100 - 1,000)
    queries = list(base_modifiers)
    if limit > 50:
        sub_areas = ["central", "north", "south", "east", "west", "midtown", "uptown", "suburbs", "metro", "greater"]
        for area in sub_areas:
            queries.append(f'{niche} {area} {location} official website')
            queries.append(f'best {niche} {area} {location} contact')
    if limit > 200:
        for ch in "abcdefghijlmnprstw":
            queries.append(f'{niche} {location} "{ch}" services website')

    per_query_max = 20 if limit > 20 else 10
    batch_size = 5 if limit > 20 else 2
    max_queries = min(len(queries), 2 if limit <= 10 else (6 if limit <= 30 else (18 if limit <= 150 else 58)))
    selected_queries = queries[:max_queries]

    found: Dict[str, Dict[str, Any]] = {}
    empty_batches = 0

    for start in range(0, len(selected_queries), batch_size):
        batch = selected_queries[start:start + batch_size]
        before_count = len(found)
        tasks = []
        for q in batch:
            tasks.append(_direct_ddg_scrape(q, max_results=per_query_max))
            if mode != "scrape_only":
                tasks.append(_tavily_search(q, max_results=per_query_max))
        batch_results = await _asyncio.gather(*tasks, return_exceptions=True)
        for results in batch_results:
            if not isinstance(results, list):
                continue
            for item in results:
                url = item.get("url", "")
                domain = _clean_domain(url)
                if not domain or domain in blocked_domains:
                    continue
                if domain.endswith((".gov", ".edu", ".mil", ".gov.uk", ".ac.uk", ".edu.pk", ".gov.pk")):
                    continue
                if any(domain.endswith("." + b) for b in blocked_domains):
                    continue
                if domain in found:
                    continue

                title = html.unescape(item.get("title", "")).strip()
                snippet = html.unescape(item.get("content", "")).strip()
                # Skip theme/template demo sites & "Top 10 / Best 15 / Expert Guide" listicle blogs
                if re.search(r"(?:^|[-.])(?:template|theme|demo)(?:[-.]|$)", domain, re.I):
                    continue
                if re.search(r"^\s*(?:the\s+)?(?:top|best)\s+\d{1,3}\b|\b\d{1,3}\s+best\s+|\bexpert\s+guide\b|\bdirectory\s+of\b", title, re.I):
                    continue
                # Skip businesses explicitly marked permanently closed in search snippet
                if re.search(r"\bpermanently\s+closed\b|\bout\s+of\s+business\b|\bdomain\s+(?:is\s+)?for\s+sale\b", f"{title} {snippet}", re.I):
                    continue
                name = _clean_company_name(title, domain, location=location, niche=niche)

                found[domain] = {
                    "company": name[:80],
                    "website": f"https://{domain}",
                    "domain": domain,
                    "location": location,
                    "niche": niche,
                    "source_url": url,
                    "snippet": snippet[:280],
                }
                if len(found) >= limit:
                    break
            if len(found) >= limit:
                break

        if len(found) >= limit:
            break
        if len(found) == before_count:
            empty_batches += 1
            if empty_batches >= 2:
                break
        else:
            empty_batches = 0

    leads = list(found.values())
    return {
        "niche": niche,
        "location": location,
        "count": len(leads),
        "requested_limit": limit,
        "leads": leads,
        "discovery_source": "tavily_multi_angle_search",
    }


async def audit_website(website: str) -> Dict[str, Any]:
    domain = _clean_domain(website)
    if not domain:
        return {"reachable": False, "domain": "", "error": "Missing website"}

    target_url = website if website.startswith(("http://", "https://")) else f"https://{domain}"
    headers = {"User-Agent": "Mozilla/5.0 (compatible; AIGTMAuditor/2.0)"}

    html_text = ""
    final_url = target_url
    status_code = 0
    error = None

    try:
        async with httpx.AsyncClient(timeout=12.0, follow_redirects=True, headers=headers) as client:
            r = await client.get(target_url)
            status_code = r.status_code
            final_url = str(r.url)
            html_text = r.text[:250000] if r.text else ""
    except Exception as e:
        error = str(e)[:180]

    lower_html = html_text.lower()
    has_ssl = final_url.startswith("https://")
    has_mobile_viewport = 'name="viewport"' in lower_html or "name='viewport'" in lower_html

    emails = sorted({
        e.lower() for e in re.findall(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}", html_text)
        if not e.lower().endswith((".png", ".jpg", ".jpeg", ".svg", ".webp", ".gif"))
        and "example.com" not in e.lower()
        and "sentry.io" not in e.lower()
    })[:5]

    phones = sorted({
        p.strip() for p in re.findall(r"(?:\+?\d{1,3}[\s.\-]?)?\(?\d{3}\)?[\s.\-]?\d{3}[\s.\-]?\d{4}", html_text)
    })[:5]

    socials: Dict[str, str] = {}
    for platform, pat in SOCIAL_PATTERNS.items():
        m = re.search(pat, html_text, flags=re.IGNORECASE)
        if m:
            socials[platform] = m.group(0).rstrip('"\',)')

    found_chat = [sig for sig in CHAT_SIGNATURES if sig in lower_html]
    found_booking = [sig for sig in BOOKING_SIGNATURES if sig in lower_html]
    has_whatsapp = any(sig in lower_html for sig in WHATSAPP_SIGNATURES)

    title_match = re.search(r"<title[^>]*>(.*?)</title>", html_text, flags=re.IGNORECASE | re.DOTALL)
    page_title = re.sub(r"\s+", " ", html.unescape(title_match.group(1))).strip()[:120] if title_match else ""

    return {
        "reachable": status_code > 0 and status_code < 400,
        "status_code": status_code,
        "final_url": final_url,
        "domain": domain,
        "page_title": page_title,
        "has_ssl": has_ssl,
        "has_mobile_viewport": has_mobile_viewport,
        "emails": emails,
        "phones": phones,
        "socials_on_site": socials,
        "has_chat_widget": len(found_chat) > 0,
        "chat_tools": found_chat,
        "has_online_booking": len(found_booking) > 0,
        "booking_tools": found_booking,
        "has_whatsapp": has_whatsapp,
        "error": error,
    }


async def _hybrid_query(query: str, max_results: int = 5) -> List[Dict[str, Any]]:
    """Query Tavily if available, otherwise fall back seamlessly to Direct Python Web Scraper."""
    res = await _tavily_search(query, max_results=max_results)
    if res:
        return res
    return await _direct_ddg_scrape(query, max_results=max_results)


async def search_footprint(company: str, domain: str, location: str = "") -> Dict[str, Any]:
    import asyncio as _asyncio
    loc_part = f" {location}" if location else ""

    review_q = f'"{company}"{loc_part} reviews Google Trustpilot Yelp Clutch'
    linkedin_q = f'site:linkedin.com "{company}"{loc_part}'
    dm_q = f'site:linkedin.com/in "{company}" (Founder OR Owner OR CEO OR "Managing Partner" OR Director OR Doctor)'
    social_q = f'"{company}"{loc_part} (site:instagram.com OR site:facebook.com OR site:youtube.com OR site:tiktok.com)'

    review_results, linkedin_results, dm_results, social_results = await _asyncio.gather(
        _hybrid_query(review_q, max_results=5),
        _hybrid_query(linkedin_q, max_results=5),
        _hybrid_query(dm_q, max_results=4),
        _hybrid_query(social_q, max_results=5),
    )

    reviews = [
        {"title": r.get("title", ""), "url": r.get("url", ""), "snippet": (r.get("content", "") or "")[:240]}
        for r in review_results
    ]
    linkedin_mentions = [
        {"title": r.get("title", ""), "url": r.get("url", ""), "snippet": (r.get("content", "") or "")[:240]}
        for r in linkedin_results
    ]
    discovered_socials: Dict[str, str] = {}
    social_snippets: List[str] = []
    for r in social_results + linkedin_results:
        u = r.get("url", "")
        snip = f"{r.get('title','')} {r.get('content','')}"
        social_snippets.append(snip)
        for platform, pat in SOCIAL_PATTERNS.items():
            if platform not in discovered_socials and re.match(pat, u, flags=re.IGNORECASE):
                if is_valid_social_url(u):
                    discovered_socials[platform] = u

    decision_maker: Dict[str, str] = {}
    for r in dm_results + linkedin_results:
        u = r.get("url", "")
        if "linkedin.com/in/" not in u.lower():
            continue
        parsed_dm = _extract_person_from_linkedin_title(r.get("title", ""), company)
        if parsed_dm:
            decision_maker = {
                "name": parsed_dm["name"],
                "role": parsed_dm["role"],
                "linkedin_url": u,
                "source": "linkedin_public",
            }
            break

    return {
        "reviews_found": reviews,
        "linkedin_mentions": linkedin_mentions,
        "discovered_socials": discovered_socials,
        "social_snippets_blob": " ".join(social_snippets)[:2000],
        "decision_maker": decision_maker,
        "linkedin_active_signal": len(linkedin_mentions) > 0,
        "review_presence_signal": len(reviews) > 0,
    }


async def build_ai_opportunity_audit(
    company: str,
    niche: str,
    location: str,
    website_audit: Dict[str, Any],
    footprint: Dict[str, Any],
) -> Dict[str, Any]:
    api_key = os.getenv("GROQ_API_KEY", GROQ_API_KEY).strip()
    model = os.getenv("GROQ_MODEL", GROQ_MODEL).strip()

    all_socials = {**footprint.get("discovered_socials", {}), **website_audit.get("socials_on_site", {})}
    missing_socials = [p for p in ["linkedin", "instagram", "facebook", "youtube", "tiktok", "x"] if p not in all_socials]

    # Deterministic quick gaps so output is always grounded even without LLM
    evidence_gaps = []
    if website_audit.get("reachable") and not website_audit.get("has_chat_widget"):
        evidence_gaps.append({
            "need": "24/7 AI Website Chatbot / Lead Capture",
            "proof": f"No live chat or AI widget detected on {website_audit.get('domain')}.",
            "priority": "HIGH",
        })
    if website_audit.get("reachable") and not website_audit.get("has_online_booking"):
        evidence_gaps.append({
            "need": "AI Appointment Booking & Receptionist",
            "proof": "No online scheduling tool (Calendly/Acuity/Square/etc.) detected on homepage.",
            "priority": "HIGH",
        })
    if not website_audit.get("has_whatsapp"):
        evidence_gaps.append({
            "need": "Instant Messaging / WhatsApp Follow-Up Automation",
            "proof": "No WhatsApp or instant messaging CTA detected.",
            "priority": "MEDIUM",
        })
    if not footprint.get("linkedin_active_signal"):
        evidence_gaps.append({
            "need": "AI LinkedIn Content & Outbound Prospecting",
            "proof": "No strong public LinkedIn company/post footprint returned in search.",
            "priority": "MEDIUM",
        })
    if footprint.get("review_presence_signal"):
        evidence_gaps.append({
            "need": "AI Review Response & Reputation Automation",
            "proof": f"Found {len(footprint['reviews_found'])} review/listing mentions across search.",
            "priority": "HIGH",
        })

    if not api_key:
        return {
            "summary": f"Multi-signal audit completed for {company} ({location}). Found {len(evidence_gaps)} concrete AI opportunities.",
            "ai_needs": evidence_gaps[:4],
            "recommended_services": [g["need"] for g in evidence_gaps[:3]],
            "pitch_hook": f"Hi {company} team — we audited {website_audit.get('domain')} and spotted {len(evidence_gaps)} quick AI automation wins.",
            "call_script": {
                "language": "en",
                "opener": f"Hi, this is Alex calling for {company}. I noticed a couple of quick automation opportunities on your website and wanted to share a 30-second idea.",
                "pain_points": [g["proof"] for g in evidence_gaps[:2]],
                "cta": "Would you be open to a quick 15-minute walkthrough this week?",
            },
            "all_socials": all_socials,
            "missing_socials": missing_socials,
        }

    prompt = f"""
You are a senior B2B AI & Tech Automation Auditor.
Analyze the following REAL, fetched multi-signal data for a business in {location} ({niche}).
Do NOT invent facts. Only cite evidence present below.

Company: {company}
Website Audit: {json.dumps(website_audit, ensure_ascii=False)}
Reviews Found: {json.dumps(footprint.get("reviews_found", []), ensure_ascii=False)}
LinkedIn Mentions: {json.dumps(footprint.get("linkedin_mentions", []), ensure_ascii=False)}
All Social Accounts Found: {json.dumps(all_socials, ensure_ascii=False)}
Missing Social Platforms: {json.dumps(missing_socials, ensure_ascii=False)}

Return ONLY valid JSON with this exact structure:
{{
  "summary": "2-3 concise sentences explaining the business digital footprint and biggest AI opportunity.",
  "opportunity_level": "HIGH | MEDIUM | LOW",
  "ai_needs": [
    {{"need": "Specific AI/tech service", "proof": "Exact evidence from audit/search", "priority": "HIGH | MEDIUM | LOW", "impact": "Short business outcome"}}
  ],
  "recommended_services": ["service 1", "service 2", "service 3"],
  "pitch_hook": "1 punchy, personalized cold outreach opening line referencing a real finding.",
  "email_subject": "Short non-spammy subject line",
  "call_script": {{
    "language": "en",
    "opener": "Natural 2-sentence English cold call opener tailored to this business.",
    "value_pitch": "1-2 sentences tying the top AI gap to ROI.",
    "objection_if_busy": "Short polite line offering to send a 1-page audit.",
    "cta": "Simple low-friction booking question."
  }}
}}
""".strip()

    try:
        async with httpx.AsyncClient(timeout=25.0) as client:
            r = await client.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                json={
                    "model": model,
                    "temperature": 0.2,
                    "response_format": {"type": "json_object"},
                    "messages": [{"role": "user", "content": prompt}],
                },
            )
            if r.status_code == 200:
                content = r.json()["choices"][0]["message"]["content"]
                parsed = json.loads(content)
                parsed["all_socials"] = all_socials
                parsed["missing_socials"] = missing_socials
                return parsed
    except Exception:
        pass

    return {
        "summary": f"Multi-signal audit completed for {company}. Found {len(evidence_gaps)} concrete AI opportunities.",
        "opportunity_level": "HIGH" if len(evidence_gaps) >= 3 else "MEDIUM",
        "ai_needs": evidence_gaps[:4],
        "recommended_services": [g["need"] for g in evidence_gaps[:3]],
        "pitch_hook": f"Noticed {website_audit.get('domain')} has a few quick wins for AI automation and lead capture.",
        "email_subject": f"Quick AI audit for {company}",
        "call_script": {
            "language": "en",
            "opener": f"Hi, this is Alex calling for {company}. I was looking at your online presence in {location} and spotted a couple of quick automation opportunities.",
            "value_pitch": "Businesses in your space typically save hours every week with AI chat, booking, and review automation.",
            "objection_if_busy": "No problem at all — mind if I email you the short 1-page audit?",
            "cta": "Would you be open to a quick 15-minute walkthrough this week?",
        },
        "all_socials": all_socials,
        "missing_socials": missing_socials,
    }


async def run_full_audit(company: str, website: str, niche: str = "Business", location: str = "US/UK") -> Dict[str, Any]:
    web = await audit_website(website)
    fp = await search_footprint(company=company, domain=web.get("domain", ""), location=location)
    report = await build_ai_opportunity_audit(
        company=company, niche=niche, location=location, website_audit=web, footprint=fp
    )
    return {
        "company": company,
        "website": web.get("final_url") or website,
        "domain": web.get("domain", ""),
        "niche": niche,
        "location": location,
        "website_audit": web,
        "footprint": fp,
        "audit_report": report,
    }
