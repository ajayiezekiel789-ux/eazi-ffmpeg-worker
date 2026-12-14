import asyncio
import hashlib
import os
import subprocess
import tempfile
import time
from urllib.parse import urlparse
import edge_tts
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel
import requests

app = FastAPI()

# Default to Nigerian English male voice; override anytime via EDGE_TTS_VOICE on Railway
# Options: "en-NG-AbeoNeural", "en-NG-EzinneNeural", "en-US-AndrewNeural", "en-US-AriaNeural"
EDGE_TTS_VOICE = os.getenv("EDGE_TTS_VOICE", "en-NG-AbeoNeural")
EDGE_TTS_RATE = os.getenv("EDGE_TTS_RATE", "+0%")

CLOUDINARY_CLOUD_NAME = os.environ["CLOUDINARY_CLOUD_NAME"]
CLOUDINARY_API_KEY = os.environ["CLOUDINARY_API_KEY"]
CLOUDINARY_API_SECRET = os.environ["CLOUDINARY_API_SECRET"]

FONT_NAME = "DejaVu Sans"


class RenderRequest(BaseModel):
    data: list[dict]


def is_video_url(url: str) -> bool:
    path = urlparse(url).path.lower()
    return path.endswith((".mp4", ".mov", ".webm", ".m4v")) or "/videos/" in url.lower()


def download_stream_to_file(url: str, out_path: str, timeout: int = 90) -> None:
    # Stream in chunks so large stock clips don't spike RAM at once
    with requests.get(url, stream=True, timeout=timeout) as resp:
        resp.raise_for_status()
        with open(out_path, "wb") as f:
            for chunk in resp.iter_content(chunk_size=65536):
                if chunk:
                    f.write(chunk)


def format_ass_time(seconds: float) -> str:
    seconds = max(0.0, seconds)
    hrs = int(seconds // 3600)
    mins = int((seconds % 3600) // 60)
    secs = int(seconds % 60)
    cs = int(round((seconds - int(seconds)) * 100))
    if cs >= 100:
        secs += 1
        cs = 0
    return f"{hrs}:{mins:02d}:{secs:02d}.{cs:02d}"


def escape_ass_text(text: str) -> str:
    return (
        text.replace("\\", "\\\\")
        .replace("{", "\\{")
        .replace("}", "\\}")
        .replace("\n", " ")
    )


async def synth_audio(text: str, out_path: str) -> list[dict]:
    """Generate MP3 audio via Edge TTS and collect exact word-level timestamps."""
    communicate = edge_tts.Communicate(
        text=text.strip(),
        voice=EDGE_TTS_VOICE,
        rate=EDGE_TTS_RATE,
        boundary="WordBoundary",
    )
    words: list[dict] = []
    with open(out_path, "wb") as audio_file:
        async for chunk in communicate.stream():
            chunk_type = chunk.get("type")
            if chunk_type == "audio":
                audio_file.write(chunk["data"])
            elif chunk_type == "WordBoundary":
                word_text = chunk.get("text", "").strip()
                if word_text:
                    # Edge TTS offsets & durations are in 100-nanosecond ticks (1s = 10,000,000 ticks)
                    start_s = chunk["offset"] / 10_000_000.0
                    dur_s = max(0.08, chunk["duration"] / 10_000_000.0)
                    words.append(
                        {
                            "text": word_text,
                            "start": start_s,
                            "end": start_s + dur_s,
                        }
                    )
    return words


def build_animated_ass(words: list[dict], fallback_text: str, ass_path: str) -> None:
    """
    Create CapCut-style 3-word phrase chunks with:
    - Subtle pop-in scale animation (114% -> 100%) on each phrase
    - Active spoken word highlighted in Warm Gold (#FFE600) while surrounding words stay White
    """
    # ASS colors are &HAABBGGRR: White = &H00FFFFFF, Warm Gold (#FFE600) = &H0000E6FF
    white_color = "&H00FFFFFF"
    gold_color = "&H0000E6FF"

    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Caption,{FONT_NAME},68,{white_color},{gold_color},&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,5,3,2,60,60,440,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    events: list[str] = []

    if words:
        chunk_size = 3
        chunks = [words[i : i + chunk_size] for i in range(0, len(words), chunk_size)]

        for chunk in chunks:
            for active_idx, active_word in enumerate(chunk):
                seg_start = active_word["start"]
                if active_idx + 1 < len(chunk):
                    seg_end = max(seg_start + 0.06, chunk[active_idx + 1]["start"])
                else:
                    seg_end = active_word["end"] + 0.08

                # Subtle pop-in only when the 3-word phrase first appears
                pop_tag = (
                    r"\fscx114\fscy114\t(0,90,\fscx100\fscy100)"
                    if active_idx == 0
                    else ""
                )

                styled_parts = []
                for idx, w in enumerate(chunk):
                    clean_w = escape_ass_text(w["text"])
                    if idx == active_idx:
                        styled_parts.append(f"{{\\c{gold_color}}}{clean_w}{{\\c{white_color}}}")
                    else:
                        styled_parts.append(clean_w)

                line_body = " ".join(styled_parts)
                prefix = f"{{{pop_tag}}}" if pop_tag else ""
                events.append(
                    f"Dialogue: 0,{format_ass_time(seg_start)},{format_ass_time(seg_end)},Caption,,0,0,0,,{prefix}{line_body}"
                )
    elif fallback_text.strip():
        clean_fb = escape_ass_text(fallback_text.strip())
        events.append(
            f"Dialogue: 0,0:00:00.00,0:00:15.00,Caption,,0,0,0,,{{\\fscx114\\fscy114\\t(0,110,\\fscx100\\fscy100)}}{clean_fb}"
        )

    with open(ass_path, "w", encoding="utf-8") as f:
        f.write(header + "\n".join(events) + "\n")


def upload_to_cloudinary(mp4_path: str) -> str:
    timestamp = str(int(time.time()))
    sig_raw = f"timestamp={timestamp}{CLOUDINARY_API_SECRET}".encode("utf-8")
    signature = hashlib.sha1(sig_raw).hexdigest()
    upload_url = f"https://api.cloudinary.com/v1_1/{CLOUDINARY_CLOUD_NAME}/video/upload"
    with open(mp4_path, "rb") as f:
        resp = requests.post(
            upload_url,
            data={
                "api_key": CLOUDINARY_API_KEY,
                "timestamp": timestamp,
                "signature": signature,
            },
            files={"file": f},
            timeout=120,
        )
    resp.raise_for_status()
    return resp.json()["secure_url"]


@app.post("/render")
async def render_video(req: RenderRequest):
    raw_data = req.data
    if not raw_data:
        raise HTTPException(status_code=400, detail="No scenes provided")

    if isinstance(raw_data[0], dict) and isinstance(raw_data[0].get("scenes"), list):
        scenes = raw_data[0]["scenes"]
    else:
        scenes = raw_data

    with tempfile.TemporaryDirectory() as tmp:
        clip_paths = []
        for idx, item in enumerate(scenes):
            sc = item.get("scenes", item) if isinstance(item, dict) else item
            media_url = sc.get("video_url") or sc.get("image_url")
            if not media_url:
                raise HTTPException(status_code=400, detail=f"Missing media URL on scene {idx}")

            voice_text = sc["voiceover"]
            fallback_caption = sc.get("on_screen_text", "")
            aud_path = os.path.join(tmp, f"scene_{idx}.mp3")
            ass_path = os.path.join(tmp, f"scene_{idx}.ass")
            clip_path = os.path.join(tmp, f"clip_{idx}.mp4")

            video_mode = is_video_url(media_url)
            src_ext = ".mp4" if video_mode else ".jpg"
            src_path = os.path.join(tmp, f"scene_{idx}{src_ext}")

            download_stream_to_file(media_url, src_path)
            word_timings = await synth_audio(voice_text, aud_path)
            build_animated_ass(word_timings, fallback_caption, ass_path)

            # Escape path for FFmpeg ass filter
            escaped_ass = ass_path.replace("\\", "/").replace(":", "\\:")

            # Full-bleed 1080x1920 (9:16) crop + 30fps normalization + subtle readability tint + animated captions
            vf = (
                "scale=1080:1920:force_original_aspect_ratio=increase,"
                "crop=1080:1920,setsar=1,fps=30,eq=brightness=-0.08,"
                f"ass='{escaped_ass}',format=yuv420p"
            )

            if video_mode:
                cmd = [
                    "ffmpeg",
                    "-y",
                    "-stream_loop",
                    "-1",
                    "-i",
                    src_path,
                    "-i",
                    aud_path,
                    "-vf",
                    vf,
                    "-map",
                    "0:v:0",
                    "-map",
                    "1:a:0",
                    "-c:v",
                    "libx264",
                    "-preset",
                    "ultrafast",
                    "-threads",
                    "1",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "128k",
                    "-shortest",
                    clip_path,
                ]
            else:
                cmd = [
                    "ffmpeg",
                    "-y",
                    "-loop",
                    "1",
                    "-i",
                    src_path,
                    "-i",
                    aud_path,
                    "-vf",
                    vf,
                    "-map",
                    "0:v:0",
                    "-map",
                    "1:a:0",
                    "-c:v",
                    "libx264",
                    "-preset",
                    "ultrafast",
                    "-threads",
                    "1",
                    "-tune",
                    "stillimage",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "128k",
                    "-shortest",
                    clip_path,
                ]

            subprocess.run(cmd, check=True)
            clip_paths.append(clip_path)

            if os.path.exists(src_path):
                os.remove(src_path)

        concat_txt = os.path.join(tmp, "concat.txt")
        with open(concat_txt, "w") as f:
            for cp in clip_paths:
                f.write(f"file '{cp}'\n")

        final_mp4 = os.path.join(tmp, "final.mp4")
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                concat_txt,
                "-c",
                "copy",
                final_mp4,
            ],
            check=True,
        )

        video_url = upload_to_cloudinary(final_mp4)
        return {"url": video_url}
