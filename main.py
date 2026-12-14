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
from fastapi.responses import FileResponse, JSONResponse
from starlette.background import BackgroundTask
from pydantic import BaseModel, EmailStr, Field

APP_VERSION = "5.0.0"
ELEVENLABS_URL = "https://api.elevenlabs.io/v1/dubbing/project"
LANGUAGES = {"tajik": "tg", "persian": "fa", "russian": "ru"}
LANGUAGE_NAMES = {"tg": "Тоҷикӣ", "fa": "Форсӣ", "ru": "Русӣ"}
MAX_FILE_SIZE = 200 * 1024 * 1024
VIDEO_EXTENSIONS = (".mp4", ".mkv", ".mov", ".avi", ".webm")

app = FastAPI(title="GEM DUB AI API", version=APP_VERSION)
app.add_middleware(
    CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"]
)


def supabase_config(use_auth_key=False):
    url = (os.getenv("SUPABASE_URL") or "").rstrip("/")
    if use_auth_key:
        key = os.getenv("SUPABASE_ANON_KEY") or os.getenv("SUPABASE_PUBLISHABLE_KEY") or ""
    else:
        key = os.getenv("SUPABASE_SECRET_KEY") or ""
    if not url or not key:
        raise HTTPException(500, "Танзимоти Supabase дар Render нопурра аст")
    return url, key


def auth_headers(key):
    return {"apikey": key, "Authorization": f"Bearer {key}"}


def db_request(method, path, **kwargs):
    url, key = supabase_config()
    try:
        response = requests.request(
            method, f"{url}/rest/v1/{path}",
            headers={**auth_headers(key), **kwargs.pop("headers", {})},
            timeout=45, **kwargs
        )
    except requests.RequestException:
        raise HTTPException(502, "Пайвастшавӣ ба базаи маълумот ноком шуд")
    if not response.ok:
        raise HTTPException(502, "Амалиёти база ноком шуд: " + response.text[:500])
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
    url, key = supabase_config(True)
    try:
        response = requests.get(
            f"{url}/auth/v1/user",
            headers={"apikey": key, "Authorization": f"Bearer {token}"},
            timeout=30,
        )
    except requests.RequestException:
        raise HTTPException(502, "Санҷиши ҳисоби корбар дастнорас аст")
    if response.status_code == 401 or response.status_code == 403:
        raise HTTPException(401, "Сессия ба охир расид. Аз нав ворид шавед.")
    if not response.ok:
        raise HTTPException(502, "Санҷиши сессия ноком шуд: " + response.text[:300])
    user = response.json()
    if not user.get("id"):
        raise HTTPException(401, "Корбар тасдиқ нашуд")
    return user


def eleven_headers():
    key = os.getenv("ELEVENLABS_API_KEY")
    if not key:
        raise HTTPException(500, "ELEVENLABS_API_KEY дар Render танзим нашудааст")
    return {"xi-api-key": key}


def provider_json(response):
    if not response.ok:
        try:
            body = response.json()
            detail = body.get("detail") or body.get("message") or body
        except ValueError:
            detail = response.text
        raise HTTPException(502, "ElevenLabs: " + str(detail)[:1200])
    try:
        return response.json()
    except ValueError:
        raise HTTPException(502, "ElevenLabs ҷавоби нодуруст фиристод")


def parse_languages(value):
    aliases = {"tg": "tajik", "fa": "persian", "ru": "russian"}
    selected = [aliases.get(x.strip().lower(), x.strip().lower())
                for x in value.split(",") if x.strip()]
    if not 1 <= len(selected) <= 2:
        raise HTTPException(400, "Як ё ду забонро интихоб кунед")
    if len(set(selected)) != len(selected):
        raise HTTPException(400, "Забони такрорӣ интихоб шудааст")
    if any(x not in LANGUAGES for x in selected):
        raise HTTPException(400, "Забони интихобшуда дастгирӣ намешавад")
    return selected


def reserve_job(user_id, credits, languages):
    result = rpc("gemdub_reserve_dubbing_job", {
        "p_user_id": user_id, "p_credits": credits, "p_languages": languages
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
    # SQL refund RPC is the authority for one-time refund protection.
    # Its existing contract accepts jobs in created/failed states.
    set_job_status(job_id, "failed")
    result = rpc("gemdub_refund_dubbing_job", {"p_job_id": job_id})
    if result is False:
        raise HTTPException(502, "Баргардонидани кредитҳо аз ҷониби база тасдиқ нашуд")
    return result


def get_owned_job(user_id, project_id):
    rows = db_request(
        "GET", "dubbing_jobs",
        params={
            "select": "id,user_id,project_id,languages,credits,status,refunded_at",
            "user_id": f"eq.{user_id}", "project_id": f"eq.{project_id}", "limit": "1"
        },
    ).json()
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
    duration = int(h) * 3600 + int(m) * 60 + float(s)
    if duration <= 0:
        raise HTTPException(400, "Давомнокии видео нодуруст аст")
    return duration


async def save_upload(upload):
    suffix = os.path.splitext(upload.filename or "")[1].lower()
    if suffix not in VIDEO_EXTENSIONS:
        raise HTTPException(400, "Формати видео дастгирӣ намешавад")
    temp = tempfile.NamedTemporaryFile(delete=False, suffix=suffix)
    path, size = temp.name, 0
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
    for key in ("error", "error_message", "message", "status_message", "failure_reason"):
        value = project.get(key) if isinstance(project, dict) else None
        if isinstance(value, str) and value.strip():
            return value.strip()[:1200]
    return None


def get_provider_project(project_id, headers):
    return provider_json(requests.get(
        f"{ELEVENLABS_URL}/{project_id}", headers=headers, timeout=60
    ))


def get_provider_languages(project_id, project, headers):
    items = []
    for language_id in project.get("language_ids", []) or []:
        item = provider_json(requests.get(
            f"{ELEVENLABS_URL}/{project_id}/language/{language_id}",
            headers=headers, timeout=60
        ))
        items.append({
            "language_id": language_id,
            "language": item.get("target_language"),
            "status": item.get("status"),
            "error": item.get("error") or item.get("error_message"),
        })
    return items


class AuthInput(BaseModel):
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)


class RefreshInput(BaseModel):
    refresh_token: str = Field(min_length=10)


@app.get("/")
def home():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html")
    if not os.path.isfile(path):
        raise HTTPException(404, "index.html дар баста мавҷуд нест")
    return FileResponse(path, media_type="text/html")


@app.get("/health")
def health():
    return {"app": "GEM DUB AI", "status": "healthy", "version": APP_VERSION}


@app.post("/api/auth/signup")
def signup(payload: AuthInput):
    url, key = supabase_config(True)
    try:
        response = requests.post(
            f"{url}/auth/v1/signup",
            headers={"apikey": key, "Content-Type": "application/json"},
            json={"email": str(payload.email).lower(), "password": payload.password},
            timeout=30,
        )
    except requests.RequestException:
        raise HTTPException(502, "Сабти ном дастнорас аст")
    if not response.ok:
        raise HTTPException(400, response.text[:500])
    data = response.json()
    session, user = data.get("session") or {}, data.get("user") or data
    return {
        "message": "Сабти ном анҷом ёфт",
        "confirmation_required": not bool(session.get("access_token")),
        "access_token": session.get("access_token"),
        "refresh_token": session.get("refresh_token"),
        "user": {"id": user.get("id"), "email": user.get("email") or str(payload.email)},
    }


@app.post("/api/auth/login")
def login(payload: AuthInput):
    url, key = supabase_config(True)
    try:
        response = requests.post(
            f"{url}/auth/v1/token?grant_type=password",
            headers={"apikey": key, "Content-Type": "application/json"},
            json={"email": str(payload.email).lower(), "password": payload.password},
            timeout=30,
        )
    except requests.RequestException:
        raise HTTPException(502, "Воридшавӣ муваққатан дастнорас аст")
    if not response.ok:
        raise HTTPException(401, response.text[:500])
    data = response.json()
    user = data.get("user") or {}
    return {
        "access_token": data.get("access_token"),
        "refresh_token": data.get("refresh_token"),
        "expires_in": data.get("expires_in"),
        "user": {"id": user.get("id"), "email": user.get("email")},
    }


@app.post("/api/auth/refresh")
def refresh_session(payload: RefreshInput):
    url, key = supabase_config(True)
    try:
        response = requests.post(
            f"{url}/auth/v1/token?grant_type=refresh_token",
            headers={"apikey": key, "Content-Type": "application/json"},
            json={"refresh_token": payload.refresh_token},
            timeout=30,
        )
    except requests.RequestException:
        raise HTTPException(502, "Навсозии сессия дастнорас аст")
    if not response.ok:
        raise HTTPException(401, "Сессия ба охир расид. Аз нав ворид шавед.")
    data = response.json()
    if not data.get("access_token") or not data.get("refresh_token"):
        raise HTTPException(502, "Supabase токенҳои навро барнагардонд")
    user = data.get("user") or {}
    return {
        "access_token": data["access_token"],
        "refresh_token": data["refresh_token"],
        "expires_in": data.get("expires_in"),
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
        "balance": rows[0].get("balance", 0) if rows else 0, "currency": "credit",
    }


@app.post("/api/v1/dubbing/create")
async def create_dubbing(
    video: UploadFile = File(...), languages: str = Form(...),
    source_language: str = Form("tr"), authorization: str = Header(default="")
):
    user = auth_user(authorization)
    selected = parse_languages(languages)
    path = None
    job_id = None
    project_id = None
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
                files={"file": (video.filename, source, video.content_type or "video/mp4")},
                timeout=300,
            )
        project = provider_json(response)
        project_id = project.get("project_id")
        if not project_id:
            raise HTTPException(502, "ElevenLabs project ID нагардонд")
        provider_project_created = True
        link_project(job_id, project_id)

        warning = None
        if len(selected) == 2:
            try:
                added = provider_json(requests.post(
                    f"{ELEVENLABS_URL}/{project_id}/language",
                    headers={**headers, "Content-Type": "application/json"},
                    json={"target_language": LANGUAGES[selected[1]]},
                    timeout=90,
                ))
                if not added.get("language_id"):
                    warning = "Забони дуюм ҳоло илова нашуд. Аз тугмаи «Идомаи забони дуюм» истифода баред."
            except HTTPException as exc:
                warning = str(exc.detail)

        return {
            "project_id": project_id, "job_id": job_id,
            "status": "created", "languages": selected,
            "credits_reserved": credits, "duration_seconds": round(duration, 2),
            "warning": warning,
        }

    except HTTPException:
        if job_id and not provider_project_created:
            try:
                refund_job(job_id)
            except Exception:
                pass
        raise
    except requests.Timeout:
        # The provider may have accepted the request; keep the reservation to avoid double refunds.
        raise HTTPException(504, "Дархост вақтро гузаронд. Пеш аз такрор фармоишро санҷед.")
    except requests.RequestException as exc:
        if job_id and not provider_project_created:
            try:
                refund_job(job_id)
            except Exception:
                pass
        raise HTTPException(502, f"Пайвастшавӣ ба ElevenLabs ноком шуд: {exc}")
    finally:
        if path and os.path.exists(path):
            os.remove(path)


@app.post("/api/v1/dubbing/add-language/{project_id}")
def add_missing_language(
    project_id: str, authorization: str = Header(default="")
):
    user = auth_user(authorization)
    job = get_owned_job(user["id"], project_id)
    if job.get("status") in ("failed", "refunded"):
        raise HTTPException(409, "Ин фармоиш ноком ё баргардонида шудааст")
    selected = job.get("languages") or []
    if len(selected) != 2:
        raise HTTPException(400, "Ин фармоиш танҳо як забон дорад")
    headers = eleven_headers()
    try:
        project = get_provider_project(project_id, headers)
        current = get_provider_languages(project_id, project, headers)
        existing = {x.get("language") for x in current}
        missing = [LANGUAGES[x] for x in selected if LANGUAGES[x] not in existing]
        if not missing:
            return {"project_id": project_id, "status": "already_added", "languages": current}
        if len(missing) > 1:
            raise HTTPException(409, "Лоиҳаи провайдер забонҳои интизоршударо надорад; ба дастгирӣ муроҷиат кунед")
        result = provider_json(requests.post(
            f"{ELEVENLABS_URL}/{project_id}/language",
            headers={**headers, "Content-Type": "application/json"},
            json={"target_language": missing[0]}, timeout=90
        ))
        return {
            "project_id": project_id, "status": "language_added",
            "language_id": result.get("language_id"), "language": missing[0],
        }
    except requests.RequestException:
        raise HTTPException(502, "Илова кардани забон ба ElevenLabs дастнорас аст")


@app.get("/api/v1/dubbing/status/{project_id}")
def dubbing_status(project_id: str, authorization: str = Header(default="")):
    user = auth_user(authorization)
    job = get_owned_job(user["id"], project_id)
    headers = eleven_headers()
    try:
        project = get_provider_project(project_id, headers)
        results = get_provider_languages(project_id, project, headers)
    except requests.RequestException:
        raise HTTPException(502, "Ҳолати лоиҳа аз ElevenLabs гирифта нашуд")

    expected = {LANGUAGES[x] for x in (job.get("languages") or [])}
    actual = {x.get("language") for x in results}
    expected_results = [x for x in results if x.get("language") in expected]
    failed = project.get("status") in ("failed", "error") or any(
        x.get("status") in ("failed", "error") for x in expected_results
    )
    complete = (
        project.get("status") == "ready"
        and expected.issubset(actual)
        and all(x.get("status") == "completed" for x in expected_results)
        and len(expected_results) == len(expected)
    )

    if failed:
        if not job.get("refunded_at") and job.get("status") not in ("refunded",):
            try:
                refund_job(job["id"])
            except HTTPException:
                pass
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
        "expected_languages": sorted(expected),
        "missing_languages": sorted(expected - actual),
        "languages": results,
    }


@app.post("/api/v1/dubbing/render/{project_id}")
async def render_dubbing(
    project_id: str, video: UploadFile = File(...), languages: str = Form(...),
    authorization: str = Header(default="")
):
    user = auth_user(authorization)
    job = get_owned_job(user["id"], project_id)
    if job.get("status") != "completed":
        raise HTTPException(409, "Дубляж ҳанӯз пурра анҷом наёфтааст")
    selected = parse_languages(languages)
    if selected != job.get("languages"):
        raise HTTPException(400, "Забонҳо бо фармоиш мувофиқат намекунанд")

    video_path = None
    work_dir = None
    zip_path = None
    try:
        headers = eleven_headers()
        project = get_provider_project(project_id, headers)
        if project.get("status") != "ready":
            raise HTTPException(409, "Лоиҳаи ElevenLabs ҳанӯз омода нест")
        language_items = get_provider_languages(project_id, project, headers)
        language_map = {x.get("language"): x for x in language_items}

        video_path = await save_upload(video)
        video_duration(video_path)  # Validate the uploaded video before processing.
        work_dir = tempfile.mkdtemp(prefix="gemdub_")
        ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
        outputs = []

        for name in selected:
            code = LANGUAGES[name]
            item = language_map.get(code)
            if not item or item.get("status") != "completed":
                raise HTTPException(409, f"Дубляжи {LANGUAGE_NAMES[code]} омода нест")
            language_id = item.get("language_id")
            detail = provider_json(requests.get(
                f"{ELEVENLABS_URL}/{project_id}/language/{language_id}",
                headers=headers, timeout=60
            ))
            audio_url = (detail.get("outputs") or {}).get("lossless_audio")
            if not audio_url:
                raise HTTPException(502, f"Аудиои {LANGUAGE_NAMES[code]} дастрас нест")
            audio_response = requests.get(audio_url, timeout=300)
            if not audio_response.ok or not audio_response.content:
                raise HTTPException(502, f"Аудиои {LANGUAGE_NAMES[code]} зеркашӣ нашуд")
            audio_path = os.path.join(work_dir, f"{name}.flac")
            with open(audio_path, "wb") as stream:
                stream.write(audio_response.content)

            output_path = os.path.join(work_dir, f"GEM_DUB_AI_{name}.mp4")
            command = [
                ffmpeg, "-y", "-i", video_path, "-i", audio_path,
                "-map", "0:v:0", "-map", "1:a:0",
                "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
                "-af", "apad", "-shortest", "-movflags", "+faststart",
                output_path,
            ]
            result = subprocess.run(command, capture_output=True, text=True, timeout=900)
            if result.returncode != 0 or not os.path.isfile(output_path) or os.path.getsize(output_path) < 1024:
                raise HTTPException(500, f"Сохтани видеои {LANGUAGE_NAMES[code]} ноком шуд: " +
                                    (result.stderr or "")[-900:])
            outputs.append(output_path)

        fd, zip_path = tempfile.mkstemp(prefix="gemdub_result_", suffix=".zip")
        os.close(fd)
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as archive:
            for output in outputs:
                archive.write(output, os.path.basename(output))
        if not zipfile.is_zipfile(zip_path) or os.path.getsize(zip_path) < 1024:
            raise HTTPException(500, "ZIP-и натиҷа дуруст сохта нашуд")
        return FileResponse(
            zip_path, media_type="application/zip",
            filename="GEM_DUB_AI_results.zip",
            background=BackgroundTask(os.remove, zip_path),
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
# =============== GEM DUB AI ADMIN API ===============

class AdminCreditInput(BaseModel):
    user_id: str = Field(min_length=36, max_length=36)
    amount: float = Field(gt=0, le=1000000)
    action: str
    description: str = Field(min_length=3, max_length=300)


def require_admin(authorization):
    user = auth_user(authorization)
    admin_email = (os.getenv("ADMIN_EMAIL") or "").strip().lower()

    if not admin_email:
        raise HTTPException(503, "ADMIN_EMAIL дар Render танзим нашудааст")

    if (user.get("email") or "").strip().lower() != admin_email:
        raise HTTPException(403, "Дастрасӣ танҳо барои администратор иҷозат аст")

    return user


def get_admin_users():
    url, key = supabase_config()
    all_users = []

    for page in range(1, 11):
        try:
            response = requests.get(
                f"{url}/auth/v1/admin/users",
                headers=auth_headers(key),
                params={"page": page, "per_page": 1000},
                timeout=45,
            )
        except requests.RequestException:
            raise HTTPException(502, "Рӯйхати муштариён дастрас нест")

        if not response.ok:
            raise HTTPException(502, "Хатои Supabase: " + response.text[:300])

        payload = response.json()
        users = payload.get("users", []) if isinstance(payload, dict) else payload

        if not isinstance(users, list):
            raise HTTPException(502, "Ҷавоби Supabase нодуруст аст")

        all_users.extend(users)

        if len(users) < 1000:
            break

    return all_users


@app.get("/api/admin/me")
def admin_me(authorization: str = Header(default="")):
    user = require_admin(authorization)
    return {"admin": True, "email": user.get("email")}


@app.get("/api/admin/users")
def admin_search_users(q: str = "", authorization: str = Header(default="")):
    require_admin(authorization)

    query = q.strip().lower()
    if len(query) < 2:
        return {"users": []}

    users = [
        {
            "id": item.get("id"),
            "email": item.get("email"),
            "created_at": item.get("created_at"),
        }
        for item in get_admin_users()
        if query in (item.get("email") or "").lower()
    ][:25]

    if not users:
        return {"users": []}

    ids = ",".join(item["id"] for item in users if item.get("id"))

    balances = db_request(
        "GET",
        "wallets",
        params={
            "select": "user_id,balance",
            "user_id": f"in.({ids})",
        },
    ).json()

    balance_map = {
        item["user_id"]: item.get("balance", 0)
        for item in balances
    }

    for item in users:
        item["balance"] = balance_map.get(item["id"], 0)

    return {"users": users}


@app.get("/api/admin/users/{user_id}/transactions")
def admin_user_transactions(
    user_id: str,
    authorization: str = Header(default=""),
):
    require_admin(authorization)

    if not re.fullmatch(r"[0-9a-fA-F-]{36}", user_id):
        raise HTTPException(400, "ID-и муштарӣ нодуруст аст")

    rows = db_request(
        "GET",
        "credit_transactions",
        params={
            "select": "id,amount,transaction_type,description,created_at",
            "user_id": f"eq.{user_id}",
            "order": "created_at.desc",
            "limit": "50",
        },
    ).json()

    return {"transactions": rows}


@app.post("/api/admin/credits")
def admin_change_credits(
    payload: AdminCreditInput,
    authorization: str = Header(default=""),
):
    require_admin(authorization)

    if payload.action not in ("add", "deduct"):
        raise HTTPException(400, "Амалиёт нодуруст аст")

    if not re.fullmatch(r"[0-9a-fA-F-]{36}", payload.user_id):
        raise HTTPException(400, "ID-и муштарӣ нодуруст аст")

    amount = payload.amount if payload.action == "add" else -payload.amount

    result = rpc(
        "gemdub_change_balance",
        {
            "p_user_id": payload.user_id,
            "p_amount": amount,
            "p_type": "adjustment",
            "p_description": "Admin: " + payload.description.strip(),
        },
    )

    return {
        "success": True,
        "balance": result,
        "amount": amount,
    }

# =============== END ADMIN API ===============
