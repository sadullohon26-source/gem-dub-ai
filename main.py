import os
import re
import math
import tempfile
import subprocess
import zipfile
import shutil
import requests
import imageio_ffmpeg

from fastapi import FastAPI, UploadFile, File, Form, HTTPException, Header
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask
from pydantic import BaseModel

app = FastAPI(title="GEM DUB AI API", version="4.3.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

ELEVENLABS_URL = "https://api.elevenlabs.io/v1/dubbing/project"
LANGUAGES = {"tajik": "tg", "persian": "fa", "russian": "ru"}
SUPPORTED_CODES = {"tg", "fa", "ru"}
MAX_FILE_SIZE = 200 * 1024 * 1024


# Database operations use the Supabase service key.
def config():
    url = (os.getenv("SUPABASE_URL") or "").rstrip("/")
    key = os.getenv("SUPABASE_SECRET_KEY") or ""
    if not url or not key:
        raise HTTPException(500, "Supabase is not configured")
    return url, key


# Authentication operations use the public/anon key.
def auth_config():
    url = (os.getenv("SUPABASE_URL") or "").rstrip("/")
    key = (
        os.getenv("SUPABASE_ANON_KEY")
        or os.getenv("SUPABASE_PUBLISHABLE_KEY")
        or ""
    )
    if not url or not key:
        raise HTTPException(500, "SUPABASE_ANON_KEY is not configured")
    return url, key


def request_headers(key):
    return {
        "apikey": key,
        "Authorization": f"Bearer {key}"
    }


def rpc(name, payload):
    url, key = config()
    try:
        response = requests.post(
            f"{url}/rest/v1/rpc/{name}",
            headers={
                **request_headers(key),
                "Content-Type": "application/json"
            },
            json=payload,
            timeout=45,
        )
    except requests.RequestException as exc:
        raise HTTPException(502, f"Database connection failed: {exc}")

    if not response.ok:
        raise HTTPException(
            502,
            f"Database operation failed: {response.text[:500]}"
        )

    try:
        return response.json()
    except ValueError:
        return response.text


def auth_user(authorization):
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(401, "Аввал ба ҳисоби худ ворид шавед")

    token = authorization.split(" ", 1)[1].strip()

    if not token:
        raise HTTPException(401, "Сессия нодуруст аст")

    url, key = auth_config()

    try:
        response = requests.get(
            f"{url}/auth/v1/user",
            headers={
                "apikey": key,
                "Authorization": f"Bearer {token}"
            },
            timeout=30,
        )
    except requests.RequestException as exc:
        raise HTTPException(502, f"Auth connection failed: {exc}")

    if not response.ok:
        raise HTTPException(
            401,
            "Сессия ба охир расид. Аз нав ворид шавед."
        )

    user = response.json()

    if not user.get("id"):
        raise HTTPException(401, "Корбар тасдиқ нашуд")

    return user


def owned_job(user_id, project_id):
    url, key = config()

    try:
        response = requests.get(
            f"{url}/rest/v1/dubbing_jobs",
            headers=request_headers(key),
            params={
                "select": "id,user_id,project_id,languages,credits,status",
                "user_id": f"eq.{user_id}",
                "project_id": f"eq.{project_id}",
                "limit": "1",
            },
            timeout=30,
        )
    except requests.RequestException as exc:
        raise HTTPException(502, f"Database connection failed: {exc}")

    if not response.ok:
        raise HTTPException(502, "Санҷиши соҳиби лоиҳа ноком шуд")

    rows = response.json()

    if not rows:
        raise HTTPException(404, "Лоиҳа ёфт нашуд")

    return rows[0]


def set_job_status(job_id, status):
    url, key = config()

    try:
        response = requests.patch(
            f"{url}/rest/v1/dubbing_jobs",
            headers={
                **request_headers(key),
                "Content-Type": "application/json",
                "Prefer": "return=minimal",
            },
            params={"id": f"eq.{job_id}"},
            json={"status": status},
            timeout=30,
        )
    except requests.RequestException as exc:
        raise HTTPException(502, f"Database connection failed: {exc}")

    if not response.ok:
        raise HTTPException(502, "Навсозии ҳолати лоиҳа ноком шуд")


def refund_job(job_id):
    return rpc(
        "gemdub_refund_dubbing_job",
        {"p_job_id": job_id}
    )


def reserve_job(user_id, credits, languages):
    result = rpc(
        "gemdub_reserve_dubbing_job",
        {
            "p_user_id": user_id,
            "p_credits": credits,
            "p_languages": languages,
        },
    )

    if isinstance(result, list):
        result = result[0] if result else None

    if isinstance(result, dict):
        result = (
            result.get("gemdub_reserve_dubbing_job")
            or result.get("id")
            or result.get("job_id")
        )

    job_id = str(result or "").strip().strip('"')

    if not re.fullmatch(r"[0-9a-fA-F-]{36}", job_id):
        raise HTTPException(502, "Reservation returned invalid job ID")

    return job_id


def link_project(job_id, project_id):
    result = rpc(
        "gemdub_link_dubbing_project",
        {
            "p_job_id": job_id,
            "p_project_id": project_id
        },
    )

    if result is False or result == [False]:
        raise HTTPException(502, "Could not link project to account")


def eleven_headers():
    key = os.getenv("ELEVENLABS_API_KEY")

    if not key:
        raise HTTPException(
            500,
            "ELEVENLABS_API_KEY is not configured"
        )

    return {"xi-api-key": key}


def api_json(response):
    if not response.ok:
        raise HTTPException(
            502,
            "ElevenLabs: " + response.text[:1000]
        )

    try:
        return response.json()
    except ValueError:
        raise HTTPException(
            502,
            "ElevenLabs returned invalid JSON"
        )


async def save_upload(upload):
    suffix = os.path.splitext(upload.filename or "")[1].lower()
    temp = tempfile.NamedTemporaryFile(
        delete=False,
        suffix=suffix
    )
    path = temp.name
    size = 0

    try:
        while True:
            chunk = await upload.read(1024 * 1024)

            if not chunk:
                break

            size += len(chunk)

            if size > MAX_FILE_SIZE:
                raise HTTPException(
                    413,
                    "Видео аз 200 MB зиёд аст"
                )

            temp.write(chunk)

    except Exception:
        temp.close()

        if os.path.exists(path):
            os.remove(path)

        raise

    temp.close()

    if size == 0:
        os.remove(path)
        raise HTTPException(400, "Файли видео холӣ аст")

    return path


def video_duration(path):
    ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()

    result = subprocess.run(
        [ffmpeg, "-i", path],
        capture_output=True,
        text=True,
        timeout=60,
    )

    output = result.stderr or result.stdout or ""

    match = re.search(
        r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)",
        output
    )

    if not match:
        raise HTTPException(
            400,
            "Давомнокии видеоро муайян карда нашуд"
        )

    hours, minutes, seconds = match.groups()

    return (
        int(hours) * 3600
        + int(minutes) * 60
        + float(seconds)
    )


def parse_languages(value):
    # The website sends short codes (tg/fa/ru), while the backend
    # stores canonical language names (tajik/persian/russian).
    aliases = {
        "tg": "tajik",
        "fa": "persian",
        "ru": "russian",
        "тоҷикӣ": "tajik",
        "точики": "tajik",
        "тоҷики": "tajik",
        "форсӣ": "persian",
        "форси": "persian",
        "русӣ": "russian",
        "руси": "russian",
    }

    selected = [
        aliases.get(part.strip().lower(), part.strip().lower())
        for part in value.split(",")
        if part.strip()
    ]

    if (
        not 1 <= len(selected) <= 2
        or len(set(selected)) != len(selected)
    ):
        raise HTTPException(
            400,
            "Як ё ду забони гуногунро интихоб кунед"
        )

    if any(item not in LANGUAGES for item in selected):
        raise HTTPException(
            400,
            "Забони интихобшуда дастгирӣ намешавад"
        )

    return selected


class AuthInput(BaseModel):
    email: str
    password: str


@app.get("/")
def home():
    path = os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        "index.html"
    )

    if not os.path.isfile(path):
        raise HTTPException(404, "index.html not found")

    return FileResponse(
        path,
        media_type="text/html"
    )


@app.get("/health")
def health():
    return {
        "app": "GEM DUB AI",
        "status": "healthy",
        "version": "4.3.0"
    }


@app.post("/api/auth/signup")
def signup(payload: AuthInput):
    email = payload.email.strip().lower()

    if "@" not in email:
        raise HTTPException(400, "Email нодуруст аст")

    if len(payload.password) < 8:
        raise HTTPException(
            400,
            "Парол бояд ҳадди ақал 8 аломат дошта бошад"
        )

    url, key = auth_config()

    try:
        response = requests.post(
            f"{url}/auth/v1/signup",
            headers={
                "apikey": key,
                "Content-Type": "application/json"
            },
            json={
                "email": email,
                "password": payload.password
            },
            timeout=30,
        )
    except requests.RequestException as exc:
        raise HTTPException(502, str(exc))

    if not response.ok:
        raise HTTPException(400, response.text[:500])

    data = response.json()
    session = data.get("session") or {}
    user = data.get("user") or data

    return {
        "message": (
            "Сабти ном анҷом ёфт. Почтаи электрониро тасдиқ кунед."
            if not session.get("access_token")
            else "Сабти ном анҷом ёфт."
        ),
        "user": {
            "id": user.get("id"),
            "email": user.get("email") or email
        },
        "access_token": session.get("access_token"),
        "refresh_token": session.get("refresh_token"),
    }


@app.post("/api/auth/login")
def login(payload: AuthInput):
    url, key = auth_config()

    try:
        response = requests.post(
            f"{url}/auth/v1/token?grant_type=password",
            headers={
                "apikey": key,
                "Content-Type": "application/json"
            },
            json={
                "email": payload.email.strip().lower(),
                "password": payload.password,
            },
            timeout=30,
        )
    except requests.RequestException as exc:
        raise HTTPException(502, str(exc))

    if not response.ok:
        raise HTTPException(401, response.text[:500])

    data = response.json()
    user = data.get("user") or {}

    return {
        "access_token": data.get("access_token"),
        "refresh_token": data.get("refresh_token"),
        "user": {
            "id": user.get("id"),
            "email": user.get("email")
        },
    }


@app.get("/api/account")
def account(authorization: str = Header(default="")):
    user = auth_user(authorization)
    url, key = config()

    try:
        response = requests.get(
            f"{url}/rest/v1/wallets",
            headers=request_headers(key),
            params={
                "user_id": f"eq.{user['id']}",
                "select": "balance",
                "limit": "1",
            },
            timeout=30,
        )
    except requests.RequestException as exc:
        raise HTTPException(502, str(exc))

    if not response.ok:
        raise HTTPException(502, "Ҳамёнро хонда нашуд")

    rows = response.json()

    return {
        "user_id": user["id"],
        "email": user.get("email"),
        "balance": rows[0].get("balance", 0) if rows else 0,
        "currency": "credit",
    }


@app.post("/api/v1/dubbing/create")
async def create_dubbing(
    video: UploadFile = File(...),
    languages: str = Form(...),
    source_language: str = Form("tr"),
    voice_mode: str = Form("multi"),
    authorization: str = Header(default=""),
):
    user = auth_user(authorization)

    if not video.filename or not video.filename.lower().endswith(
        (".mp4", ".mkv", ".mov", ".avi", ".webm")
    ):
        raise HTTPException(
            400,
            "Формати видео дастгирӣ намешавад"
        )

    selected = parse_languages(languages)

    if voice_mode not in {"single", "multi"}:
        raise HTTPException(400, "Реҷаи овоз нодуруст аст")

    path = None
    job_id = None
    project_id = None

    try:
        headers = eleven_headers()
        path = await save_upload(video)
        duration = video_duration(path)
        credits = math.ceil(duration / 60) * len(selected)

        job_id = reserve_job(
            user["id"],
            credits,
            selected
        )

        data = {
            "target_language": LANGUAGES[selected[0]],
            "model_id": "dubbing_v2",
            "reference": "GEM DUB AI",
        }

        if source_language and source_language != "auto":
            data["source_language"] = source_language

        with open(path, "rb") as source:
            response = requests.post(
                ELEVENLABS_URL,
                headers=headers,
                data=data,
                files={
                    "file": (
                        video.filename,
                        source,
                        video.content_type or "video/mp4",
                    )
                },
                timeout=300,
            )

        project = api_json(response)
        project_id = project.get("project_id")

        if not project_id:
            raise HTTPException(
                502,
                "ElevenLabs project ID missing"
            )

        link_project(job_id, project_id)

        if len(selected) == 2:
            second_response = requests.post(
                f"{ELEVENLABS_URL}/{project_id}/language",
                headers=headers,
                json={
                    "target_language": LANGUAGES[selected[1]]
                },
                timeout=90,
            )

            second = api_json(second_response)

            if not second.get("language_id"):
                raise HTTPException(
                    502,
                    "Second language ID missing"
                )

        return {
            "project_id": project_id,
            "job_id": job_id,
            "status": "created",
            "languages": selected,
            "credits_reserved": credits,
            "duration_seconds": round(duration, 2),
            "message": "Dubbing project created",
        }

    except HTTPException:
        if job_id:
            try:
                refund_job(job_id)
            except Exception:
                pass
        raise

    except requests.Timeout as exc:
        raise HTTPException(
            504,
            f"Дархост вақтро гузаронд; пеш аз такрор ҳолатро санҷед: {exc}"
        )

    except requests.RequestException as exc:
        if job_id:
            try:
                refund_job(job_id)
            except Exception:
                pass
        raise HTTPException(502, str(exc))

    except Exception as exc:
        if job_id:
            try:
                refund_job(job_id)
            except Exception:
                pass
        raise HTTPException(500, str(exc))

    finally:
        if path and os.path.exists(path):
            os.remove(path)


@app.get("/api/v1/dubbing/status/{project_id}")
def dubbing_status(
    project_id: str,
    authorization: str = Header(default="")
):
    user = auth_user(authorization)
    job = owned_job(user["id"], project_id)
    headers = eleven_headers()

    try:
        project_response = requests.get(
            f"{ELEVENLABS_URL}/{project_id}",
            headers=headers,
            timeout=60,
        )

        project = api_json(project_response)
        results = []
        failed = project.get("status") in {"failed", "error"}

        for language_id in project.get("language_ids", []):
            response = requests.get(
                f"{ELEVENLABS_URL}/{project_id}/language/{language_id}",
                headers=headers,
                timeout=60,
            )

            language = api_json(response)

            results.append({
                "language_id": language_id,
                "language": language.get("target_language"),
                "status": language.get("status"),
                "error": language.get("error"),
            })

            if language.get("status") in {"failed", "error"}:
                failed = True

    except requests.RequestException as exc:
        raise HTTPException(
            502,
            f"ElevenLabs connection failed: {exc}"
        )

    expected_codes = {
        LANGUAGES[name]
        for name in (job.get("languages") or [])
    }

    actual_codes = {
        item.get("language")
        for item in results
    }

    complete = (
        project.get("status") == "ready"
        and expected_codes.issubset(actual_codes)
        and all(
            item.get("status") == "completed"
            for item in results
            if item.get("language") in expected_codes
        )
    )

    if failed:
        if job.get("status") not in {"failed", "refunded"}:
            refund_job(job["id"])
        status_value = "failed"

    elif complete:
        if job.get("status") != "completed":
            set_job_status(job["id"], "completed")
        status_value = "completed"

    else:
        if job.get("status") not in {
            "completed",
            "failed",
            "refunded"
        }:
            set_job_status(job["id"], "processing")
            status_value = "processing"
        else:
            status_value = job.get("status")

    return {
        "project_id": project_id,
        "status": status_value,
        "project_status": project.get("status"),
        "languages": results,
    }


@app.post("/api/v1/dubbing/render/{project_id}")
async def render_dubbing(
    project_id: str,
    video: UploadFile = File(...),
    languages: str = Form(...),
    authorization: str = Header(default=""),
):
    user = auth_user(authorization)
    job = owned_job(user["id"], project_id)

    if job.get("status") != "completed":
        raise HTTPException(
            409,
            "Дубляж ҳанӯз анҷом наёфтааст"
        )

    selected = parse_languages(languages)

    if selected != job.get("languages"):
        raise HTTPException(
            400,
            "Забонҳо бо фармоиш мувофиқат намекунанд"
        )

    if not video.filename or not video.filename.lower().endswith(
        (".mp4", ".mkv", ".mov", ".avi", ".webm")
    ):
        raise HTTPException(
            400,
            "Формати видео дастгирӣ намешавад"
        )

    video_path = None
    work_dir = None
    zip_path = None

    try:
        headers = eleven_headers()

        project = api_json(
            requests.get(
                f"{ELEVENLABS_URL}/{project_id}",
                headers=headers,
                timeout=60,
            )
        )

        if project.get("status") != "ready":
            raise HTTPException(
                409,
                "Лоиҳа ҳанӯз омода нест"
            )

        language_map = {}

        for language_id in project.get("language_ids", []):
            language = api_json(
                requests.get(
                    f"{ELEVENLABS_URL}/{project_id}/language/{language_id}",
                    headers=headers,
                    timeout=60,
                )
            )

            language_map[language.get("target_language")] = language

        video_path = await save_upload(video)
        duration = video_duration(video_path)
        work_dir = tempfile.mkdtemp(prefix="gemdub_")
        ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
        output_files = []

        for name in selected:
            code = LANGUAGES[name]
            language = language_map.get(code)

            if not language or language.get("status") != "completed":
                raise HTTPException(
                    409,
                    f"Дубляжи {name} омода нест"
                )

            audio_url = (
                language.get("outputs") or {}
            ).get("lossless_audio")

            if not audio_url:
                raise HTTPException(
                    502,
                    f"Аудиои {name} дастрас нест"
                )

            audio_response = requests.get(
                audio_url,
                timeout=300
            )

            if not audio_response.ok:
                raise HTTPException(
                    502,
                    "Аудиои дубляж зеркашӣ нашуд"
                )

            audio_path = os.path.join(
                work_dir,
                name + ".flac"
            )

            with open(audio_path, "wb") as audio_file:
                audio_file.write(audio_response.content)

            output_path = os.path.join(
                work_dir,
                f"GEM_DUB_AI_{name}.mp4"
            )

            result = subprocess.run(
                [
                    ffmpeg,
                    "-y",
                    "-i", video_path,
                    "-i", audio_path,
                    "-map", "0:v:0",
                    "-map", "1:a:0",
                    "-c:v", "copy",
                    "-c:a", "aac",
                    "-b:a", "192k",
                    "-t", str(duration),
                    "-movflags", "+faststart",
                    output_path,
                ],
                capture_output=True,
                text=True,
                timeout=600,
            )

            if (
                result.returncode != 0
                or not os.path.isfile(output_path)
            ):
                raise HTTPException(
                    500,
                    "Хатои сохтани видео: "
                    + (result.stderr or "")[-800:],
                )

            output_files.append(output_path)

        temp_zip = tempfile.NamedTemporaryFile(
            delete=False,
            suffix=".zip"
        )

        zip_path = temp_zip.name
        temp_zip.close()

        with zipfile.ZipFile(
            zip_path,
            "w",
            zipfile.ZIP_DEFLATED
        ) as archive:
            for file_path in output_files:
                archive.write(
                    file_path,
                    os.path.basename(file_path)
                )

        return FileResponse(
            zip_path,
            media_type="application/zip",
            filename="GEM_DUB_AI_results.zip",
            background=BackgroundTask(
                os.remove,
                zip_path
            ),
        )

    except HTTPException:
        raise

    except requests.RequestException as exc:
        raise HTTPException(502, str(exc))

    except subprocess.TimeoutExpired:
        raise HTTPException(
            504,
            "Коркарди видео вақти зиёд гирифт"
        )

    finally:
        if video_path and os.path.exists(video_path):
            os.remove(video_path)

        if work_dir and os.path.exists(work_dir):
            shutil.rmtree(work_dir)
