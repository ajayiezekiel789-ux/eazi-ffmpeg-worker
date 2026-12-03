import asyncio
import hashlib
import os
import subprocess
import tempfile
import textwrap
import time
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
            img_url = sc["image_url"]
            voice_text = sc["voiceover"]
            caption_text = escape_drawtext(sc.get("on_screen_text", ""))
            img_path = os.path.join(tmp, f"scene_{idx}.jpg")
            aud_path = os.path.join(tmp, f"scene_{idx}.mp3")
            clip_path = os.path.join(tmp, f"clip_{idx}.mp4")

            img_resp = requests.get(img_url, timeout=60)
            img_resp.raise_for_status()
            with open(img_path, "wb") as f:
                f.write(img_resp.content)

            await synth_audio(voice_text, aud_path)

            vf = (
                "scale=1080:1920:force_original_aspect_ratio=decrease,"
                "pad=1080:1920:(ow-iw)/2:(oh-ih)/2:black,format=yuv420p"
            )
            if caption_text:
                vf += (
                    f",drawtext=fontfile={FONT_PATH}:text='{caption_text}':"
                    "fontcolor=white:fontsize=54:box=1:boxcolor=black@0.65:boxborderw=18:"
                    "x=(w-text_w)/2:y=h*0.72"
                )

            cmd = [
                "ffmpeg",
                "-y",
                "-loop",
                "1",
                "-i",
                img_path,
                "-i",
                aud_path,
                "-vf",
                vf,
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
