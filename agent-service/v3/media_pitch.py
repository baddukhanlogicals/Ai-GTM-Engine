import asyncio
import re
import subprocess
from pathlib import Path
from typing import Any, Dict

import edge_tts
from PIL import Image, ImageDraw, ImageFont

MEDIA_DIR = Path(__file__).resolve().parent.parent / "media"
PITCHES_DIR = MEDIA_DIR / "pitches"


def _load_font(size: int, bold: bool = False):
    candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        r"C:\Windows\Fonts\segoeuib.ttf" if bold else r"C:\Windows\Fonts\segoeui.ttf",
        r"C:\Windows\Fonts\arialbd.ttf" if bold else r"C:\Windows\Fonts\arial.ttf",
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf" if bold else "/System/Library/Fonts/Supplemental/Arial.ttf",
    ]
    for path in candidates:
        if Path(path).exists():
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                pass
    return ImageFont.load_default()


def _wrap_text(text: str, max_chars: int = 58) -> str:
    words = (text or "").split()
    lines, cur = [], []
    for w in words:
        if sum(len(x) for x in cur) + len(cur) + len(w) > max_chars:
            lines.append(" ".join(cur))
            cur = [w]
        else:
            cur.append(w)
    if cur:
        lines.append(" ".join(cur))
    return "\n".join(lines[:3])


def _render_card_png(lead: Dict[str, Any], enrichment: Dict[str, Any], out_png: Path) -> None:
    W, H = 1280, 720
    img = Image.new("RGB", (W, H), (10, 15, 28))
    draw = ImageDraw.Draw(img)

    # Subtle dark gradient panels
    draw.rounded_rectangle([40, 36, W - 40, H - 36], radius=24, fill=(15, 23, 42), outline=(30, 41, 59), width=2)
    draw.rectangle([40, 36, W - 40, 44], fill=(56, 189, 248))

    f_tag = _load_font(20, bold=True)
    f_title = _load_font(44, bold=True)
    f_sub = _load_font(22, bold=False)
    f_kpi_lbl = _load_font(16, bold=True)
    f_kpi_val = _load_font(30, bold=True)
    f_body = _load_font(22, bold=False)

    company = (lead.get("company") or "Target Account")[:36]
    domain = enrichment.get("domain") or lead.get("domain") or lead.get("website") or ""
    score = enrichment.get("opportunity_score", lead.get("score", 75))
    tier = enrichment.get("tier", lead.get("tier", "HOT"))
    leak = enrichment.get("revenue_leak", "$3,000 - $7,500 / mo")
    gaps = (enrichment.get("gaps") or ["Missing 24/7 AI lead capture & instant booking"])[:3]

    draw.text((80, 68), "AI GTM ENGINE v3  •  PERSONALIZED AUDIT BRIEF", font=f_tag, fill=(56, 189, 248))
    draw.text((80, 102), company, font=f_title, fill=(248, 250, 252))
    draw.text((80, 160), domain, font=f_sub, fill=(148, 163, 184))

    # 3 KPI Cards
    kpis = [
        ("OPPORTUNITY SCORE", f"{score} / 100", (56, 189, 248)),
        ("PRIORITY TIER", str(tier), (248, 113, 113) if tier == "HOT" else (251, 191, 36)),
        ("EST. MONTHLY LEAK", str(leak), (52, 211, 153)),
    ]
    kx = 80
    for lbl, val, color in kpis:
        draw.rounded_rectangle([kx, 210, kx + 350, 305], radius=14, fill=(22, 33, 56), outline=(51, 65, 85), width=1)
        draw.text((kx + 22, 226), lbl, font=f_kpi_lbl, fill=(148, 163, 184))
        draw.text((kx + 22, 254), val, font=f_kpi_val, fill=color)
        kx += 380

    # Top Gaps
    draw.text((80, 335), "KEY CONVERSION GAPS DETECTED:", font=f_tag, fill=(248, 113, 113))
    gy = 372
    for idx, g in enumerate(gaps, 1):
        draw.text((92, gy), f"{idx}. {_wrap_text(g, 74).splitlines()[0]}", font=f_body, fill=(226, 232, 240))
        gy += 38

    # Waveform footer slot
    draw.rounded_rectangle([80, 520, W - 80, 650], radius=16, fill=(11, 18, 34), outline=(30, 41, 59), width=1)
    draw.text((104, 534), "LIVE AI VOICEOVER BRIEFING", font=f_kpi_lbl, fill=(56, 189, 248))

    img.save(str(out_png))


async def generate_personalized_pitch(
    lead: Dict[str, Any],
    enrichment: Dict[str, Any],
    voice: str = "en-US-AndrewNeural",
) -> Dict[str, str]:
    PITCHES_DIR.mkdir(parents=True, exist_ok=True)
    slug = re.sub(r"[^a-z0-9]+", "_", (enrichment.get("domain") or lead.get("company") or "lead").lower()).strip("_") or "lead"

    audio_path = PITCHES_DIR / f"{slug}_voice.mp3"
    card_path = PITCHES_DIR / f"{slug}_card.png"
    video_path = PITCHES_DIR / f"{slug}_pitch.mp4"

    company = lead.get("company", "your team")
    contact = lead.get("contact_name") or "there"
    gaps = enrichment.get("gaps") or ["after-hours lead capture"]
    top_gap = gaps[0].split("(")[0].strip()
    leak = enrichment.get("revenue_leak") or "several thousand dollars per month"

    script = (
        f"Hey {contact}, I just ran a quick AI conversion audit on {company}'s website. "
        f"The biggest opportunity I spotted is: {top_gap}. "
        f"Plugging that with a 24 7 AI qualifier and instant booking flow typically recovers {leak}. "
        f"I attached your full PDF breakdown below — reply if you want me to walk you through it in ten minutes."
    )

    # 1) Generate Neural Voiceover via edge-tts
    comm = edge_tts.Communicate(script, voice=voice)
    await comm.save(str(audio_path))

    # 2) Render Branded Executive Audit Card PNG
    _render_card_png(lead, enrichment, card_path)

    # 3) Compose 1280x720 Animated Waveform Pitch Video via FFmpeg
    def _run_ffmpeg():
        cmd = [
            "ffmpeg", "-y",
            "-loop", "1", "-i", str(card_path),
            "-i", str(audio_path),
            "-filter_complex",
            "[1:a]showwaves=s=1080x84:mode=cline:rate=25:colors=0x38bdf8|0x818cf8[wave];"
            "[0:v][wave]overlay=100:556:shortest=1,format=yuv420p[v]",
            "-map", "[v]", "-map", "1:a",
            "-c:v", "libx264", "-preset", "fast", "-crf", "22",
            "-c:a", "aac", "-b:a", "128k",
            "-shortest", "-movflags", "+faststart",
            str(video_path),
        ]
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    await asyncio.to_thread(_run_ffmpeg)

    return {
        "script": script,
        "audio_url": f"/api/v3/media/pitches/{audio_path.name}",
        "video_url": f"/api/v3/media/pitches/{video_path.name}",
    }
