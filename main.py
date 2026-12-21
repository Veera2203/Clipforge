
from fastapi import FastAPI, UploadFile, File, Form, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from pathlib import Path
from faster_whisper import WhisperModel
from scenedetect import open_video, SceneManager
from scenedetect.detectors import ContentDetector
import subprocess
import uuid
import shutil
import re
import sys

ROOT = Path(__file__).parent
WORK = ROOT / "workspace"
UPLOADS = WORK / "uploads"
OUTPUTS = WORK / "clips"

for folder in (UPLOADS, OUTPUTS):
    folder.mkdir(parents=True, exist_ok=True)

app = FastAPI(title="ClipForge AI Clipper")
app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")


def run(cmd):
    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, check=True
        )
        return result.stdout
    except subprocess.CalledProcessError as e:
        detail = (e.stderr or e.stdout or "Media processing failed")[-3000:]
        raise HTTPException(status_code=400, detail=detail)


def duration(path):
    output = run([
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        str(path)
    ])
    return float(output.strip())


def safe_name(name):
    return re.sub(r"[^a-zA-Z0-9_.-]", "_", name)[:80] or "video"


def find_video(video_id):
    if not re.fullmatch(r"[a-fA-F0-9]{12}", video_id):
        raise HTTPException(400, "Invalid video ID.")

    files = (
        list(UPLOADS.glob(video_id + "_*"))
        + list(UPLOADS.glob(video_id + ".*"))
    )
    files = [f for f in files if f.is_file()]

    if not files:
        raise HTTPException(404, "Video not found. Upload it again.")

    return files[0]


# Whisper loads only when subtitles are requested.
whisper_model = None


def get_whisper_model():
    global whisper_model

    if whisper_model is None:
        whisper_model = WhisperModel(
            "tiny",
            device="cpu",
            compute_type="int8"
        )

    return whisper_model


def srt_timestamp(seconds):
    milliseconds = max(0, round(seconds * 1000))
    hours, milliseconds = divmod(milliseconds, 3600000)
    minutes, milliseconds = divmod(milliseconds, 60000)
    seconds_part, milliseconds = divmod(milliseconds, 1000)

    return (
        f"{hours:02}:"
        f"{minutes:02}:"
        f"{seconds_part:02},"
        f"{milliseconds:03}"
    )


def generate_subtitles(src, video_id):
    model = get_whisper_model()

    segments, info = model.transcribe(
        str(src),
        vad_filter=True,
        beam_size=5
    )

    subtitle_file = OUTPUTS / f"{video_id}_subtitles.srt"
    count = 0

    with subtitle_file.open("w", encoding="utf-8-sig") as f:
        for i, segment in enumerate(segments, 1):
            text = segment.text.strip()

            if not text:
                continue

            f.write(f"{i}\n")
            f.write(
                f"{srt_timestamp(segment.start)} --> "
                f"{srt_timestamp(segment.end)}\n"
            )
            f.write(f"{text}\n\n")
            count += 1

    if count == 0:
        raise HTTPException(400, "No speech was detected in this video.")

    print("Detected language:", info.language)
    print("Subtitle segments:", count)

    return subtitle_file


def make_clip_srt(source_srt, output_srt, clip_start, clip_end):
    content = source_srt.read_text(encoding="utf-8-sig")
    blocks = re.split(r"\r?\n\s*\r?\n", content.strip())
    output_blocks = []

    def to_seconds(value):
        h, m, rest = value.split(":")
        seconds, milliseconds = rest.split(",")

        return (
            int(h) * 3600
            + int(m) * 60
            + int(seconds)
            + int(milliseconds) / 1000
        )

    for block in blocks:
        lines = block.splitlines()

        if len(lines) < 3:
            continue

        match = re.match(r"(.+?)\s+-->\s+(.+)", lines[1])

        if not match:
            continue

        start = to_seconds(match.group(1))
        end = to_seconds(match.group(2))

        if end <= clip_start or start >= clip_end:
            continue

        new_start = max(start, clip_start) - clip_start
        new_end = min(end, clip_end) - clip_start

        if new_end <= new_start:
            continue

        output_blocks.append(
            f"{len(output_blocks) + 1}\n"
            f"{srt_timestamp(new_start)} --> "
            f"{srt_timestamp(new_end)}\n"
            + "\n".join(lines[2:])
        )

    output_srt.write_text(
        "\n\n".join(output_blocks) + "\n",
        encoding="utf-8-sig"
    )

    return len(output_blocks)


def detect_scenes(src, total_duration):
    """Detect visual shot boundaries using PySceneDetect."""

    try:
        video = open_video(str(src))
        manager = SceneManager()

        manager.add_detector(
            ContentDetector(
                threshold=27.0,
                min_scene_len=30
            )
        )

        manager.detect_scenes(video, show_progress=False)
        detected = manager.get_scene_list()

        scenes = []

        for start_tc, end_tc in detected:
            start = max(0.0, start_tc.get_seconds())
            end = min(total_duration, end_tc.get_seconds())

            if end - start >= 0.5:
                scenes.append((start, end))

        if not scenes:
            return [(0.0, total_duration)]

        if scenes[0][0] > 0.05:
            scenes.insert(0, (0.0, scenes[0][0]))

        if scenes[-1][1] < total_duration - 0.05:
            scenes.append((scenes[-1][1], total_duration))

        return scenes

    except Exception as exc:
        print("Scene detection failed:", exc)
        return [(0.0, total_duration)]


def group_scenes(scenes, target_seconds):
    """Group adjacent scenes into continuous clips."""

    if not scenes:
        return []

    target = max(3.0, min(float(target_seconds), 600.0))

    groups = []
    group_start = scenes[0][0]
    group_end = scenes[0][1]

    for start, end in scenes[1:]:
        if group_end - group_start >= target:
            groups.append((group_start, group_end))
            group_start = start

        group_end = end

    if group_end > group_start:
        groups.append((group_start, group_end))

    return groups


class ClipRequest(BaseModel):
    video_id: str
    mode: str = "manual"
    duration: float = 30
    timestamps: list[dict] = Field(default_factory=list)
    aspect_ratio: str = "9:16"
    subtitles: bool = False


@app.get("/")
def home():
    return FileResponse(ROOT / "static" / "index.html")


@app.post("/api/upload")
async def upload(video: UploadFile = File(...)):
    if not video.filename.lower().endswith(
        (".mp4", ".mov", ".mkv", ".webm", ".m4v")
    ):
        raise HTTPException(
            400,
            "Upload an MP4, MOV, MKV, WEBM or M4V video."
        )

    video_id = uuid.uuid4().hex[:12]
    path = UPLOADS / f"{video_id}_{safe_name(video.filename)}"

    with path.open("wb") as f:
        shutil.copyfileobj(video.file, f)

    try:
        seconds = duration(path)
    except Exception:
        path.unlink(missing_ok=True)
        raise

    return {
        "video_id": video_id,
        "filename": video.filename,
        "duration": seconds
    }


@app.post("/api/youtube")
def youtube(url: str = Form(...)):
    clean_url = url.strip()

    if not re.match(
        r"^https?://(www\.)?(youtube\.com|youtu\.be)/",
        clean_url
    ):
        raise HTTPException(400, "Enter a valid YouTube URL.")

    video_id = uuid.uuid4().hex[:12]
    target = UPLOADS / f"{video_id}.%(ext)s"

    command = [
        sys.executable,
        "-m",
        "yt_dlp",
        "--no-playlist",
        "--js-runtimes",
        "deno",
        "--remote-components",
        "ejs:github",
        "-f",
        "bv*[ext=mp4]+ba[ext=m4a]/b[ext=mp4]/b",
        "--merge-output-format",
        "mp4",
        "-o",
        str(target),
        clean_url
    ]

    try:
        run(command)

    except HTTPException as exc:
        message = str(exc.detail)

        if "429" in message or "403" in message:
            raise HTTPException(
                status_code=502,
                detail=(
                    "YouTube blocked this server request (HTTP 403/429). "
                    "Try uploading the video file directly instead. "
                    "Render's server IP may be restricted by YouTube."
                )
            )

        raise

    matches = list(UPLOADS.glob(f"{video_id}.*"))

    if not matches:
        raise HTTPException(
            400,
            "Could not download this video. Check access and permissions."
        )

    path = matches[0]

    return {
        "video_id": video_id,
        "filename": path.name,
        "duration": duration(path)
    }


@app.post("/api/transcribe")
def transcribe_video(video_id: str = Form(...)):
    src = find_video(video_id)
    model = get_whisper_model()

    segments, info = model.transcribe(
        str(src),
        vad_filter=True,
        beam_size=5
    )

    transcript = [
        {
            "start": round(s.start, 2),
            "end": round(s.end, 2),
            "text": s.text.strip()
        }
        for s in segments
    ]

    return {
        "video_id": video_id,
        "language": info.language,
        "transcript": transcript
    }


@app.post("/api/clips")
def create_clips(req: ClipRequest):
    src = find_video(req.video_id)
    total = duration(src)

    if total <= 0:
        raise HTTPException(
            400,
            "The uploaded video has no valid duration."
        )

    if req.mode not in ("auto", "manual", "custom"):
        raise HTTPException(400, "Invalid clipping mode.")

    if req.mode == "auto":
        print("Detecting visual scenes across the full video...")

        detected_scenes = detect_scenes(src, total)
        ranges = group_scenes(detected_scenes, req.duration)

        print(
            f"Detected {len(detected_scenes)} visual segments; "
            f"creating {len(ranges)} continuous clips."
        )

    else:
        ranges = []

        for item in req.timestamps:
            try:
                start = float(item["start"])
                end = float(item["end"])

                if start < 0 or end <= start or start >= total:
                    continue

                ranges.append((start, min(end, total)))

            except (KeyError, TypeError, ValueError):
                continue

        ranges.sort(key=lambda x: x[0])

    if not ranges:
        raise HTTPException(
            400,
            "No valid clips could be created. Check your timestamps."
        )

    ratios = {
        "9:16": (1080, 1920),
        "16:9": (1920, 1080),
        "1:1": (1080, 1080),
        "4:5": (1080, 1350)
    }

    if req.aspect_ratio not in ratios:
        raise HTTPException(400, "Invalid aspect ratio.")

    width, height = ratios[req.aspect_ratio]

    subtitle_file = (
        generate_subtitles(src, req.video_id)
        if req.subtitles else None
    )

    results = []

    for i, (start, end) in enumerate(ranges, 1):
        out = OUTPUTS / f"{req.video_id}_clip_{i:03d}.mp4"

        video_filter = (
            f"scale={width}:{height}:force_original_aspect_ratio=increase,"
            f"crop={width}:{height},setsar=1"
        )

        if subtitle_file:
            clip_srt = OUTPUTS / f"{req.video_id}_clip_{i:03d}.srt"

            subtitle_count = make_clip_srt(
                subtitle_file,
                clip_srt,
                start,
                end
            )

            if subtitle_count:
                srt_path = str(clip_srt.resolve()).replace("\\", "/")
                srt_path = srt_path.replace(":", r"\:").replace("'", r"\'")

                video_filter += (
                    f",subtitles='{srt_path}':"
                    "force_style='FontName=Arial,FontSize=18,"
                    "PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,"
                    "Outline=2,Alignment=2,MarginV=50'"
                )

        run([
            "ffmpeg",
            "-y",
            "-ss",
            str(start),
            "-i",
            str(src),
            "-t",
            str(end - start),
            "-vf",
            video_filter,
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "23",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-movflags",
            "+faststart",
            str(out)
        ])

        results.append({
            "name": out.name,
            "url": f"/api/download/{out.name}",
            "start": round(start, 2),
            "end": round(end, 2),
            "aspect_ratio": req.aspect_ratio,
            "subtitles": req.subtitles
        })

    return {
        "clips": results,
        "message": (
            f"Created {len(results)} continuous clip(s) from the full video "
            f"in {req.aspect_ratio} format. "
            f"Subtitles: {'ON' if req.subtitles else 'OFF'}."
        )
    }


@app.get("/api/download/{name}")
def download(name: str):
    filename = Path(name).name

    if filename != name or not filename.endswith(".mp4"):
        raise HTTPException(400, "Invalid clip filename.")

    path = OUTPUTS / filename

    if not path.is_file():
        raise HTTPException(404, f"Clip not found: {filename}")

    return FileResponse(
        path,
        media_type="video/mp4",
        filename=filename
    )
