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

APP_VERSION = "4.5.0"
ELEVENLABS_URL = "https://api.elevenlabs.io/v1/dubbing/project"
LANGUAGES = {"tajik": "tg", "persian": "fa", "russian": "ru"}
MAX_FILE_SIZE = 200 * 1024 * 1024
VIDEO_EXTENSIONS = (".mp4", ".mkv", ".mov", ".avi", ".webm")

app = FastAPI(title="GEM DUB AI API", version=APP_VERSION)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


def supabase_config(use_auth_key=False):
    url = (os.getenv("SUPABASE_URL") or "").rstrip("/")
    if use_auth_key:
        key = (os.getenv("SUPABASE_ANON_KEY")
               or os.getenv("SUPABASE_PUBLISHABLE_KEY") or "")
    else:
        key = os.getenv("SUPABASE_SECRET_KEY") or ""
    if not url or not key:
        raise HTTPException(500, "Supabase configuration is incomplete")
    return url, key


def headers_for(key):
    return {"apikey": key, "Authorization": f"Bearer {key}"}


def db_request(method, path, **kwargs):
    url, key = supabase_config()
    try:
        response = requests.request(
            method, f"{url}/rest/v1/{path}",
            headers={**headers_for(key), **kwargs.pop("headers", {})},
            timeout=45, **kwargs
        )
    except requests.RequestException:
        raise HTTPException(502, "Пайвастшавӣ ба базаи маълумот ноком шуд")
    if not response.ok:
        raise HTTPException(502, "Амалиёти база ноком шуд: " + response.text[:400])
    return response


def rpc(name, payload):
    response = db_request(
        "POST", f"rpc/{name}",
        headers={"Content-Type": "application/json"},
        json=payload,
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
    url, key = supabase_config(use_auth_key=True)
    try:
        response = requests.get(
            f"{url}/auth/v1/user",
            headers={"apikey": key, "Authorization": f"Bearer {token}"},
            timeout=30,
        )
    except requests.RequestException:
        raise HTTPException(502, "Санҷиши ҳисоби корбар дастнорас аст")
    if not response.ok:
        raise HTTPException(401, "Сессия ба охир расид. Аз нав ворид шавед.")
    user = response.json()
    if not user.get("id"):
        raise HTTPException(401, "Корбар тасдиқ нашуд")
    return user


def eleven_headers():
    key = os.getenv("ELEVENLABS_API_KEY")
    if not key:
        raise HTTPException(500, "ELEVENLABS_API_KEY дар Render танзим нашудааст")
    return {"xi-api-key": key}


def eleven_json(response):
    if not response.ok:
        detail = response.text[:900]
        raise HTTPException(502, "ElevenLabs: " + detail)
    try:
        return response.json()
    except ValueError:
        raise HTTPException(502, "ElevenLabs ҷавоби нодуруст фиристод")


def parse_languages(value):
    aliases = {"tg": "tajik", "fa": "persian", "ru": "russian"}
    selected = [
        aliases.get(x.strip().lower(), x.strip().lower())
        for x in value.split(",") if x.strip()
    ]
    if not 1 <= len(selected) <= 2:
        raise HTTPException(400, "Як ё ду забонро интихоб кунед")
    if len(set(selected)) != len(selected):
        raise HTTPException(400, "Забони такрорӣ интихоб шудааст")
    if any(x not in LANGUAGES for x in selected):
        raise HTTPException(400, "Забони интихобшуда дастгирӣ намешавад")
    return selected


def reserve_job(user_id, credits, languages):
    result = rpc("gemdub_reserve_dubbing_job", {
        "p_user_id": user_id,
        "p_credits": credits,
        "p_languages": languages,
    })
    if isinstance(result, list):
        result = result[0] if result else None
    if isinstance(result, dict):
        result = (result.get("gemdub_reserve_dubbing_job")
                  or result.get("id") or result.get("job_id"))
    job_id = str(result or "").strip().strip('"')
    if not re.fullmatch(r"[0-9a-fA-F-]{36}", job_id):
        raise HTTPException(502, "База ID-и фармоишро барнагардонд")
    return job_id


def link_project(job_id, project_id):
    result = rpc("gemdub_link_dubbing_project", {
        "p_job_id": job_id, "p_project_id": project_id
    })
    if result is False:
        raise HTTPException(502, "Пайваст кардани лоиҳа ба фармоиш ноком шуд")


def set_job_status(job_id, status):
    db_request(
        "PATCH", "dubbing_jobs",
        params={"id": f"eq.{job_id}"},
        headers={"Content-Type": "application/json", "Prefer": "return=minimal"},
        json={"status": status},
    )


def refund_job(job_id):
    # The SQL function accepts only created/failed jobs.
    # Change status first; never refund a still-processing or completed job.
    set_job_status(job_id, "failed")
    return rpc("gemdub_refund_dubbing_job", {"p_job_id": job_id})


def get_owned_job(user_id, project_id):
    response = db_request(
        "GET", "dubbing_jobs",
        params={
            "select": "id,user_id,project_id,languages,credits,status",
            "user_id": f"eq.{user_id}",
            "project_id": f"eq.{project_id}",
            "limit": "1",
        },
    )
    rows = response.json()
    if not rows:
        raise HTTPException(404, "Лоиҳа ёфт нашуд ё ба ҳисоби шумо тааллуқ надорад")
    return rows[0]


def video_duration(path):
    ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    result = subprocess.run([ffmpeg, "-i", path], capture_output=True,
                            text=True, timeout=60)
    match = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)",
                      result.stderr or result.stdout or "")
    if not match:
        raise HTTPException(400, "Давомнокии видеоро муайян карда нашуд")
    h, m, s = match.groups()
    return int(h) * 3600 + int(m) * 60 + float(s)


async def save_upload(upload):
    suffix = os.path.splitext(upload.filename or "")[1].lower()
    temp = tempfile.NamedTemporaryFile(delete=False, suffix=suffix)
    path = temp.name
    size = 0
    try:
        while True:
            chunk = await upload.read(1024 * 1024)
            if not chunk:
                break
            size += len(chunk)
            if size > MAX_FILE_SIZE:
                raise HTTPException(413, "Ҳаҷми видео аз 200 MB зиёд аст")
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


def project_error(project):
    for key in ("error", "error_message", "message", "status_message",
                "failure_reason"):
        value = project.get(key) if isinstance(project, dict) else None
        if isinstance(value, str) and value.strip():
            return value.strip()[:1200]
    return None


class AuthInput(BaseModel):
    email: str
    password: str


@app.get("/")
def home():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html")
    if not os.path.isfile(path):
        raise HTTPException(404, "index.html not found")
    return FileResponse(path, media_type="text/html")


@app.get("/health")
def health():
    return {"app": "GEM DUB AI", "status": "healthy", "version": APP_VERSION}


@app.post("/api/auth/signup")
def signup(payload: AuthInput):
    email = payload.email.strip().lower()
    if "@" not in email or len(payload.password) < 8:
        raise HTTPException(400, "Email ё рамз нодуруст аст (рамз ҳадди ақал 8 аломат)")
    url, key = supabase_config(use_auth_key=True)
    try:
        response = requests.post(
            f"{url}/auth/v1/signup",
            headers={"apikey": key, "Content-Type": "application/json"},
            json={"email": email, "password": payload.password},
            timeout=30,
        )
    except requests.RequestException:
        raise HTTPException(502, "Сабти ном дастнорас аст")
    if not response.ok:
        raise HTTPException(400, response.text[:500])
    data = response.json()
    session = data.get("session") or {}
    user = data.get("user") or data
    return {
        "message": "Сабти ном анҷом ёфт",
        "user": {"id": user.get("id"), "email": user.get("email") or email},
        "access_token": session.get("access_token"),
        "refresh_token": session.get("refresh_token"),
    }


@app.post("/api/auth/login")
def login(payload: AuthInput):
    url, key = supabase_config(use_auth_key=True)
    try:
        response = requests.post(
            f"{url}/auth/v1/token?grant_type=password",
            headers={"apikey": key, "Content-Type": "application/json"},
            json={"email": payload.email.strip().lower(),
                  "password": payload.password},
            timeout=30,
        )
    except requests.RequestException:
        raise HTTPException(502, "Воридшавӣ муваққатан дастнорас аст")
    if not response.ok:
        raise HTTPException(401, response.text[:400])
    data = response.json()
    user = data.get("user") or {}
    return {
        "access_token": data.get("access_token"),
        "refresh_token": data.get("refresh_token"),
        "user": {"id": user.get("id"), "email": user.get("email")},
    }


@app.get("/api/account")
def account(authorization: str = Header(default="")):
    user = auth_user(authorization)
    rows = db_request(
        "GET", "wallets",
        params={"user_id": f"eq.{user['id']}", "select": "balance", "limit": "1"},
    ).json()
    return {
        "user_id": user["id"], "email": user.get("email"),
        "balance": rows[0].get("balance", 0) if rows else 0,
        "currency": "credit",
    }


@app.post("/api/v1/dubbing/create")
async def create_dubbing(
    video: UploadFile = File(...),
    languages: str = Form(...),
    source_language: str = Form("tr"),
    authorization: str = Header(default=""),
):
    user = auth_user(authorization)
    if not video.filename or not video.filename.lower().endswith(VIDEO_EXTENSIONS):
        raise HTTPException(400, "Формати видео дастгирӣ намешавад")
    selected = parse_languages(languages)
    path = None
    job_id = None
    provider_project_created = False
    try:
        headers = eleven_headers()
        path = await save_upload(video)
        duration = video_duration(path)
        credits = math.ceil(duration / 60) * len(selected)
        job_id = reserve_job(user["id"], credits, selected)

        form_data = {
            "target_language": LANGUAGES[selected[0]],
            "model_id": "dubbing_v2",
            "reference": "GEM DUB AI",
        }
        if source_language and source_language != "auto":
            form_data["source_language"] = source_language

        with open(path, "rb") as source:
            response = requests.post(
                ELEVENLABS_URL, headers=headers, data=form_data,
                files={"file": (video.filename, source,
                                video.content_type or "video/mp4")},
                timeout=300,
            )
        project = eleven_json(response)
        project_id = project.get("project_id")
        if not project_id:
            raise HTTPException(502, "ElevenLabs project ID нагардонд")
        provider_project_created = True
        link_project(job_id, project_id)

        if len(selected) == 2:
            second_response = requests.post(
                f"{ELEVENLABS_URL}/{project_id}/language",
                headers={**headers, "Content-Type": "application/json"},
                json={"target_language": LANGUAGES[selected[1]]},
                timeout=90,
            )
            second = eleven_json(second_response)
            if not second.get("language_id"):
                # Do not auto-refund: first language project may still be running.
                raise HTTPException(
                    502,
                    f"Лоиҳаи забони аввал сохта шуд, аммо иловаи забони дуюм ноком шуд. "
                    f"ID лоиҳа: {project_id}. Кредитҳо ҳоло баргардонида нашудаанд."
                )

        return {
            "project_id": project_id, "job_id": job_id,
            "status": "created", "languages": selected,
            "credits_reserved": credits, "duration_seconds": round(duration, 2),
        }

    except HTTPException:
        if job_id and not provider_project_created:
            try:
                refund_job(job_id)
            except Exception:
                pass
        raise
    except requests.Timeout:
        # Provider may have accepted the request; do not refund an ambiguous timeout.
        raise HTTPException(
            504,
            "Дархост вақтро гузаронд. Пеш аз такрор ҳолати фармоишро санҷед; "
            "кредитҳо худкор баргардонида нашуданд."
        )
    except requests.RequestException as exc:
        if job_id and not provider_project_created:
            try:
                refund_job(job_id)
            except Exception:
                pass
        raise HTTPException(502, f"Пайвастшавӣ ба ElevenLabs ноком шуд: {exc}")
    except Exception as exc:
        if job_id and not provider_project_created:
            try:
                refund_job(job_id)
            except Exception:
                pass
        raise HTTPException(500, str(exc))
    finally:
        if path and os.path.exists(path):
            os.remove(path)


@app.get("/api/v1/dubbing/status/{project_id}")
def dubbing_status(project_id: str, authorization: str = Header(default="")):
    user = auth_user(authorization)
    job = get_owned_job(user["id"], project_id)
    headers = eleven_headers()
    try:
        project = eleven_json(requests.get(
            f"{ELEVENLABS_URL}/{project_id}", headers=headers, timeout=60
        ))
        results = []
        for language_id in project.get("language_ids", []):
            language = eleven_json(requests.get(
                f"{ELEVENLABS_URL}/{project_id}/language/{language_id}",
                headers=headers, timeout=60
            ))
            results.append({
                "language_id": language_id,
                "language": language.get("target_language"),
                "status": language.get("status"),
                "error": language.get("error"),
            })
    except requests.RequestException:
        raise HTTPException(502, "Ҳолати лоиҳа аз ElevenLabs гирифта нашуд")

    expected = {LANGUAGES[x] for x in (job.get("languages") or [])}
    actual = {x.get("language") for x in results}
    failed = project.get("status") in ("failed", "error") or any(
        x.get("status") in ("failed", "error") for x in results
    )
    complete = (
        project.get("status") == "ready"
        and expected.issubset(actual)
        and all(x.get("status") == "completed"
                for x in results if x.get("language") in expected)
    )

    if failed:
        if job.get("status") not in ("refunded", "failed"):
            refund_job(job["id"])
        status = "refunded"
    elif complete:
        if job.get("status") != "completed":
            set_job_status(job["id"], "completed")
        status = "completed"
    else:
        if job.get("status") not in ("failed", "refunded", "completed"):
            if job.get("status") != "processing":
                set_job_status(job["id"], "processing")
            status = "processing"
        else:
            status = job.get("status")

    return {
        "project_id": project_id, "status": status,
        "project_status": project.get("status"),
        "project_error": project_error(project),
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
    job = get_owned_job(user["id"], project_id)
    if job.get("status") != "completed":
        raise HTTPException(409, "Дубляж ҳанӯз анҷом наёфтааст")
    selected = parse_languages(languages)
    if selected != job.get("languages"):
        raise HTTPException(400, "Забонҳо бо фармоиш мувофиқат намекунанд")
    if not video.filename or not video.filename.lower().endswith(VIDEO_EXTENSIONS):
        raise HTTPException(400, "Формати видео дастгирӣ намешавад")

    video_path = None
    work_dir = None
    zip_path = None
    try:
        headers = eleven_headers()
        project = eleven_json(requests.get(
            f"{ELEVENLABS_URL}/{project_id}", headers=headers, timeout=60
        ))
        if project.get("status") != "ready":
            raise HTTPException(409, "Лоиҳа ҳанӯз омода нест")

        language_map = {}
        for language_id in project.get("language_ids", []):
            item = eleven_json(requests.get(
                f"{ELEVENLABS_URL}/{project_id}/language/{language_id}",
                headers=headers, timeout=60
            ))
            language_map[item.get("target_language")] = item

        video_path = await save_upload(video)
        duration = video_duration(video_path)
        work_dir = tempfile.mkdtemp(prefix="gemdub_")
        ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
        outputs = []

        for name in selected:
            item = language_map.get(LANGUAGES[name])
            if not item or item.get("status") != "completed":
                raise HTTPException(409, f"Дубляжи {name} омода нест")
            audio_url = (item.get("outputs") or {}).get("lossless_audio")
            if not audio_url:
                raise HTTPException(502, f"Аудиои {name} дастрас нест")
            audio_response = requests.get(audio_url, timeout=300)
            if not audio_response.ok:
                raise HTTPException(502, f"Аудиои {name} зеркашӣ нашуд")
            audio_path = os.path.join(work_dir, name + ".flac")
            with open(audio_path, "wb") as f:
                f.write(audio_response.content)

            output_path = os.path.join(work_dir, f"GEM_DUB_AI_{name}.mp4")
            result = subprocess.run(
                [ffmpeg, "-y", "-i", video_path, "-i", audio_path,
                 "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy",
                 "-c:a", "aac", "-b:a", "192k", "-t", str(duration),
                 "-movflags", "+faststart", output_path],
                capture_output=True, text=True, timeout=600
            )
            if result.returncode != 0 or not os.path.isfile(output_path):
                raise HTTPException(500, "Сохтани MP4 ноком шуд: " +
                                    (result.stderr or "")[-700:])
            outputs.append(output_path)

        tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".zip")
        zip_path = tmp.name
        tmp.close()
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as archive:
            for output in outputs:
                archive.write(output, os.path.basename(output))
        return FileResponse(
            zip_path, media_type="application/zip",
            filename="GEM_DUB_AI_results.zip",
            background=BackgroundTask(os.remove, zip_path)
        )
    except HTTPException:
        raise
    except requests.RequestException:
        raise HTTPException(502, "Зеркашии натиҷа аз ElevenLabs ноком шуд")
    except subprocess.TimeoutExpired:
        raise HTTPException(504, "Коркарди видео вақти зиёд гирифт")
    finally:
        if video_path and os.path.exists(video_path):
            os.remove(video_path)
        if work_dir and os.path.exists(work_dir):
            shutil.rmtree(work_dir)
