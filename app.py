
from fastapi import FastAPI, UploadFile, File, Form, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from typing import Optional
import os

app = FastAPI(title="GEM DUB AI API", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

SUPPORTED_LANGUAGES = {"tajik", "persian", "russian"}
MAX_FILE_SIZE = 500 * 1024 * 1024  # 500 MB


@app.get("/")
def home():
    return {"app": "GEM DUB AI", "status": "online"}


@app.get("/health")
def health():
    return {"status": "healthy", "service": "GEM DUB AI"}


@app.post("/api/v1/dubbing/create")
async def create_dubbing(
    video: UploadFile = File(...),
    languages: str = Form(...),
    voice_mode: str = Form("single"),
):
    # Validate uploaded file
    if not video.filename:
        raise HTTPException(status_code=400, detail="No video filename provided")

    allowed_extensions = (".mp4", ".mkv", ".mov", ".avi", ".webm")
    if not video.filename.lower().endswith(allowed_extensions):
        raise HTTPException(status_code=400, detail="Unsupported video format")

    # Validate selected languages
    selected_languages = [
        lang.strip().lower() for lang in languages.split(",") if lang.strip()
    ]

    if not 1 <= len(selected_languages) <= 2:
        raise HTTPException(
            status_code=400,
            detail="Select one or two dubbing languages"
        )

    if len(set(selected_languages)) != len(selected_languages):
        raise HTTPException(status_code=400, detail="Duplicate languages selected")

    invalid_languages = set(selected_languages) - SUPPORTED_LANGUAGES
    if invalid_languages:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported languages: {', '.join(invalid_languages)}"
        )

    if voice_mode not in {"single", "multi"}:
        raise HTTPException(status_code=400, detail="Invalid voice mode")

    # Dubbing engine is not connected yet.
    raise HTTPException(
        status_code=501,
        detail=(
            "AI dubbing engine is not connected yet. "
            "No video was processed or generated."
        )
    )


@app.get("/api/v1/dubbing/status/{task_id}")
def dubbing_status(task_id: str):
    raise HTTPException(
        status_code=404,
        detail="Task not found. No dubbing task has been created."
    )
