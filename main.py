
import os
import tempfile
import requests

from fastapi import FastAPI, UploadFile, File, Form, HTTPException
from fastapi.middleware.cors import CORSMiddleware

app = FastAPI(title="GEM DUB AI API", version="2.0.0")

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
        raise HTTPException(
            status_code=500,
            detail="ELEVENLABS_API_KEY is not configured on the server"
        )
    return {"xi-api-key": api_key}


@app.get("/")
def home():
    return {"app": "GEM DUB AI", "status": "online"}


@app.get("/health")
def health():
    return {"status": "healthy"}


@app.post("/api/v1/dubbing/create")
async def create_dubbing(
    video: UploadFile = File(...),
    languages: str = Form(...),
    voice_mode: str = Form("multi"),
):
    if not video.filename:
        raise HTTPException(status_code=400, detail="Video filename is missing")

    allowed = (".mp4", ".mkv", ".mov", ".avi", ".webm")
    if not video.filename.lower().endswith(allowed):
        raise HTTPException(status_code=400, detail="Unsupported video format")

    selected = [
        item.strip().lower()
        for item in languages.split(",")
        if item.strip()
    ]

    if not 1 <= len(selected) <= 2:
        raise HTTPException(
            status_code=400,
            detail="Select one or two languages"
        )

    if len(set(selected)) != len(selected):
        raise HTTPException(status_code=400, detail="Duplicate languages")

    invalid = [item for item in selected if item not in SUPPORTED_LANGUAGES]
    if invalid:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported languages: {', '.join(invalid)}"
        )

    if voice_mode not in {"single", "multi"}:
        raise HTTPException(status_code=400, detail="Invalid voice mode")

    temp_path = None

    try:
        headers = elevenlabs_headers()

        suffix = os.path.splitext(video.filename)[1].lower()

        with tempfile.NamedTemporaryFile(
            delete=False,
            suffix=suffix
        ) as temp_file:
            temp_path = temp_file.name
            size = 0

            while True:
                chunk = await video.read(1024 * 1024)
                if not chunk:
                    break

                size += len(chunk)
                if size > MAX_FILE_SIZE:
                    raise HTTPException(
                        status_code=413,
                        detail="Video exceeds the 200 MB upload limit"
                    )

                temp_file.write(chunk)

        if size == 0:
            raise HTTPException(status_code=400, detail="Empty video file")

        first_language = SUPPORTED_LANGUAGES[selected[0]]

        with open(temp_path, "rb") as source:
            response = requests.post(
                ELEVENLABS_URL,
                headers=headers,
                data={
                    "model_id": "dubbing_v2",
                    "target_language": first_language,
                    "reference": "GEM DUB AI"
                },
                files={
                    "file": (
                        video.filename,
                        source,
                        video.content_type or "application/octet-stream"
                    )
                },
                timeout=300
            )

        if not response.ok:
            raise HTTPException(
                status_code=502,
                detail=f"ElevenLabs project error: {response.text[:1000]}"
            )

        project = response.json()
        project_id = project.get("project_id")

        if not project_id:
            raise HTTPException(
                status_code=502,
                detail="ElevenLabs did not return a project ID"
            )

        language_ids = {}

        if project.get("language_ids"):
            language_ids[selected[0]] = project["language_ids"][0]

        if len(selected) == 2:
            second_language = SUPPORTED_LANGUAGES[selected[1]]

            second_response = requests.post(
                f"{ELEVENLABS_URL}/{project_id}/language",
                headers={
                    **headers,
                    "Content-Type": "application/json"
                },
                json={"target_language": second_language},
                timeout=60
            )

            if not second_response.ok:
                raise HTTPException(
                    status_code=502,
                    detail=(
                        "First language project was created, "
                        "but second language failed: "
                        + second_response.text[:1000]
                    )
                )

            second_data = second_response.json()
            language_ids[selected[1]] = second_data.get("language_id")

        return {
            "app": "GEM DUB AI",
            "status": "created",
            "project_id": project_id,
            "project_status": project.get("status"),
            "model": "dubbing_v2",
            "languages": selected,
            "language_ids": language_ids,
            "voice_mode_requested": voice_mode,
            "message": (
                "Dubbing project created. "
                "Check status endpoint for progress."
            )
        }

    except HTTPException:
        raise

    except requests.RequestException as error:
        raise HTTPException(
            status_code=502,
            detail=f"ElevenLabs connection error: {str(error)}"
        )

    finally:
        if temp_path and os.path.exists(temp_path):
            os.remove(temp_path)


@app.get("/api/v1/dubbing/status/{project_id}")
def dubbing_status(project_id: str):
    headers = elevenlabs_headers()

    project_response = requests.get(
        f"{ELEVENLABS_URL}/{project_id}",
        headers=headers,
        timeout=60
    )

    if not project_response.ok:
        raise HTTPException(
            status_code=project_response.status_code,
            detail=project_response.text[:1000]
        )

    project = project_response.json()
    results = []

    for language_id in project.get("language_ids", []):
        language_response = requests.get(
            f"{ELEVENLABS_URL}/{project_id}/language/{language_id}",
            headers=headers,
            timeout=60
        )

        if language_response.ok:
            language = language_response.json()
            results.append({
                "language_id": language_id,
                "language": language.get("target_language"),
                "status": language.get("status"),
                "outputs": language.get("outputs")
            })

    return {
        "project_id": project_id,
        "project_status": project.get("status"),
        "languages": results
    }
