import os
import tempfile
import subprocess
import zipfile
import requests
import imageio_ffmpeg
import shutil

from fastapi import FastAPI, UploadFile, File, Form, HTTPException, Header
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask
from pydantic import BaseModel

app = FastAPI(title="GEM DUB AI API", version="3.2.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

ELEVENLABS_URL = "https://api.elevenlabs.io/v1/dubbing/project"

SUPPORTED_LANGUAGES = {
    "tajik": "tg",
    "persian": "fa",
    "russian": "ru",
}

MAX_FILE_SIZE = 200 * 1024 * 1024


def elevenlabs_headers():
    api_key = os.getenv("ELEVENLABS_API_KEY")
    if not api_key:
        raise HTTPException(status_code=500, detail="ELEVENLABS_API_KEY is not configured")
    return {"xi-api-key": api_key}


def check_response(response):
    if not response.ok:
        raise HTTPException(status_code=502, detail="ElevenLabs error: " + response.text[:1000])
    return response.json()


async def save_upload(video):
    suffix = os.path.splitext(video.filename)[1].lower()
    temp = tempfile.NamedTemporaryFile(delete=False, suffix=suffix)
    path = temp.name
    size = 0

    try:
        while True:
            chunk = await video.read(1024 * 1024)
            if not chunk:
                break
            size += len(chunk)
            if size > MAX_FILE_SIZE:
                raise HTTPException(status_code=413, detail="Video exceeds 200 MB limit")
            temp.write(chunk)
    finally:
        temp.close()

    if size == 0:
        os.remove(path)
        raise HTTPException(status_code=400, detail="Empty video")
    return path


@app.get("/")
def home():
    index_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html")
    if not os.path.isfile(index_path):
        raise HTTPException(status_code=404, detail="index.html not found")
    return FileResponse(index_path, media_type="text/html")


@app.get("/health")
def health():
    return {"app": "GEM DUB AI", "status": "healthy", "version": "3.2.0"}


# SUPABASE AUTHENTICATION AND USER WALLET
class AuthInput(BaseModel):
    email: str
    password: str


def supabase_config():
    url = (os.getenv("SUPABASE_URL") or "").rstrip("/")
    key = os.getenv("SUPABASE_SECRET_KEY") or ""
    if not url or not key:
        raise HTTPException(status_code=500, detail="Supabase is not configured on the server")
    return url, key


def supabase_error(response):
    try:
        data = response.json()
    except Exception:
        data = {}
    return str(
        data.get("msg")
        or data.get("message")
        or data.get("error_description")
        or data.get("error")
        or response.text[:500]
        or "Supabase request failed"
    )


@app.post("/api/auth/signup")
def signup(payload: AuthInput):
    email = payload.email.strip().lower()
    if "@" not in email or len(email) > 254:
        raise HTTPException(status_code=400, detail="Email нодуруст аст")
    if len(payload.password) < 8:
        raise HTTPException(status_code=400, detail="Парол бояд ҳадди ақал 8 аломат дошта бошад")

    url, key = supabase_config()
    try:
        response = requests.post(
            f"{url}/auth/v1/signup",
            headers={"apikey": key, "Content-Type": "application/json"},
            json={"email": email, "password": payload.password},
            timeout=30,
        )
    except requests.RequestException as exc:
        raise HTTPException(status_code=502, detail=str(exc))

    if not response.ok:
        raise HTTPException(status_code=400, detail=supabase_error(response))

    data = response.json()
    session = data.get("session") or {}
    user = data.get("user") or data
    return {
        "message": (
            "Сабти ном анҷом ёфт. Ба почтаи электронӣ рафта, суроғаи худро тасдиқ кунед."
            if not session.get("access_token")
            else "Сабти ном бомуваффақият анҷом ёфт."
        ),
        "user": {"id": user.get("id"), "email": user.get("email") or email},
        "access_token": session.get("access_token"),
        "refresh_token": session.get("refresh_token"),
    }


@app.post("/api/auth/login")
def login(payload: AuthInput):
    url, key = supabase_config()
    try:
        response = requests.post(
            f"{url}/auth/v1/token?grant_type=password",
            headers={"apikey": key, "Content-Type": "application/json"},
            json={"email": payload.email.strip().lower(), "password": payload.password},
            timeout=30,
        )
    except requests.RequestException as exc:
        raise HTTPException(status_code=502, detail=str(exc))

    if not response.ok:
        raise HTTPException(status_code=401, detail=supabase_error(response))

    data = response.json()
    user = data.get("user") or {}
    return {
        "access_token": data.get("access_token"),
        "refresh_token": data.get("refresh_token"),
        "user": {"id": user.get("id"), "email": user.get("email")},
    }


@app.get("/api/account")
def account(authorization: str = Header(default="")):
    if not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Аввал ворид шавед")
    access_token = authorization.split(" ", 1)[1].strip()
    if not access_token:
        raise HTTPException(status_code=401, detail="Токен нест")

    url, key = supabase_config()
    try:
        user_response = requests.get(
            f"{url}/auth/v1/user",
            headers={"apikey": key, "Authorization": f"Bearer {access_token}"},
            timeout=30,
        )
        if not user_response.ok:
            raise HTTPException(status_code=401, detail="Сессия ба охир расид. Аз нав ворид шавед.")

        user = user_response.json()
        user_id = user.get("id")
        if not user_id:
            raise HTTPException(status_code=401, detail="Корбар тасдиқ нашуд")

        wallet_response = requests.get(
            f"{url}/rest/v1/wallets",
            headers={"apikey": key, "Authorization": f"Bearer {access_token}"},
            params={"user_id": f"eq.{user_id}", "select": "balance", "limit": "1"},
            timeout=30,
        )
        if not wallet_response.ok:
            raise HTTPException(status_code=502, detail="Ҳамёни корбарро хонда нашуд")

        rows = wallet_response.json()
        balance = rows[0].get("balance", 0) if rows else 0
        return {
            "user_id": user_id,
            "email": user.get("email"),
            "balance": balance,
            "currency": "credit",
        }
    except requests.RequestException as exc:
        raise HTTPException(status_code=502, detail=str(exc))


# CREATE DUBBING PROJECT
@app.post("/api/v1/dubbing/create")
async def create_dubbing(
    video: UploadFile = File(...),
    languages: str = Form(...),
    source_language: str = Form("tr"),
    voice_mode: str = Form("multi"),
):
    if not video.filename:
        raise HTTPException(status_code=400, detail="Missing filename")

    allowed = (".mp4", ".mkv", ".mov", ".avi", ".webm")
    if not video.filename.lower().endswith(allowed):
        raise HTTPException(status_code=400, detail="Unsupported video")

    selected = [item.strip().lower() for item in languages.split(",") if item.strip()]
    if not 1 <= len(selected) <= 2:
        raise HTTPException(status_code=400, detail="Select one or two languages")
    if len(set(selected)) != len(selected):
        raise HTTPException(status_code=400, detail="Duplicate languages")
    if any(item not in SUPPORTED_LANGUAGES for item in selected):
        raise HTTPException(status_code=400, detail="Unsupported language")
    if voice_mode not in {"single", "multi"}:
        raise HTTPException(status_code=400, detail="Invalid voice mode")
    if source_language != "auto" and not source_language.strip():
        raise HTTPException(status_code=400, detail="Invalid source language")

    path = None
    try:
        headers = elevenlabs_headers()
        path = await save_upload(video)
        data = {
            "target_language": SUPPORTED_LANGUAGES[selected[0]],
            "model_id": "dubbing_v2",
            "reference": "GEM DUB AI",
        }
        if source_language != "auto":
            data["source_language"] = source_language

        with open(path, "rb") as source:
            response = requests.post(
                ELEVENLABS_URL,
                headers=headers,
                data=data,
                files={"file": (video.filename, source, video.content_type or "video/mp4")},
                timeout=300,
            )

        project = check_response(response)
        project_id = project.get("project_id")
        if not project_id:
            raise HTTPException(status_code=502, detail="Missing project ID")

        language_ids = {}
        if project.get("language_ids"):
            language_ids[selected[0]] = project["language_ids"][0]

        if len(selected) == 2:
            second_response = requests.post(
                f"{ELEVENLABS_URL}/{project_id}/language",
                headers=headers,
                json={"target_language": SUPPORTED_LANGUAGES[selected[1]]},
                timeout=60,
            )
            second_data = check_response(second_response)
            second_id = second_data.get("language_id")
            if not second_id:
                raise HTTPException(status_code=502, detail="Second language ID missing")
            language_ids[selected[1]] = second_id

        return {
            "app": "GEM DUB AI",
            "status": "created",
            "project_id": project_id,
            "project_status": project.get("status"),
            "languages": selected,
            "language_ids": language_ids,
            "voice_mode_requested": voice_mode,
            "message": "Real dubbing project created",
        }
    except HTTPException:
        raise
    except requests.RequestException as error:
        raise HTTPException(status_code=502, detail=str(error))
    finally:
        if path and os.path.exists(path):
            os.remove(path)


# CHECK DUBBING STATUS
@app.get("/api/v1/dubbing/status/{project_id}")
def dubbing_status(project_id: str):
    headers = elevenlabs_headers()
    response = requests.get(f"{ELEVENLABS_URL}/{project_id}", headers=headers, timeout=60)
    project = check_response(response)
    results = []

    for language_id in project.get("language_ids", []):
        language_response = requests.get(
            f"{ELEVENLABS_URL}/{project_id}/language/{language_id}",
            headers=headers,
            timeout=60,
        )
        language = check_response(language_response)
        results.append({
            "language_id": language_id,
            "language": language.get("target_language"),
            "status": language.get("status"),
            "outputs": language.get("outputs"),
            "error": language.get("error"),
        })

    return {
        "project_id": project_id,
        "project_status": project.get("status"),
        "languages": results,
    }


# RENDER DUBBED VIDEOS AND CREATE ZIP
@app.post("/api/v1/dubbing/render/{project_id}")
async def render_dubbing(
    project_id: str,
    video: UploadFile = File(...),
    languages: str = Form(...),
):
    selected = [item.strip().lower() for item in languages.split(",") if item.strip()]
    if not 1 <= len(selected) <= 2:
        raise HTTPException(status_code=400, detail="Select one or two languages")
    if len(set(selected)) != len(selected):
        raise HTTPException(status_code=400, detail="Duplicate languages")
    if any(item not in SUPPORTED_LANGUAGES for item in selected):
        raise HTTPException(status_code=400, detail="Unsupported language")
    if not video.filename:
        raise HTTPException(status_code=400, detail="Missing filename")

    headers = elevenlabs_headers()
    video_path = None
    zip_path = None
    output_dir = None

    try:
        project_response = requests.get(f"{ELEVENLABS_URL}/{project_id}", headers=headers, timeout=60)
        project = check_response(project_response)
        if project.get("status") != "ready":
            raise HTTPException(status_code=409, detail="Dubbing project is not ready")

        language_map = {}
        for language_id in project.get("language_ids", []):
            language_response = requests.get(
                f"{ELEVENLABS_URL}/{project_id}/language/{language_id}",
                headers=headers,
                timeout=60,
            )
            language_data = check_response(language_response)
            language_map[language_data.get("target_language")] = (language_id, language_data)

        for selected_language in selected:
            code = SUPPORTED_LANGUAGES[selected_language]
            if code not in language_map:
                raise HTTPException(status_code=404, detail=f"Dubbing language not found: {selected_language}")
            if language_map[code][1].get("status") != "completed":
                raise HTTPException(status_code=409, detail=f"Dubbing is not completed: {selected_language}")

        video_path = await save_upload(video)
        ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
        output_dir = tempfile.mkdtemp(prefix="gemdub_")
        output_files = []

        for selected_language in selected:
            code = SUPPORTED_LANGUAGES[selected_language]
            language_id, language_data = language_map[code]
            audio_url = (language_data.get("outputs") or {}).get("lossless_audio")
            if not audio_url:
                raise HTTPException(status_code=502, detail=f"Dubbed audio unavailable: {selected_language}")

            audio_response = requests.get(audio_url, timeout=300)
            if not audio_response.ok:
                raise HTTPException(status_code=502, detail="Could not download dubbed audio")

            audio_path = os.path.join(output_dir, selected_language + ".flac")
            with open(audio_path, "wb") as audio_file:
                audio_file.write(audio_response.content)

            output_path = os.path.join(output_dir, "GEM_DUB_AI_" + selected_language + ".mp4")
            result = subprocess.run(
                [
                    ffmpeg, "-y", "-i", video_path, "-i", audio_path,
                    "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy",
                    "-c:a", "aac", "-b:a", "192k", "-shortest",
                    "-movflags", "+faststart", output_path,
                ],
                capture_output=True,
                text=True,
                timeout=600,
            )
            if result.returncode != 0 or not os.path.exists(output_path):
                raise HTTPException(status_code=500, detail="Video rendering failed: " + result.stderr[-1000:])
            output_files.append(output_path)

        zip_file = tempfile.NamedTemporaryFile(delete=False, suffix=".zip")
        zip_path = zip_file.name
        zip_file.close()

        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as archive:
            for output_path in output_files:
                archive.write(output_path, os.path.basename(output_path))

        return FileResponse(
            zip_path,
            media_type="application/zip",
            filename="GEM_DUB_AI_results.zip",
            background=BackgroundTask(os.remove, zip_path),
        )
    except HTTPException:
        raise
    except requests.RequestException as error:
        raise HTTPException(status_code=502, detail=str(error))
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=504, detail="Video rendering timed out")
    finally:
        if video_path and os.path.exists(video_path):
            os.remove(video_path)
        if output_dir and os.path.exists(output_dir):
            shutil.rmtree(output_dir)
