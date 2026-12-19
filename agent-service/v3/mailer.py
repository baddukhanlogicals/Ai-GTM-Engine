import asyncio
import json
import os
import re
import smtplib
from email.message import EmailMessage
from typing import Any, Dict

import httpx

GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")


def get_mailer_status() -> Dict[str, Any]:
    resend_key = os.getenv("RESEND_API_KEY", "").strip()
    smtp_host = os.getenv("SMTP_HOST", "").strip()
    smtp_user = os.getenv("SMTP_USER", "").strip()
    smtp_pass = os.getenv("SMTP_PASS", "").strip()
    from_email = os.getenv("FROM_EMAIL", "").strip()

    if resend_key and "your_" not in resend_key.lower():
        return {
            "configured": True,
            "provider": "resend",
            "from_email": from_email or "Kova GTM <onboarding@resend.dev>",
        }
    if smtp_host and smtp_user and smtp_pass:
        return {
            "configured": True,
            "provider": "smtp",
            "from_email": from_email or smtp_user,
            "smtp_host": smtp_host,
        }
    return {
        "configured": False,
        "provider": "none",
        "from_email": "",
        "hint": "Set RESEND_API_KEY (recommended) or SMTP_HOST/SMTP_USER/SMTP_PASS in agent-service/.env",
    }


def _send_via_smtp_sync(to_email: str, subject: str, body: str, from_email: str) -> Dict[str, Any]:
    host = os.getenv("SMTP_HOST", "").strip()
    port = int(os.getenv("SMTP_PORT", "587"))
    user = os.getenv("SMTP_USER", "").strip()
    password = os.getenv("SMTP_PASS", "").strip()

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = from_email or user
    msg["To"] = to_email
    msg.set_content(body)

    with smtplib.SMTP(host, port, timeout=15) as server:
        server.starttls()
        server.login(user, password)
        server.send_message(msg)
    return {"sent": True, "provider": "smtp", "message_id": f"smtp:{host}"}


async def send_outreach_email(to_email: str, subject: str, body: str) -> Dict[str, Any]:
    if not to_email or "@" not in to_email:
        raise ValueError("Valid recipient email address is required.")

    status = get_mailer_status()
    if not status["configured"]:
        raise RuntimeError(status["hint"])

    if status["provider"] == "resend":
        resend_key = os.getenv("RESEND_API_KEY", "").strip()
        async with httpx.AsyncClient(timeout=15.0) as client:
            r = await client.post(
                "https://api.resend.com/emails",
                headers={
                    "Authorization": f"Bearer {resend_key}",
                    "Content-Type": "application/json",
                },
                json={
                    "from": status["from_email"],
                    "to": [to_email],
                    "subject": subject,
                    "text": body,
                },
            )
            if r.status_code >= 400:
                raise RuntimeError(f"Resend API error ({r.status_code}): {r.text[:180]}")
            data = r.json()
            return {"sent": True, "provider": "resend", "message_id": data.get("id", "")}

    return await asyncio.to_thread(_send_via_smtp_sync, to_email, subject, body, status["from_email"])


def _rule_based_classify(reply_text: str) -> Dict[str, Any]:
    low = (reply_text or "").lower()
    if any(k in low for k in ("unsubscribe", "remove me", "stop emailing", "take me off", "do not contact", "opt out")):
        return {
            "category": "UNSUBSCRIBE",
            "confidence": 0.96,
            "recommended_stage": "LOST",
            "cancel_pending_touches": True,
            "summary": "Prospect requested to opt out / unsubscribe.",
            "suggested_reply": "Understood — I've removed you from our list immediately. Apologies for the interruption and wishing your team all the best.",
        }
    if any(k in low for k in ("out of office", "ooo", "on vacation", "auto-reply", "automatic reply", "returning on")):
        return {
            "category": "OUT_OF_OFFICE",
            "confidence": 0.94,
            "recommended_stage": "OUTREACH",
            "cancel_pending_touches": False,
            "summary": "Automated out-of-office reply. Reschedule follow-up in 5 business days.",
            "suggested_reply": "",
        }
    if any(k in low for k in ("interested", "let's talk", "lets talk", "book", "calendar", "send the link", "call me", "works for me", "yes")):
        return {
            "category": "INTERESTED",
            "confidence": 0.91,
            "recommended_stage": "REPLIED",
            "cancel_pending_touches": True,
            "summary": "Positive buying intent! Prospect is open to next steps.",
            "suggested_reply": "Awesome — here's a quick link to grab any 10-minute slot that works best for you this week. Looking forward to walking you through the audit!",
        }
    if any(k in low for k in ("not now", "next quarter", "later", "busy right now", "q2", "q3", "q4", "reach back")):
        return {
            "category": "NOT_NOW",
            "confidence": 0.88,
            "recommended_stage": "OUTREACH",
            "cancel_pending_touches": False,
            "summary": "Timing pushback — keep warm and follow up later.",
            "suggested_reply": "Totally fair, appreciate you letting me know! I'll leave the audit link with you and circle back next quarter.",
        }
    return {
        "category": "OBJECTION",
        "confidence": 0.82,
        "recommended_stage": "REPLIED",
        "cancel_pending_touches": False,
        "summary": "Prospect raised a question or objection — send a concise, low-friction response.",
        "suggested_reply": "Great question — no pressure to jump on a call. Happy to share the 1-page breakdown and let the numbers speak for themselves.",
    }


async def classify_prospect_reply(lead: Dict[str, Any], reply_text: str) -> Dict[str, Any]:
    company = lead.get("company", "Target Account")
    api_key = os.getenv("GROQ_API_KEY", "").strip()

    if api_key and "your_" not in api_key.lower():
        sys_prompt = (
            "You are an expert B2B sales inbox classifier. Classify the prospect's email reply into EXACTLY one category: "
            "INTERESTED, OBJECTION, NOT_NOW, UNSUBSCRIBE, or OUT_OF_OFFICE. "
            "Return ONLY valid JSON with keys: category, confidence (0.0-1.0), recommended_stage (REPLIED, BOOKED, OUTREACH, or LOST), "
            "cancel_pending_touches (boolean — true for INTERESTED or UNSUBSCRIBE), summary (1 short sentence), "
            "suggested_reply (concise <70 word reply, empty string if OUT_OF_OFFICE)."
        )
        user_prompt = f"Company: {company}\nProspect Reply:\n{reply_text[:1200]}"
        try:
            async with httpx.AsyncClient(timeout=20.0) as client:
                r = await client.post(
                    "https://api.groq.com/openai/v1/chat/completions",
                    headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                    json={
                        "model": os.getenv("GROQ_MODEL", GROQ_MODEL),
                        "temperature": 0.1,
                        "response_format": {"type": "json_object"},
                        "messages": [
                            {"role": "system", "content": sys_prompt},
                            {"role": "user", "content": user_prompt},
                        ],
                    },
                )
                if r.status_code == 200:
                    parsed = json.loads(r.json()["choices"][0]["message"]["content"])
                    cat = str(parsed.get("category", "")).upper()
                    if cat in ("INTERESTED", "OBJECTION", "NOT_NOW", "UNSUBSCRIBE", "OUT_OF_OFFICE"):
                        parsed["category"] = cat
                        return parsed
        except Exception:
            pass

    return _rule_based_classify(reply_text)
