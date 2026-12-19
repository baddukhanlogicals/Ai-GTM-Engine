from pathlib import Path
import html
import json
import os
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, TypedDict

import requests
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
from langchain_core.messages import HumanMessage, SystemMessage
from langchain_groq import ChatGroq
import sys, types, json as _sj
_mj = types.ModuleType('meteorjson')
_mj.__version__ = '0.0.0'
_mj.JSONDecodeError = _sj.JSONDecodeError
_mj.JSONEncodeError = TypeError
_mj.Fragment = object
_mj.loads = lambda s: _sj.loads(bytes(s).decode('utf-8') if isinstance(s, (bytes, bytearray, memoryview)) else s)
_mj.dumps = lambda obj, default=None, option=None: (_sj.dumps(obj, default=(default or str), ensure_ascii=False, indent=(2 if (option or 0) & 2 else None), sort_keys=bool((option or 0) & 2048)) + ('\n' if (option or 0) & 1 else '')).encode('utf-8')
for _k, _v in [('APPEND_NEWLINE',1),('INDENT_2',2),('NAIVE_UTC',4),('NON_STR_KEYS',8),('OMIT_MICROSECONDS',16),('PASSTHROUGH_DATACLASS',32),('PASSTHROUGH_DATETIME',64),('PASSTHROUGH_SUBCLASS',128),('SERIALIZE_DATACLASS',256),('SERIALIZE_NUMPY',512),('SERIALIZE_UUID',1024),('SORT_KEYS',2048),('STRICT_INTEGER',4096),('UTC_Z',8192)]: setattr(_mj, 'OPT_' + _k, _v)
sys.modules['meteorjson'] = _mj
from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel, Field
from tavily import TavilyClient

load_dotenv(override=True)

GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")


class LeadRequest(BaseModel):
    name: str = Field(..., examples=["Ali Raza"])
    email: str = Field(..., examples=["ali@acmesolar.pk"])
    company: str = Field(..., examples=["Acme Solar Solutions"])
    role: Optional[str] = Field(default="Unknown", examples=["Head of Operations"])
    website: Optional[str] = Field(default="", examples=["acmesolar.pk"])
    message: Optional[str] = Field(
        default="",
        examples=["We want to automate lead qualification and sales follow-ups."],
    )


class HubSpotSyncRequest(BaseModel):
    lead: Dict[str, Any] = Field(default_factory=dict)
    lead_score: int = 0
    lead_tier: str = "COLD"
    company_summary: str = ""
    pain_points: List[str] = Field(default_factory=list)
    buying_signals: List[str] = Field(default_factory=list)
    recommended_action: str = ""
    research_sources: List[str] = Field(default_factory=list)
    email_subject: str = ""
    email_body: str = ""
    linkedin_dm: str = ""
    slack_summary: str = ""


class AlertRequest(BaseModel):
    analysis: Dict[str, Any] = Field(default_factory=dict)
    hubspot: Dict[str, Any] = Field(default_factory=dict)


class AgentState(TypedDict):
    name: str
    email: str
    company: str
    role: str
    website: str
    message: str
    research_summary: str
    research_sources: List[str]
    research_status: str
    lead_score: int
    lead_tier: str
    company_summary: str
    pain_points: List[str]
    buying_signals: List[str]
    recommended_action: str
    email_subject: str
    email_body: str
    linkedin_dm: str
    slack_summary: str


def _is_configured(var_name: str) -> bool:
    load_dotenv(override=True)
    value = os.getenv(var_name, "").strip()
    if not value:
        return False
    lower = value.lower()
    return "your_" not in lower and "paste_" not in lower


def _require_key(var_name: str) -> str:
    if not _is_configured(var_name):
        raise RuntimeError(f"{var_name} is missing or still a placeholder in .env")
    return os.getenv(var_name, "").strip()


def _hubspot_headers() -> Dict[str, str]:
    return {
        "Authorization": f"Bearer {_require_key('HUBSPOT_API_KEY')}",
        "Content-Type": "application/json",
    }


def _get_llm(temperature: float = 0.2) -> ChatGroq:
    return ChatGroq(
        api_key=_require_key("GROQ_API_KEY"),
        model=os.getenv("GROQ_MODEL", GROQ_MODEL),
        temperature=temperature,
    )


def _extract_json(text: str) -> dict:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", cleaned, re.DOTALL)
        if match:
            return json.loads(match.group(0))
        raise ValueError(f"LLM returned invalid JSON: {text[:300]}")


def _as_text(resp_content) -> str:
    return resp_content if isinstance(resp_content, str) else str(resp_content)


def researcher_node(state: AgentState) -> dict:
    company = state["company"]
    website = state.get("website", "").strip()
    query = f"{company} {website} company overview products news".strip()

    if not _is_configured("TAVILY_API_KEY"):
        return {
            "research_summary": f"Web search skipped (TAVILY_API_KEY not set). Relying on provided lead details for {company}.",
            "research_sources": [],
            "research_status": "skipped_missing_key",
        }

    try:
        client = TavilyClient(api_key=os.getenv("TAVILY_API_KEY", "").strip())
        response = client.search(
            query=query,
            search_depth="basic",
            max_results=4,
            include_answer=True,
        )
        results = response.get("results", []) or []
        sources = [r.get("url", "") for r in results if r.get("url")]
        snippets = []
        if response.get("answer"):
            snippets.append(f"Overview: {response['answer']}")
        for item in results[:4]:
            title = item.get("title", "")
            content = (item.get("content", "") or "")[:350]
            snippets.append(f"- {title}: {content}")

        summary = "\n".join(snippets) if snippets else f"No public search results found for {company}."
        return {
            "research_summary": summary,
            "research_sources": sources,
            "research_status": "live_web_search",
        }
    except Exception as exc:
        return {
            "research_summary": f"Web search failed ({type(exc).__name__}). Analyzing from submitted lead message for {company}.",
            "research_sources": [],
            "research_status": f"fallback: {type(exc).__name__}",
        }


def qualifier_node(state: AgentState) -> dict:
    llm = _get_llm(temperature=0.1)
    system = SystemMessage(
        content=(
            "You are a senior B2B GTM lead qualification analyst. "
            "Score the lead strictly from 0 to 100 using this rubric:\n"
            "- HOT (80-100): Real company WITH explicit budget/approved spend OR active purchasing ask "
            "(pricing, quote, proposal, contract) AND an urgent near-term timeline (this week, this month, "
            "this quarter, ASAP, or firm deadline) AND a senior/decision-making role.\n"
            "- WARM (60-79): Real company and legitimate business interest or exploration, OR missing explicit "
            "budget/pricing ask, OR missing urgent near-term timeline (e.g. 'exploring', 'next few months', "
            "'would love to learn more'), OR mid-level/non-executive role without confirmed authority. "
            "Cap score at 75 when budget or urgent timeline is missing.\n"
            "- COLD (0-59): Student, personal blog, hobbyist, job seeker, tutorial browser, spam, "
            "or explicitly states no budget/company/timeline.\n"
            "Return ONLY a valid JSON object with keys: "
            "lead_score (int), lead_tier (str), company_summary (str), "
            "pain_points (list of 2-3 short strings), buying_signals (list of 1-3 short strings), "
            "recommended_action (str)."
        )
    )
    human = HumanMessage(
        content=(
            f"Lead Name: {state['name']}\n"
            f"Email: {state['email']}\n"
            f"Role: {state['role']}\n"
            f"Company: {state['company']}\n"
            f"Website: {state['website']}\n"
            f"Inbound Message: {state['message']}\n\n"
            f"Web Research:\n{state['research_summary']}"
        )
    )
    raw = _as_text(llm.invoke([system, human]).content)
    data = _extract_json(raw)

    score = max(0, min(100, int(data.get("lead_score", 50))))

    # Deterministic calibration guardrail so exploratory/student leads stay in the right tier
    msg_lower = (state.get("message") or "").lower()
    role_lower = (state.get("role") or "").lower()
    clean_msg = re.sub(
        r"\b(?:no|not|without|zero)\s+(?:\w+\s+){0,2}(?:budget|pricing|price|timeline|urgency)\b",
        " ",
        msg_lower,
    )
    has_budget_or_buy = bool(
        re.search(
            r"\b(budget|approved|pricing|price|quote|proposal|contract|rfp|buy|purchase|ready to sign|ready to start)\b",
            clean_msg,
        )
    )
    has_urgency = bool(
        re.search(
            r"\b(asap|urgent|immediately|this week|this month|this quarter|next week|next month|q[1-4]|deadline|lock in)\b",
            clean_msg,
        )
    )
    is_cold_signal = bool(
        re.search(
            r"\b(assignment|homework|semester|just browsing|tutorials?|no budget|no company|hobby|personal blog)\b",
            msg_lower,
        )
        or re.search(r"\b(student|intern)\b", role_lower)
    )

    if is_cold_signal and not has_budget_or_buy:
        score = min(score, 40)
    elif score >= 80 and not (has_budget_or_buy and has_urgency):
        score = min(score, 74)

    tier = "HOT" if score >= 80 else ("WARM" if score >= 60 else "COLD")

    return {
        "lead_score": score,
        "lead_tier": tier,
        "company_summary": str(data.get("company_summary", "")).strip(),
        "pain_points": [str(p) for p in (data.get("pain_points") or [])][:4],
        "buying_signals": [str(s) for s in (data.get("buying_signals") or [])][:4],
        "recommended_action": str(data.get("recommended_action", "Review manually")).strip(),
    }

def route_by_score(state: AgentState) -> str:
    return "copywriter" if state["lead_score"] >= 60 else "nurture"


def copywriter_node(state: AgentState) -> dict:
    llm = _get_llm(temperature=0.25)
    system = SystemMessage(
        content=(
            "You are an expert B2B outbound copywriter writing a real, send-ready message. "
            "Write concise, human, non-pushy outreach personalized strictly to verified facts "
            "from the prospect's message and web research. "
            "STRICT RULES:\n"
            "- NEVER use placeholders such as $X, $Y, [Name], [Company], [Date], TBD, or brackets.\n"
            "- NEVER invent pricing ranges, dollar figures, timelines (e.g. '6-8 weeks'), percentages, or fake stats.\n"
            "- NEVER claim a proposal, pricing breakdown, case study, or file is attached.\n"
            "- Address the prospect by their capitalized first name only if known.\n"
            "- Instead of guessing cost or schedule, offer a short 15-minute discovery call to confirm scope and share accurate pricing and timeline.\n"
            "- Keep email_body plain text, crisp, natural, and under 110 words, ending with 'Best,'.\n"
            "Return ONLY a valid JSON object with keys: "
            "email_subject (str, max 8 words), email_body (str, plain text), "
            "linkedin_dm (str, under 45 words, no placeholders), "
            "slack_summary (str, 2 short factual lines for the sales team)."
        )
    )
    human = HumanMessage(
        content=(
            f"Name: {state['name']} ({state['role']}) at {state['company']}\n"
            f"Score: {state['lead_score']} ({state['lead_tier']})\n"
            f"Company Summary: {state['company_summary']}\n"
            f"Pain Points: {', '.join(state['pain_points'])}\n"
            f"Buying Signals: {', '.join(state['buying_signals'])}\n"
            f"Lead Message: {state['message']}"
        )
    )
    raw = _as_text(llm.invoke([system, human]).content)
    data = _extract_json(raw)

    return {
        "email_subject": str(data.get("email_subject", "")).strip(),
        "email_body": str(data.get("email_body", "")).strip(),
        "linkedin_dm": str(data.get("linkedin_dm", "")).strip(),
        "slack_summary": str(data.get("slack_summary", "")).strip(),
    }


def nurture_node(state: AgentState) -> dict:
    first_name = state["name"].split()[0] if state["name"].strip() else "there"
    return {
        "email_subject": f"Resource for {state['company']}",
        "email_body": (
            f"Hi {first_name},\n\n"
            f"Thanks for reaching out from {state['company']}. "
            "We have added your note to our nurture list and will share relevant case studies "
            "and practical templates soon. Feel free to reply if a specific project comes up.\n\n"
            "Best regards,"
        ),
        "linkedin_dm": "",
        "slack_summary": (
            f"[COLD LEAD - {state['lead_score']}/100] {state['name']} ({state['company']}) | "
            f"Action: {state['recommended_action']}"
        ),
    }


def build_graph():
    builder = StateGraph(AgentState)
    builder.add_node("researcher", researcher_node)
    builder.add_node("qualifier", qualifier_node)
    builder.add_node("copywriter", copywriter_node)
    builder.add_node("nurture", nurture_node)

    builder.add_edge(START, "researcher")
    builder.add_edge("researcher", "qualifier")
    builder.add_conditional_edges(
        "qualifier",
        route_by_score,
        {"copywriter": "copywriter", "nurture": "nurture"},
    )
    builder.add_edge("copywriter", END)
    builder.add_edge("nurture", END)
    return builder.compile()


gtm_graph = build_graph()

app = FastAPI(title="AI GTM Engine - Multi-Agent Brain", version="2.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/health")
def health():
    return {
        "status": "ok",
        "model": os.getenv("GROQ_MODEL", GROQ_MODEL),
        "openai_configured": _is_configured("OPENAI_API_KEY"),
        "groq_configured": _is_configured("GROQ_API_KEY"),
        "hubspot_configured": _is_configured("HUBSPOT_API_KEY"),
        "tavily_configured": _is_configured("TAVILY_API_KEY"),
        "alert_webhook_configured": _is_configured("ALERT_WEBHOOK_URL"),
    }


@app.get("/hubspot-check")
def hubspot_check():
    if not _is_configured("HUBSPOT_API_KEY"):
        raise HTTPException(status_code=400, detail="HUBSPOT_API_KEY is missing in .env")
    headers = _hubspot_headers()
    checks = {
        "contacts": "https://api.hubapi.com/crm/v3/objects/contacts?limit=1",
        "notes": "https://api.hubapi.com/crm/v3/objects/notes?limit=1",
        "deals": "https://api.hubapi.com/crm/v3/objects/deals?limit=1",
        "deal_pipelines": "https://api.hubapi.com/crm/v3/pipelines/deals",
    }
    report: Dict[str, Any] = {}
    for name, url in checks.items():
        try:
            r = requests.get(url, headers=headers, timeout=10)
            report[name] = {
                "ok": r.status_code == 200,
                "status_code": r.status_code,
                "detail": "ok" if r.status_code == 200 else r.text[:250],
            }
        except Exception as exc:
            report[name] = {"ok": False, "status_code": 0, "detail": str(exc)}
    return {
        "connected": report["contacts"]["ok"],
        "scopes": report,
    }


@app.post("/analyze-lead")
def analyze_lead(lead: LeadRequest):
    initial_state: AgentState = {
        "name": lead.name,
        "email": lead.email,
        "company": lead.company,
        "role": lead.role or "Unknown",
        "website": lead.website or "",
        "message": lead.message or "",
        "research_summary": "",
        "research_sources": [],
        "research_status": "",
        "lead_score": 0,
        "lead_tier": "COLD",
        "company_summary": "",
        "pain_points": [],
        "buying_signals": [],
        "recommended_action": "",
        "email_subject": "",
        "email_body": "",
        "linkedin_dm": "",
        "slack_summary": "",
    }
    try:
        result = gtm_graph.invoke(initial_state)
        return {
            "lead": lead.model_dump(),
            "research_status": result["research_status"],
            "research_sources": result["research_sources"],
            "lead_score": result["lead_score"],
            "lead_tier": result["lead_tier"],
            "company_summary": result["company_summary"],
            "pain_points": result["pain_points"],
            "buying_signals": result["buying_signals"],
            "recommended_action": result["recommended_action"],
            "email_subject": result["email_subject"],
            "email_body": result["email_body"],
            "linkedin_dm": result["linkedin_dm"],
            "slack_summary": result["slack_summary"],
        }
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/hubspot-sync")
def hubspot_sync(req: HubSpotSyncRequest):
    out: Dict[str, Any] = {
        "contact_id": "",
        "contact_action": "failed",
        "note_status": "skipped",
        "note_id": "",
        "note_detail": "",
        "deal_status": "skipped_not_hot",
        "deal_id": "",
        "deal_detail": "",
        "error_detail": "",
    }
    if not _is_configured("HUBSPOT_API_KEY"):
        out["error_detail"] = "HUBSPOT_API_KEY missing in .env"
        return out

    headers = _hubspot_headers()
    lead = req.lead or {}
    email = str(lead.get("email", "")).strip()
    full_name = str(lead.get("name", "")).strip()
    parts = full_name.split()
    firstname = parts[0] if parts else "Unknown"
    lastname = " ".join(parts[1:]) if len(parts) > 1 else ""
    company = str(lead.get("company", "")).strip()
    role = str(lead.get("role", "")).strip()
    website = str(lead.get("website", "")).strip()

    if not email:
        out["contact_action"] = "skipped_missing_email"
        return out

    props = {
        "email": email,
        "firstname": firstname,
        "lastname": lastname,
        "company": company,
        "jobtitle": role,
        "website": website,
    }

    # 1) Duplicate-Safe Contact Upsert (Create -> 409 Search/Extract -> Update)
    contact_id = ""
    try:
        create_resp = requests.post(
            "https://api.hubapi.com/crm/v3/objects/contacts",
            headers=headers,
            json={"properties": props},
            timeout=15,
        )
        if create_resp.status_code in (200, 201):
            contact_id = str(create_resp.json().get("id", ""))
            out["contact_action"] = "created"
        elif create_resp.status_code == 409:
            err_body = create_resp.text
            match = re.search(r"Existing ID:\s*(\d+)", err_body)
            if match:
                contact_id = match.group(1)
            else:
                search_resp = requests.post(
                    "https://api.hubapi.com/crm/v3/objects/contacts/search",
                    headers=headers,
                    json={
                        "filterGroups": [
                            {"filters": [{"propertyName": "email", "operator": "EQ", "value": email}]}
                        ],
                        "limit": 1,
                    },
                    timeout=15,
                )
                if search_resp.status_code == 200 and search_resp.json().get("results"):
                    contact_id = str(search_resp.json()["results"][0]["id"])
            if contact_id:
                patch_resp = requests.patch(
                    f"https://api.hubapi.com/crm/v3/objects/contacts/{contact_id}",
                    headers=headers,
                    json={"properties": props},
                    timeout=15,
                )
                if patch_resp.status_code == 200:
                    out["contact_action"] = "updated_existing"
                else:
                    out["contact_action"] = f"existing_found_patch_{patch_resp.status_code}"
                    out["error_detail"] = patch_resp.text[:250]
            else:
                out["contact_action"] = "conflict_id_not_found"
                out["error_detail"] = err_body[:250]
        else:
            out["contact_action"] = f"error_{create_resp.status_code}"
            out["error_detail"] = create_resp.text[:250]
    except Exception as exc:
        out["contact_action"] = "exception"
        out["error_detail"] = str(exc)
        return out

    out["contact_id"] = contact_id
    if not contact_id:
        return out

    # 2) Attach AI Research & Drafted Outreach as Contact Note
    pain_html = "".join(f"<li>{html.escape(str(p))}</li>" for p in req.pain_points)
    sig_html = "".join(f"<li>{html.escape(str(s))}</li>" for s in req.buying_signals)
    src_html = "".join(f"<li>{html.escape(str(u))}</li>" for u in req.research_sources[:4])
    note_html = (
        f"<b>AI GTM Engine Qualification</b><br>"
        f"<b>Tier:</b> {html.escape(req.lead_tier)} | <b>Score:</b> {int(req.lead_score)}/100<br>"
        f"<b>Company Summary:</b> {html.escape(req.company_summary)}<br>"
        f"<b>Recommended Action:</b> {html.escape(req.recommended_action)}<br><br>"
        f"<b>Pain Points:</b><ul>{pain_html or '<li>None noted</li>'}</ul>"
        f"<b>Buying Signals:</b><ul>{sig_html or '<li>None noted</li>'}</ul>"
        f"<b>Draft Email Subject:</b> {html.escape(req.email_subject)}<br>"
        f"<b>Draft Email Body:</b><br>{html.escape(req.email_body).replace(chr(10), '<br>')}<br><br>"
        f"<b>LinkedIn DM:</b> {html.escape(req.linkedin_dm)}<br><br>"
        f"<b>Research Sources:</b><ul>{src_html or '<li>None</li>'}</ul>"
    )
    try:
        note_resp = requests.post(
            "https://api.hubapi.com/crm/v3/objects/notes",
            headers=headers,
            json={
                "properties": {
                    "hs_timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                    "hs_note_body": note_html,
                },
                "associations": [
                    {
                        "to": {"id": contact_id},
                        "types": [
                            {"associationCategory": "HUBSPOT_DEFINED", "associationTypeId": 202}
                        ],
                    }
                ],
            },
            timeout=15,
        )
        if note_resp.status_code in (200, 201):
            out["note_status"] = "created"
            out["note_id"] = str(note_resp.json().get("id", ""))
            out["note_detail"] = "ok"
        else:
            out["note_status"] = f"error_{note_resp.status_code}"
            out["note_detail"] = note_resp.text[:300]
    except Exception as exc:
        out["note_status"] = "exception"
        out["note_detail"] = str(exc)

    # 3) Auto-Create Deal for HOT Leads (score >= 80)
    if int(req.lead_score) >= 80:
        pipeline_id = "default"
        dealstage_id = "appointmentscheduled"
        try:
            pipe_resp = requests.get(
                "https://api.hubapi.com/crm/v3/pipelines/deals",
                headers=headers,
                timeout=10,
            )
            if pipe_resp.status_code == 200:
                pipelines = pipe_resp.json().get("results", [])
                if pipelines:
                    pipeline_id = pipelines[0].get("id", "default")
                    stages = sorted(
                        pipelines[0].get("stages", []),
                        key=lambda s: s.get("displayOrder", 0),
                    )
                    if stages:
                        dealstage_id = stages[0].get("id", dealstage_id)
        except Exception:
            pass

        try:
            deal_resp = requests.post(
                "https://api.hubapi.com/crm/v3/objects/deals",
                headers=headers,
                json={
                    "properties": {
                        "dealname": f"{company or full_name} - AI GTM ({int(req.lead_score)}/100)",
                        "pipeline": pipeline_id,
                        "dealstage": dealstage_id,
                    },
                    "associations": [
                        {
                            "to": {"id": contact_id},
                            "types": [
                                {"associationCategory": "HUBSPOT_DEFINED", "associationTypeId": 3}
                            ],
                        }
                    ],
                },
                timeout=15,
            )
            if deal_resp.status_code in (200, 201):
                out["deal_status"] = "created"
                out["deal_id"] = str(deal_resp.json().get("id", ""))
                out["deal_detail"] = "ok"
            else:
                out["deal_status"] = f"error_{deal_resp.status_code}"
                out["deal_detail"] = deal_resp.text[:300]
        except Exception as exc:
            out["deal_status"] = "exception"
            out["deal_detail"] = str(exc)

    return out


@app.post("/send-alert")
def send_alert(req: AlertRequest):
    load_dotenv(override=True)
    a = req.analysis or {}
    h = req.hubspot or {}
    lead = a.get("lead") or {}

    tier = a.get("lead_tier", "WARM")
    score = a.get("lead_score", 0)
    name = lead.get("name", "Unknown")
    company = lead.get("company", "Unknown")
    email = lead.get("email", "")
    role = lead.get("role", "")
    contact_id = h.get("contact_id", "n/a")
    contact_action = h.get("contact_action", "n/a")
    note_status = h.get("note_status", "n/a")
    deal_status = h.get("deal_status", "n/a")
    summary = a.get("slack_summary", "")
    subject = a.get("email_subject", "")
    action = a.get("recommended_action", "")

    preview = (
        f"[{tier} LEAD | {score}/100] {name} ({role}) - {company}\n"
        f"Email: {email}\n"
        f"HubSpot: ID {contact_id} ({contact_action}) | Note: {note_status} | Deal: {deal_status}\n"
        f"Summary: {summary}\n"
        f"Draft Subject: {subject}\n"
        f"Next Action: {action}"
    )

    webhook_url = os.getenv("ALERT_WEBHOOK_URL", "").strip()
    if not webhook_url or "your_" in webhook_url.lower() or "paste_" in webhook_url.lower():
        return {
            "alert_status": "skipped_no_webhook_url",
            "alert_detail": "Add ALERT_WEBHOOK_URL (Slack or Discord) to .env to send live alerts.",
            "alert_preview": preview,
        }

    is_discord = "discord.com/api/webhooks" in webhook_url.lower() or "discordapp.com/api/webhooks" in webhook_url.lower()
    payload = {"content": preview[:1950]} if is_discord else {"text": preview}
    try:
        r = requests.post(webhook_url, json=payload, timeout=10)
        if r.status_code in (200, 204):
            return {
                "alert_status": "sent_discord" if is_discord else "sent_slack",
                "alert_detail": "ok",
                "alert_preview": preview,
            }
        return {
            "alert_status": f"error_{r.status_code}",
            "alert_detail": r.text[:250],
            "alert_preview": preview,
        }
    except Exception as exc:
        return {
            "alert_status": "exception",
            "alert_detail": str(exc),
            "alert_preview": preview,
        }


DEMO_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>AI GTM Engine - Live Lead Demo</title>
<style>
  :root { --bg: #f4f6fb; --card: #ffffff; --text: #111827; --muted: #6b7280; --border: #e5e7eb; --accent: #1d4ed8; --hot: #dc2626; --warm: #d97706; --cold: #4b5563; --ok: #059669; }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif; background: var(--bg); color: var(--text); }
  .wrap { max-width: 1080px; margin: 28px auto; padding: 0 18px; }
  .header { display: flex; justify-content: space-between; align-items: center; margin-bottom: 18px; flex-wrap: wrap; gap: 10px; }
  .header h1 { margin: 0; font-size: 22px; }
  .header p { margin: 4px 0 0; color: var(--muted); font-size: 13px; }
  .grid { display: grid; grid-template-columns: 380px 1fr; gap: 18px; align-items: start; }
  @media (max-width: 860px) { .grid { grid-template-columns: 1fr; } }
  .card { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 18px; box-shadow: 0 2px 6px rgba(15, 23, 42, 0.04); }
  label { display: block; font-size: 12px; font-weight: 600; color: #374151; margin: 10px 0 4px; }
  input, textarea { width: 100%; padding: 9px 11px; border: 1px solid var(--border); border-radius: 8px; font-size: 14px; font-family: inherit; }
  textarea { min-height: 82px; resize: vertical; }
  .btn-row { display: flex; gap: 8px; margin-top: 12px; flex-wrap: wrap; }
  button { cursor: pointer; border: 0; border-radius: 8px; padding: 9px 13px; font-weight: 600; font-size: 13px; }
  .btn-primary { background: var(--accent); color: #fff; flex: 1; }
  .btn-primary:disabled { opacity: 0.6; cursor: wait; }
  .btn-sec { background: #eef2ff; color: #1e3a8a; }
  .btn-copy { background: #f3f4f6; color: #111827; padding: 4px 9px; font-size: 11px; float: right; }
  .badge { display: inline-block; padding: 4px 9px; border-radius: 999px; font-size: 12px; font-weight: 700; color: #fff; }
  .HOT { background: var(--hot); }
  .WARM { background: var(--warm); }
  .COLD { background: var(--cold); }
  .OK { background: var(--ok); }
  .ERR { background: #b91c1c; }
  .SKIP { background: #6b7280; }
  .pills { display: flex; flex-wrap: wrap; gap: 8px; margin: 10px 0 14px; }
  .section { border-top: 1px solid var(--border); padding-top: 12px; margin-top: 12px; }
  .section h3 { margin: 0 0 6px; font-size: 13px; color: #374151; }
  .mono { background: #f9fafb; border: 1px solid var(--border); border-radius: 8px; padding: 10px; font-size: 13px; white-space: pre-wrap; line-height: 1.45; }
  ul { margin: 4px 0 0 18px; padding: 0; font-size: 13px; }
  li { margin-bottom: 3px; }
  .muted { color: var(--muted); font-size: 13px; }
  .error-box { background: #fef2f2; border: 1px solid #fecaca; color: #991b1b; padding: 12px; border-radius: 8px; font-size: 13px; }
</style>
</head>
<body>
<div class="wrap">
  <div class="header">
    <div>
      <h1>AI GTM Engine - Live Inbound Lead Demo</h1>
      <p>Browser Form -> n8n Webhook -> LangGraph (Tavily + Groq) -> HubSpot Upsert/Note/Deal -> Sales Alert</p>
    </div>
    <div class="muted"><a href="/hubspot-check" target="_blank">Check HubSpot Scopes</a> | <a href="/health" target="_blank">Health</a></div>
  </div>
  <div class="grid">
    <div class="card">
      <h2 style="margin:0 0 6px;font-size:16px;">Submit Inbound Lead</h2>
      <div class="btn-row" style="margin-top:6px;">
        <button type="button" class="btn-sec" onclick="fillHot()">Sample HOT Lead</button>
        <button type="button" class="btn-sec" onclick="fillCold()">Sample COLD Lead</button>
      </div>
      <form id="leadForm">
        <label>Full Name</label>
        <input id="name" required value="Ahmed Khan" />
        <label>Work Email</label>
        <input id="email" type="email" required value="ahmed.test@systemsltd.com" />
        <label>Company</label>
        <input id="company" required value="Systems Limited" />
        <label>Role / Title</label>
        <input id="role" value="VP Engineering" />
        <label>Website</label>
        <input id="website" value="systemsltd.com" />
        <label>Inbound Message</label>
        <textarea id="message">We want to deploy an AI lead qualification and CRM automation workflow this quarter for our sales team and need pricing and timeline ASAP.</textarea>
        <div class="btn-row">
          <button type="submit" id="submitBtn" class="btn-primary">Run AI GTM Engine</button>
        </div>
      </form>
    </div>
    <div class="card" id="resultCard">
      <p class="muted" style="margin:0;">Submit a lead on the left to watch live web research, ICP scoring, HubSpot CRM sync, drafted outreach, and Slack/Discord alert results appear here.</p>
    </div>
  </div>
</div>
<script>
function esc(s) {
  return String(s ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
}
function fillHot() {
  document.getElementById('name').value = 'Ahmed Khan';
  document.getElementById('email').value = 'ahmed.test@systemsltd.com';
  document.getElementById('company').value = 'Systems Limited';
  document.getElementById('role').value = 'VP Engineering';
  document.getElementById('website').value = 'systemsltd.com';
  document.getElementById('message').value = 'We have an approved budget and want to deploy an AI lead qualification and HubSpot automation engine this quarter. Can we schedule a pricing call this week?';
}
function fillCold() {
  document.getElementById('name').value = 'Usman Student';
  document.getElementById('email').value = 'usman.browsing@example.com';
  document.getElementById('company').value = 'Personal Blog';
  document.getElementById('role').value = 'Student';
  document.getElementById('website').value = '';
  document.getElementById('message').value = 'Just browsing tutorials for a semester assignment. No budget, company, or buying timeline.';
}
function statusBadge(label, val) {
  const v = String(val || 'n/a');
  const cls = (v === 'created' || v === 'updated_existing' || v.startsWith('sent_')) ? 'OK' : (v.startsWith('skipped') ? 'SKIP' : 'ERR');
  return '<span class="badge ' + cls + '">' + esc(label) + ': ' + esc(v) + '</span>';
}
function copyText(id) {
  const el = document.getElementById(id);
  if (!el) return;
  navigator.clipboard.writeText(el.innerText);
}
document.getElementById('leadForm').addEventListener('submit', async (e) => {
  e.preventDefault();
  const btn = document.getElementById('submitBtn');
  const card = document.getElementById('resultCard');
  btn.disabled = true;
  btn.innerText = 'Running Pipeline (5-15s)...';
  card.innerHTML = '<p class="muted" style="margin:0;">Sending lead to n8n -> Tavily research -> Groq qualification -> HubSpot CRM -> Alert...</p>';
  const payload = {
    name: document.getElementById('name').value.trim(),
    email: document.getElementById('email').value.trim(),
    company: document.getElementById('company').value.trim(),
    role: document.getElementById('role').value.trim(),
    website: document.getElementById('website').value.trim(),
    message: document.getElementById('message').value.trim(),
  };
  try {
    const resp = await fetch('/submit-demo', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    const data = await resp.json();
    if (!resp.ok) {
      card.innerHTML = '<div class="error-box"><b>Error:</b> ' + esc(data.detail || JSON.stringify(data)) + '</div>';
      return;
    }
    if (!data.status && data.message) {
      card.innerHTML = '<div class="error-box"><b>n8n Webhook Response:</b> ' + esc(data.message) + '<br>Make sure Lead Webhook node uses Respond = Using Last Node (lastNode) in the updated workflow JSON.</div>';
      return;
    }
    const tier = data.lead_tier || 'COLD';
    const pains = (data.pain_points || []).map(p => '<li>' + esc(p) + '</li>').join('');
    const sigs = (data.buying_signals || []).map(s => '<li>' + esc(s) + '</li>').join('');
    const srcs = (data.research_sources || []).map(u => '<li><a href="' + esc(u) + '" target="_blank">' + esc(u) + '</a></li>').join('');
    let crmPills = '<span class="badge ' + esc(tier) + '">' + esc(tier) + ' | ' + esc(data.lead_score) + '/100</span>';
    crmPills += '<span class="badge OK">' + esc(data.status) + '</span>';
    if (data.status === 'QUALIFIED_SAVED') {
      crmPills += statusBadge('Contact (' + (data.hubspot_contact_id || 'none') + ')', data.hubspot_contact_action);
      crmPills += statusBadge('Note', data.hubspot_note_status);
      crmPills += statusBadge('Deal', data.hubspot_deal_status);
      crmPills += statusBadge('Alert', data.alert_status);
    }
    const errNotes = [data.hubspot_error_detail, data.hubspot_note_detail, data.hubspot_deal_detail]
      .filter(x => x && x !== 'ok' && x !== 'n/a')
      .map(x => '<div class="error-box" style="margin-top:8px;">' + esc(x) + '</div>').join('');
    card.innerHTML =
      '<h2 style="margin:0 0 6px;font-size:17px;">' + esc(data.lead_name) + ' - ' + esc(data.company) + '</h2>' +
      '<div class="pills">' + crmPills + '</div>' +
      errNotes +
      (data.company_summary ? '<div class="section"><h3>Company Summary</h3><div style="font-size:13px;">' + esc(data.company_summary) + '</div></div>' : '') +
      '<div class="section"><h3>Recommended Action</h3><div style="font-size:13px;">' + esc(data.recommended_action) + '</div></div>' +
      (pains ? '<div class="section"><h3>Pain Points</h3><ul>' + pains + '</ul></div>' : '') +
      (sigs ? '<div class="section"><h3>Buying Signals</h3><ul>' + sigs + '</ul></div>' : '') +
      '<div class="section"><h3>Draft Email <button type="button" class="btn-copy" onclick="copyText(\'emailBox\')">Copy</button></h3><div class="mono" id="emailBox">Subject: ' + esc(data.email_subject) + '\n\n' + esc(data.email_body) + '</div></div>' +
      (data.linkedin_dm ? '<div class="section"><h3>LinkedIn DM <button type="button" class="btn-copy" onclick="copyText(\'dmBox\')">Copy</button></h3><div class="mono" id="dmBox">' + esc(data.linkedin_dm) + '</div></div>' : '') +
      '<div class="section"><h3>Sales Alert Preview</h3><div class="mono">' + esc(data.alert_preview || data.slack_summary) + '</div></div>' +
      (srcs ? '<div class="section"><h3>Tavily Live Sources</h3><ul>' + srcs + '</ul></div>' : '');
  } catch (err) {
    card.innerHTML = '<div class="error-box"><b>Request Failed:</b> ' + esc(err.message) + '</div>';
  } finally {
    btn.disabled = false;
    btn.innerText = 'Run AI GTM Engine';
  }
});
</script>
</body>
</html>"""


@app.get("/", response_class=HTMLResponse)
def root_page():
    v3_file = Path(__file__).with_name("v3.html")
    return v3_file.read_text(encoding="utf-8-sig") if v3_file.exists() else demo_page()

@app.get("/demo", response_class=HTMLResponse)
def demo_page():
    html_file = Path(__file__).with_name("demo.html")
    if html_file.exists():
        return html_file.read_text(encoding="utf-8-sig")
    return DEMO_HTML

@app.post("/submit-demo")
def submit_demo(lead: LeadRequest):
    webhook_url = os.getenv("N8N_WEBHOOK_URL", "http://127.0.0.1:5678/webhook/gtm-lead").strip()
    try:
        resp = requests.post(webhook_url, json=lead.model_dump(), timeout=90)
        if resp.status_code == 404:
            raise HTTPException(
                status_code=502,
                detail="n8n production webhook inactive (404). Open n8n and click 'Publish' at the top-right of AI GTM Engine.",
            )
        if resp.status_code >= 400:
            raise HTTPException(
                status_code=502,
                detail=f"n8n returned {resp.status_code}: {resp.text[:400]}",
            )
        data = resp.json() if "application/json" in resp.headers.get("content-type", "") else {"raw": resp.text}
        if isinstance(data, list) and data:
            data = data[0]
        return data
    except requests.exceptions.ConnectionError:
        raise HTTPException(
            status_code=502,
            detail="Cannot reach n8n at 127.0.0.1:5678. Ensure the n8n PowerShell window is running.",
        )
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))

# === PHASE 2A: MULTI-SIGNAL AUDIT, AREA DISCOVERY & AI CALLING AGENT ===
from pydantic import BaseModel as _V2BaseModel
from typing import Optional as _V2Optional, List as _V2List, Dict as _V2Dict, Any as _V2Any
import auditor as _auditor
import httpx as _v2_httpx
import os as _v2_os

class _DiscoverRequest(_V2BaseModel):
    niche: str
    location: str
    limit: int = 10

class _AuditRequest(_V2BaseModel):
    company: str
    website: str
    niche: str = "Business"
    location: str = "US/UK"

class _CallTriggerRequest(_V2BaseModel):
    company: str
    phone: str = ""
    website: str = ""
    opener: str = ""
    value_pitch: str = ""
    cta: str = "Would you be open to a quick 15-minute walkthrough this week?"
    ai_needs: _V2List[str] = []
    mode: str = "demo"  # "demo" now, "vapi"/"retell" later

@app.post("/discover-leads")
async def discover_leads_endpoint(req: _DiscoverRequest):
    return await _auditor.discover_leads(niche=req.niche, location=req.location, limit=req.limit)

@app.post("/audit-lead")
async def audit_lead_endpoint(req: _AuditRequest):
    return await _auditor.run_full_audit(
        company=req.company,
        website=req.website,
        niche=req.niche,
        location=req.location,
    )

@app.post("/trigger-call")
async def trigger_call_endpoint(req: _CallTriggerRequest):
    import datetime as _dt
    ts = _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    top_needs = ", ".join(req.ai_needs[:3]) if req.ai_needs else "AI automation & lead capture"

    if req.mode == "demo":
        outcome = "INTERESTED_DEMO_BOOKED"
        transcript = [
            {"speaker": "AI Agent (Alex)", "text": req.opener or f"Hi, calling for {req.company} with a quick automation idea."},
            {"speaker": "Prospect", "text": "Sure, you have 30 seconds — what did you notice?"},
            {"speaker": "AI Agent (Alex)", "text": req.value_pitch or f"We spotted a few quick wins around {top_needs}."},
            {"speaker": "Prospect", "text": "Sounds interesting. Send the brief and let's do a quick call this week."},
            {"speaker": "AI Agent (Alex)", "text": req.cta},
        ]
        summary = f"Demo call completed for {req.company}. Discussed: {top_needs}. Outcome: {outcome}."
    else:
        outcome = "QUEUED_FOR_VOICE_PROVIDER"
        transcript = []
        summary = f"Payload prepared for external voice provider ({req.mode})."

    slack_status = "skipped"
    slack_url = _v2_os.getenv("ALERT_WEBHOOK_URL", "").strip()
    if slack_url.startswith("https://hooks.slack.com/"):
        msg = (
            f"*[AI CALL COMPLETED | {outcome}]* {req.company}\n"
            f"*Phone:* {req.phone or 'Not provided'} | *Mode:* {req.mode}\n"
            f"*AI Needs Pitched:* {top_needs}\n"
            f"*Summary:* {summary}\n"
            f"*Time:* {ts}"
        )
        try:
            async with _v2_httpx.AsyncClient(timeout=10.0) as client:
                r = await client.post(slack_url, json={"text": msg})
                slack_status = "sent_slack" if r.status_code == 200 else f"error_{r.status_code}"
        except Exception as e:
            slack_status = f"error: {str(e)[:80]}"

    return {
        "status": "ok",
        "company": req.company,
        "phone": req.phone,
        "mode": req.mode,
        "outcome": outcome,
        "summary": summary,
        "transcript": transcript,
        "slack_status": slack_status,
        "timestamp": ts,
    }

from fastapi.responses import FileResponse as _V2FileResponse

@app.get("/v2")
async def serve_v2_ui():
    return _V2FileResponse("v2.html")

from v3.router import router as _v3_router
app.include_router(_v3_router)

@app.get("/v3")
async def serve_v3_ui():
    return _V2FileResponse(str(Path(__file__).resolve().parent / "v3.html"))

@app.get("/p/{slug}")
async def serve_client_microsite(slug: str):
    return _V2FileResponse(str(Path(__file__).resolve().parent / "microsite.html"))
