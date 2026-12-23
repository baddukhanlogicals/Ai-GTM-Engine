import asyncio
import json
import os
import re
import smtplib
from email.message import EmailMessage
from typing import Any, Dict

import httpx
from . import database as db

GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")


def _format_from(sender_name: str, email_addr: str) -> str:
    addr = (email_addr or "").strip()
    if not addr:
        return ""
    if "<" in addr and ">" in addr:
        return addr
    name = (sender_name or "Kova GTM").strip()
    return f"{name} <{addr}>"


def get_mailer_status() -> Dict[str, Any]:
    ws = db.get_workspace_settings(include_secrets=True)
    pref = (ws.get("email_provider") or "auto").lower()
    sender_name = ws.get("sender_name") or ws.get("agency_name") or "Kova GTM"
    ws_from = (ws.get("from_email") or "").strip()
    reply_to = (ws.get("reply_to_email") or "").strip()

    resend_key = os.getenv("RESEND_API_KEY", "").strip()
    has_resend = bool(resend_key and "your_" not in resend_key.lower())

    smtp_host = (ws.get("smtp_host") or os.getenv("SMTP_HOST", "")).strip()
    smtp_port = int(ws.get("smtp_port") or os.getenv("SMTP_PORT", "587") or 587)
    smtp_user = (ws.get("smtp_user") or os.getenv("SMTP_USER", "")).strip()
    smtp_pass = (ws.get("smtp_pass") or os.getenv("SMTP_PASS", "")).strip()
    has_smtp = bool(smtp_host and smtp_user and smtp_pass)

    env_from = os.getenv("FROM_EMAIL", "").strip()

    # Prefer custom company SMTP if explicitly chosen OR if configured in Workspace Settings
    if (pref == "smtp" or (pref == "auto" and ws.get("smtp_host") and has_smtp)) and has_smtp:
        resolved_from = _format_from(sender_name, ws_from or smtp_user or env_from)
        return {
            "configured": True,
            "provider": "smtp",
            "from_email": resolved_from,
            "reply_to_email": reply_to or smtp_user,
            "smtp_host": smtp_host,
            "smtp_port": smtp_port,
            "sandbox_warning": "",
        }
    if has_resend and pref != "smtp":
        raw_from = ws_from or env_from or "Kova GTM <onboarding@resend.dev>"
        resolved_from = _format_from(sender_name, raw_from)
        is_sandbox = "onboarding@resend.dev" in resolved_from.lower()
        return {
            "configured": True,
            "provider": "resend",
            "from_email": resolved_from,
            "reply_to_email": reply_to,
            "sandbox_warning": (
                "Using Resend sandbox (onboarding@resend.dev) — only delivers to your own Resend email. "
                "Add your verified domain or Company SMTP in Settings to email any prospect."
                if is_sandbox else ""
            ),
        }
    if has_smtp:
        resolved_from = _format_from(sender_name, ws_from or smtp_user or env_from)
        return {
            "configured": True,
            "provider": "smtp",
            "from_email": resolved_from,
            "reply_to_email": reply_to or smtp_user,
            "smtp_host": smtp_host,
            "smtp_port": smtp_port,
            "sandbox_warning": "",
        }
    return {
        "configured": False,
        "provider": "none",
        "from_email": "",
        "reply_to_email": reply_to,
        "sandbox_warning": "",
        "hint": "Configure your Company SMTP (Gmail/Outlook/Zoho) in Settings or set RESEND_API_KEY.",
    }


def _send_via_smtp_sync(
    to_email: str,
    subject: str,
    body: str,
    from_email: str,
    reply_to: str,
    host: str,
    port: int,
    user: str,
    password: str,
    html_body: str = "",
    unsubscribe_url: str = "",
) -> Dict[str, Any]:
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = from_email or user
    msg["To"] = to_email
    if reply_to:
        msg["Reply-To"] = reply_to
    if unsubscribe_url:
        msg["List-Unsubscribe"] = f"<{unsubscribe_url}>"
        msg["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"
    msg.set_content(body)
    if html_body:
        msg.add_alternative(html_body, subtype="html")

    if port == 465:
        with smtplib.SMTP_SSL(host, port, timeout=15) as server:
            server.login(user, password)
            server.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=15) as server:
            server.starttls()
            server.login(user, password)
            server.send_message(msg)
    return {"sent": True, "provider": "smtp", "from_email": from_email or user, "message_id": f"smtp:{host}"}


async def send_outreach_email(
    to_email: str,
    subject: str,
    body: str,
    html_body: str = "",
    unsubscribe_url: str = "",
) -> Dict[str, Any]:
    if not to_email or "@" not in to_email:
        raise ValueError("Valid recipient email address is required.")

    if db.is_suppressed(to_email):
        raise RuntimeError(f"Blocked: {to_email} is on the Do-Not-Contact / Unsubscribe suppression list.")

    status = get_mailer_status()
    if not status["configured"]:
        raise RuntimeError(status["hint"])

    if status["provider"] == "resend":
        resend_key = os.getenv("RESEND_API_KEY", "").strip()
        payload: Dict[str, Any] = {
            "from": status["from_email"],
            "to": [to_email],
            "subject": subject,
            "text": body,
        }
        if html_body:
            payload["html"] = html_body
        if status.get("reply_to_email"):
            payload["reply_to"] = status["reply_to_email"]
        if unsubscribe_url:
            payload["headers"] = {
                "List-Unsubscribe": f"<{unsubscribe_url}>",
                "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
            }
        async with httpx.AsyncClient(timeout=15.0) as client:
            r = await client.post(
                "https://api.resend.com/emails",
                headers={
                    "Authorization": f"Bearer {resend_key}",
                    "Content-Type": "application/json",
                },
                json=payload,
            )
            if r.status_code >= 400:
                raise RuntimeError(f"Resend API error ({r.status_code}): {r.text[:180]}")
            data = r.json()
            return {"sent": True, "provider": "resend", "from_email": status["from_email"], "message_id": data.get("id", "")}

    ws = db.get_workspace_settings(include_secrets=True)
    host = (ws.get("smtp_host") or os.getenv("SMTP_HOST", "")).strip()
    port = int(ws.get("smtp_port") or os.getenv("SMTP_PORT", "587") or 587)
    user = (ws.get("smtp_user") or os.getenv("SMTP_USER", "")).strip()
    password = (ws.get("smtp_pass") or os.getenv("SMTP_PASS", "")).strip()
    return await asyncio.to_thread(
        _send_via_smtp_sync,
        to_email,
        subject,
        body,
        status["from_email"],
        status.get("reply_to_email", ""),
        host,
        port,
        user,
        password,
        html_body,
        unsubscribe_url,
    )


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
