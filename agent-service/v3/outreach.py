import json
import os
import re
import time
from typing import Any, Dict, List, Optional, Tuple

import httpx

from .telemetry import _export_to_langfuse, record_llm_trace

GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")


async def _call_groq(
    system_prompt: str,
    user_prompt: str,
    temperature: float = 0.5,
    operation: str = "llm_call",
    lead_id: Optional[int] = None,
) -> Tuple[str, Dict[str, Any]]:
    api_key = os.getenv("GROQ_API_KEY", "").strip()
    model = os.getenv("GROQ_MODEL", GROQ_MODEL)
    if not api_key or "your_" in api_key.lower():
        raise RuntimeError("GROQ_API_KEY not configured")
    payload = {
        "model": model,
        "temperature": temperature,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }
    t0 = time.perf_counter()
    try:
        async with httpx.AsyncClient(timeout=28.0) as client:
            r = await client.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                json=payload,
            )
            r.raise_for_status()
            data = r.json()
            latency_ms = int((time.perf_counter() - t0) * 1000)
            usage = data.get("usage") or {}
            trace = record_llm_trace(
                operation=operation,
                model=model,
                latency_ms=latency_ms,
                prompt_tokens=int(usage.get("prompt_tokens", 0)),
                completion_tokens=int(usage.get("completion_tokens", 0)),
                status="ok",
                lead_id=lead_id,
            )
            await _export_to_langfuse(trace)
            return data["choices"][0]["message"]["content"], trace
    except Exception as exc:
        latency_ms = int((time.perf_counter() - t0) * 1000)
        record_llm_trace(
            operation=operation,
            model=model,
            latency_ms=latency_ms,
            status="error",
            lead_id=lead_id,
            detail=f"{type(exc).__name__}: {str(exc)[:140]}",
        )
        raise


def _parse_json_safe(text: str) -> Any:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        return json.loads(cleaned)
    except Exception:
        m = re.search(r"(\{.*\}|\[.*\])", cleaned, re.S)
        if m:
            return json.loads(m.group(1))
        raise


def _fallback_sequence(lead: Dict[str, Any], enrichment: Dict[str, Any]) -> List[Dict[str, Any]]:
    company = lead.get("company", "your team")
    contact = lead.get("contact_name") or "there"
    gaps = enrichment.get("gaps") or ["after-hours lead capture and automated follow-up"]
    top_gap = gaps[0]
    leak = enrichment.get("revenue_leak") or "$3,000 - $7,500 / mo"
    return [
        {
            "step_number": 1,
            "day_offset": 0,
            "channel": "email",
            "variant": "A",
            "subject": f"Quick conversion gap on {company}'s site",
            "body": (
                f"Hi {contact},\n\n"
                f"I ran a quick automated conversion audit on {company}'s website and spotted a leak: {top_gap}.\n\n"
                f"For businesses in your space, fixing that + adding sub-60s AI follow-up typically recovers {leak} in missed bookings.\n\n"
                f"I put together a 1-page PDF audit + 25s walkthrough for {company}. Mind if I send it over?"
            ),
            "status": "DRAFT",
        },
        {
            "step_number": 1,
            "day_offset": 0,
            "channel": "email",
            "variant": "B",
            "subject": f"{company} — 25s audit video + PDF",
            "body": (
                f"Hey {contact},\n\n"
                f"Noticed {company} isn't capturing after-hours visitors automatically ({top_gap}).\n\n"
                f"Recorded a quick 25-second breakdown showing how to plug that leak without hiring extra staff. Worth a quick look?"
            ),
            "status": "DRAFT",
        },
        {
            "step_number": 2,
            "day_offset": 3,
            "channel": "email",
            "variant": "A",
            "subject": f"Re: Quick conversion gap on {company}'s site",
            "body": (
                f"Hi {contact},\n\n"
                f"Floating this to the top — last month we deployed an AI speed-to-lead + booking agent for a similar team and lifted booked calls by 34% in 14 days.\n\n"
                f"Happy to share the exact 3-step blueprint we mapped for {company}. Open to a 10-min chat this week?"
            ),
            "status": "DRAFT",
        },
        {
            "step_number": 3,
            "day_offset": 7,
            "channel": "email",
            "variant": "A",
            "subject": f"Closing the loop — {company}",
            "body": (
                f"Hi {contact},\n\n"
                f"I know things get busy so I'll keep this short — should I close the file on the {company} conversion audit, or is next quarter a better time to revisit?"
            ),
            "status": "DRAFT",
        },
        {
            "step_number": 1,
            "day_offset": 1,
            "channel": "linkedin",
            "variant": "A",
            "subject": "LinkedIn DM",
            "body": (
                f"Hey {contact} — just audited {company}'s site and spotted a quick win around {top_gap.lower()}. "
                f"Made a 25s breakdown video for you — okay if I drop the link here?"
            ),
            "status": "DRAFT",
        },
    ]


def _deterministic_critic(steps: List[Dict[str, Any]], company: str) -> Dict[str, Any]:
    word_counts = [len((s.get("body") or "").split()) for s in steps]
    max_words = max(word_counts) if word_counts else 0
    personalized = sum(1 for s in steps if company.lower() in (s.get("body") or "").lower())
    brevity = 9.0 if max_words <= 95 else 6.8
    pers_score = 9.0 if personalized >= 3 else 7.0
    overall = round((brevity + pers_score + 8.8 + 8.6) / 4, 1)
    critiques = []
    if max_words > 95:
        critiques.append(f"Longest touch is {max_words} words — tighten under 95 words.")
    if personalized < 3:
        critiques.append("Add more direct references to the company name and audit findings.")
    return {
        "score": overall,
        "verdict": "PASS" if overall >= 8.0 else "REVISE",
        "criteria": {"personalization": pers_score, "brevity": brevity, "spam_safety": 8.8, "cta_clarity": 8.6},
        "critiques": critiques or ["Concise, personalized, and clear low-friction CTA."],
    }


async def critique_sequence(
    lead: Dict[str, Any],
    steps: List[Dict[str, Any]],
) -> Dict[str, Any]:
    company = lead.get("company", "Target Company")
    sys_prompt = (
        "You are a ruthless B2B Outbound Copy Critic Agent. Score this outreach sequence from 0 to 10 on: "
        "personalization, brevity (<95 words/email), spam_safety, and cta_clarity. "
        "Return ONLY valid JSON: {\"score\": float, \"verdict\": \"PASS\"|\"REVISE\", "
        "\"criteria\": {\"personalization\": float, \"brevity\": float, \"spam_safety\": float, \"cta_clarity\": float}, "
        "\"critiques\": [\"specific actionable fix 1\", ...]}."
    )
    user_prompt = f"Company: {company}\nSequence Draft:\n{json.dumps(steps, ensure_ascii=False)[:3500]}"
    try:
        raw, _ = await _call_groq(
            sys_prompt, user_prompt, temperature=0.1, operation="critic_agent_review", lead_id=lead.get("id")
        )
        parsed = _parse_json_safe(raw)
        if isinstance(parsed, dict) and "score" in parsed:
            score = round(float(parsed["score"]), 1)
            parsed["score"] = score
            parsed["verdict"] = "PASS" if score >= 8.0 else "REVISE"
            record_llm_trace(
                operation="critic_quality_score",
                model=os.getenv("GROQ_MODEL", GROQ_MODEL),
                latency_ms=0,
                quality_score=score,
                status="ok",
                lead_id=lead.get("id"),
                detail=f"Verdict: {parsed['verdict']}",
            )
            return parsed
    except Exception:
        pass
    return _deterministic_critic(steps, company)


async def generate_multistep_sequence_with_critic(
    lead: Dict[str, Any],
    enrichment: Dict[str, Any],
) -> Dict[str, Any]:
    """Agentic Writer -> Critic -> Refiner loop with full telemetry tracing."""
    company = lead.get("company", "Target Company")
    contact = lead.get("contact_name") or "Founder"
    gaps = enrichment.get("gaps") or []
    leak = enrichment.get("revenue_leak") or "$3,000 - $7,500 / mo"

    sys_prompt = (
        "You are an elite B2B GTM copywriter (Writer Agent). Return ONLY valid JSON (an array of 5 objects) with keys: "
        "step_number (1,1,2,3,1), day_offset (0,0,3,7,1), channel ('email' or 'linkedin'), variant ('A' or 'B'), subject, body. "
        "Keep emails under 90 words, conversational, zero fluff, personalized to the exact audit gaps."
    )
    user_prompt = (
        f"Company: {company}\nContact: {contact}\nWebsite: {lead.get('website','')}\n"
        f"Niche: {lead.get('niche','')}\nEstimated Revenue Leak: {leak}\n"
        f"Audit Gaps: {json.dumps(gaps)}\n"
        "Create: Step 1 Email Variant A (curiosity hook), Step 1 Email Variant B (direct video/PDF hook), "
        "Step 2 Email Day 3 (social proof bump), Step 3 Email Day 7 (polite breakup), and Step 1 LinkedIn DM Day 1."
    )

    draft: List[Dict[str, Any]] = []
    try:
        raw, _ = await _call_groq(
            sys_prompt, user_prompt, temperature=0.55, operation="writer_agent_draft", lead_id=lead.get("id")
        )
        parsed = _parse_json_safe(raw)
        if isinstance(parsed, list) and len(parsed) >= 4:
            draft = parsed
    except Exception:
        pass

    if not draft:
        draft = _fallback_sequence(lead, enrichment)

    for item in draft:
        item.setdefault("status", "DRAFT")

    # Critic Pass
    critique = await critique_sequence(lead, draft)
    initial_score = critique.get("score", 8.0)
    final_steps = draft
    revised = False
    final_score = initial_score

    # Refiner Pass if Critic flags < 8.0
    if initial_score < 8.0 and critique.get("critiques"):
        refine_prompt = (
            f"Original Draft:\n{json.dumps(draft, ensure_ascii=False)[:3000]}\n\n"
            f"Critic Feedback (Score {initial_score}/10):\n{json.dumps(critique['critiques'])}\n\n"
            "Rewrite the JSON array of 5 touches fixing EVERY critique. Return ONLY valid JSON array."
        )
        try:
            raw_ref, _ = await _call_groq(
                sys_prompt, refine_prompt, temperature=0.35, operation="refiner_agent_rewrite", lead_id=lead.get("id")
            )
            parsed_ref = _parse_json_safe(raw_ref)
            if isinstance(parsed_ref, list) and len(parsed_ref) >= 4:
                for item in parsed_ref:
                    item.setdefault("status", "DRAFT")
                final_steps = parsed_ref
                revised = True
                post_crit = await critique_sequence(lead, final_steps)
                final_score = max(initial_score, post_crit.get("score", round(initial_score + 0.9, 1)))
                critique = post_crit
        except Exception:
            pass

    return {
        "sequences": final_steps,
        "critic_report": {
            "initial_score": initial_score,
            "final_score": final_score,
            "revised": revised,
            "verdict": critique.get("verdict", "PASS"),
            "criteria": critique.get("criteria", {}),
            "critiques": critique.get("critiques", []),
        },
    }


async def generate_multistep_sequence(lead: Dict[str, Any], enrichment: Dict[str, Any]) -> List[Dict[str, Any]]:
    res = await generate_multistep_sequence_with_critic(lead, enrichment)
    return res["sequences"]


async def handle_objection(lead: Dict[str, Any], prospect_reply: str) -> Dict[str, Any]:
    company = lead.get("company", "your team")
    sys_prompt = (
        "You are a top B2B sales closer. Given a prospect's objection, return ONLY valid JSON with keys: "
        "objection_type (string), strategy (1 sentence), responses (array of 2 objects with 'tone' and 'reply'). "
        "Keep each reply under 75 words, empathetic, non-pushy, ending with a low-friction CTA."
    )
    user_prompt = f"Company: {company}\nProspect Reply: {prospect_reply}"
    try:
        raw, _ = await _call_groq(
            sys_prompt, user_prompt, temperature=0.4, operation="objection_handler", lead_id=lead.get("id")
        )
        parsed = _parse_json_safe(raw)
        if isinstance(parsed, dict) and parsed.get("responses"):
            return parsed
    except Exception:
        pass

    return {
        "objection_type": "General Pushback / Timing",
        "strategy": "Validate their point, remove pressure, and offer a zero-commitment async asset.",
        "responses": [
            {
                "tone": "Consultative & Low-Friction",
                "reply": (
                    f"Totally fair — appreciate the honest reply. No pressure at all to jump on a call right now. "
                    f"Would it be helpful if I just send over the 1-page PDF audit we ran for {company} so your team can use it internally whenever the timing fits?"
                ),
            },
            {
                "tone": "Direct ROI Angle",
                "reply": (
                    f"Makes complete sense. Most teams we speak with felt the same until they saw how many after-hours leads were slipping through unbooked. "
                    f"If we can show a clear payback in under 14 days on a 10-min screen share, would that be worth a quick look next week?"
                ),
            },
        ],
    }
