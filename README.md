# Kova GTM — Autonomous AI Go-To-Market & Revenue Intelligence Platform

An end-to-end AI GTM SaaS platform built with **FastAPI, LangGraph, Groq LLM, Tavily Search, SQLite, FFmpeg, and n8n** that discovers B2B leads, audits their full digital footprint, benchmarks local competitors, generates personalized client microsites with a live embedded AI Receptionist, and powers a real-time two-way browser Voice Agent.

## Key Capabilities

- **Autonomous Lead Hunter (`/api/v3/stream-discover`)**: Real-time SSE lead discovery by niche & location with automatic CRM deduplication, clean brand-name extraction, and batch auditing.
- **Digital Footprint & Deep Audit (`v3/enricher.py`)**: Live website crawl for tech stack, ad pixels (Meta, Google Ads, GA4, TikTok, LinkedIn), TTFB speed, chat/booking/WhatsApp widgets, social profiles (found & missing), Google/Yelp/Trustpilot review listings, and **Executive PDF Audit Reports (`fpdf2`)**.
- **Local Competitor X-Ray & Intent Radar (`v3/intelligence.py`)**: Side-by-side benchmark against local rivals plus high-intent buying triggers (`AD-SPEND BLEEDER`, `HIRING SIGNAL`, `AFTER-HOURS LEAK`, `REPUTATION VELOCITY`).
- **Personalized Client Microsites (`/p/{slug}`)**: Unguessable token-protected private landing pages per prospect featuring live view tracking (with `?preview=1` owner mode), an interactive ROI leak calculator, downloadable PDF, 720p pitch video, and a **live embedded AI Receptionist** trained on the prospect's own website (protected by sliding-window IP rate limiting).
- **Live Two-Way Interactive Voice Agent (`/api/v3/voice-call/turn`)**: Talk live via browser microphone & speakers with an AI Sales Rep or Client Receptionist powered by Groq LLM + in-memory neural `edge-tts` speech synthesis.
- **3-Touch Outreach & Multimodal Pitch Studio (`v3/outreach.py`, `v3/media_pitch.py`)**: A/B email sequences, LinkedIn DMs, AI objection handler, and automated 720p animated waveform pitch videos (`Pillow` + `FFmpeg`).

## Quick Start (Local)

```bash
cd agent-service
python -m venv venv
# Windows: venv\Scripts\activate  |  macOS/Linux: source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # Add your GROQ_API_KEY and TAVILY_API_KEY
uvicorn main:app --host 127.0.0.1 --port 8000
```

Open **`http://localhost:8000/v3`** (or run `start-gtm.ps1` on Windows to launch FastAPI + n8n together).

## Run with Docker Compose

```bash
docker compose up --build
```

- **Kova GTM Dashboard**: `http://localhost:8000/v3`
- **n8n Orchestrator**: `http://localhost:5678`

## One-Click Cloud Deploy (Render)

1. Push this repository to GitHub (`.gitignore` already excludes `.env`, `venv/`, `*.db`, and `media/`).
2. In [Render](https://render.com), choose **New → Blueprint** and select this repo — `render.yaml` automatically builds the Docker container (with FFmpeg included) and checks `/health`.
3. Add `GROQ_API_KEY` and `TAVILY_API_KEY` in Render Environment Variables.

## Automated Tests

```bash
cd agent-service
pytest -v
```
