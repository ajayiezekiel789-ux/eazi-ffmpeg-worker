import asyncio
import hashlib
import os
import subprocess
import tempfile
import textwrap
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

FONT_PATH = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"


class RenderRequest(BaseModel):
    data: list[dict]


def escape_drawtext(text: str) -> str:
    wrapped = "\n".join(textwrap.wrap(text.strip(), width=26)) if text.strip() else ""
    return (
        wrapped.replace("\\", "\\\\")
        .replace(":", "\\:")
        .replace("'", "\\'")
        .replace("%", "\\%")
    )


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


async def synth_audio(text: str, out_path: str) -> None:
    communicate = edge_tts.Communicate(
        text=text.strip(),
        voice=EDGE_TTS_VOICE,
        rate=EDGE_TTS_RATE,
    )
    await communicate.save(out_path)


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
            caption_text = escape_drawtext(sc.get("on_screen_text", ""))
            aud_path = os.path.join(tmp, f"scene_{idx}.mp3")
            clip_path = os.path.join(tmp, f"clip_{idx}.mp4")

            video_mode = is_video_url(media_url)
            src_ext = ".mp4" if video_mode else ".jpg"
            src_path = os.path.join(tmp, f"scene_{idx}{src_ext}")

            download_stream_to_file(media_url, src_path)
            await synth_audio(voice_text, aud_path)

            # Full-bleed 1080x1920 (9:16) crop + 30fps normalization + subtle readability tint
            vf = (
                "scale=1080:1920:force_original_aspect_ratio=increase,"
                "crop=1080:1920,setsar=1,fps=30,eq=brightness=-0.08,format=yuv420p"
            )
            if caption_text:
                vf += (
                    f",drawtext=fontfile={FONT_PATH}:text='{caption_text}':"
                    "fontcolor=white:fontsize=54:box=1:boxcolor=black@0.65:boxborderw=18:"
                    "x=(w-text_w)/2:y=h*0.72"
                )

            if video_mode:
                # Loop video clip if shorter than voiceover, strip stock clip audio (-an),
                # and stop cleanly when voiceover finishes (-shortest)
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
                # Static image fallback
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

            # Free downloaded source media immediately after encoding the scene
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
