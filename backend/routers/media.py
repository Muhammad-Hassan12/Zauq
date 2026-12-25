import asyncio
import base64
import logging
import re
import tempfile
from typing import Optional
import httpx
from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from backend.config import settings
from backend.media.tts import generate_tts_audio
from backend.media.meme_generator import generate_meme_image
from backend.media.gemini_image import gemini_image_client
from backend.security.sanitizer import sanitize_secrets
from backend.security.ssrf import is_safe_public_url_async
from backend.utils.temp_manager import temp_file_manager

logger = logging.getLogger("zauq.media")

router = APIRouter(prefix="/api/media", tags=["Media Engine"])

_MODEL_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
_MAX_IMAGE_DOWNLOAD_BYTES = 15 * 1024 * 1024  # 15 MB


class TTSRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=2000)
    voice: Optional[str] = Field(default="christopher", max_length=64)


class MemeRequest(BaseModel):
    top_text: Optional[str] = Field(default="", max_length=300)
    bottom_text: Optional[str] = Field(default="", max_length=300)
    bg_color: Optional[str] = Field(default="#1e1e2e", max_length=16)
    text_color: Optional[str] = Field(default="#ffffff", max_length=16)


class ImageGenRequest(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=2000)
    model: Optional[str] = Field(default="gemini-3.1-flash-image", max_length=100)


def _write_managed_temp_bytes(data: bytes, prefix: str, suffix: str) -> str:
    with tempfile.NamedTemporaryFile(
        dir=temp_file_manager.get_temp_dir(),
        prefix=prefix,
        suffix=suffix,
        delete=False,
    ) as tmp:
        tmp.write(data)
        return tmp.name


async def _download_safe_image(img_url: str) -> bytes:
    """Download remote image bytes with SSRF guard, status check, MIME check, and byte cap."""
    if not await is_safe_public_url_async(img_url):
        raise HTTPException(status_code=502, detail="Upstream image URL rejected by security policy.")

    from backend.search.fetcher import _bounded_get_bytes
    status_code, headers, body = await _bounded_get_bytes(
        img_url,
        timeout=20.0,
        max_bytes=_MAX_IMAGE_DOWNLOAD_BYTES,
    )
    if status_code != 200:
        raise HTTPException(status_code=502, detail="Failed to retrieve generated image from upstream host.")
    ct = (headers.get("content-type") or "").lower()
    if ct and not ct.startswith("image/") and "octet-stream" not in ct:
        raise HTTPException(status_code=502, detail="Upstream returned non-image content.")
    if not body:
        raise HTTPException(status_code=502, detail="Upstream returned empty image data.")
    return body


@router.post("/tts")
async def create_tts(req: TTSRequest):
    try:
        audio_path = await generate_tts_audio(req.text, req.voice or "christopher")
        temp_file_manager.register(audio_path)
        return FileResponse(audio_path, media_type="audio/mpeg", filename="tts_speech.mp3")
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    except asyncio.TimeoutError:
        raise HTTPException(status_code=504, detail="TTS synthesis timed out.")
    except Exception as e:
        logger.error("TTS generation error: %s", sanitize_secrets(str(e)))
        raise HTTPException(status_code=500, detail="TTS generation failed.")


@router.post("/meme")
async def create_meme(req: MemeRequest):
    try:
        image_path = await asyncio.to_thread(
            generate_meme_image,
            req.top_text or "",
            req.bottom_text or "",
            req.bg_color or "#1e1e2e",
            req.text_color or "#ffffff",
        )
        temp_file_manager.register(image_path)
        return FileResponse(image_path, media_type="image/png", filename="meme.png")
    except Exception as e:
        logger.error("Meme generation error: %s", sanitize_secrets(str(e)))
        raise HTTPException(status_code=500, detail="Meme generation failed.")


@router.post("/image")
async def create_image(req: ImageGenRequest):
    raw_model = (req.model or "gemini-3.1-flash-image").strip()
    if not _MODEL_NAME_RE.fullmatch(raw_model):
        raise HTTPException(status_code=400, detail="Invalid image model name.")
    selected_model = raw_model.lower()

    # Route 1: Gemini Native Image Generation (Primary)
    if "gemini" in selected_model or "imagen" in selected_model or selected_model == "default":
        if not settings.GEMINI_API_KEY:
            raise HTTPException(status_code=400, detail="GEMINI_API_KEY is not configured for AI image generation.")
        try:
            target_model = "gemini-3.1-flash-image" if ("gemini" in selected_model or selected_model == "default") else raw_model
            img_bytes = await gemini_image_client.generate_image(req.prompt, model_name=target_model)
            temp_path = await asyncio.to_thread(_write_managed_temp_bytes, img_bytes, "gemini_art_", ".png")
            temp_file_manager.register(temp_path)
            return FileResponse(temp_path, media_type="image/png", filename="zauq_ai_art.png")
        except ValueError as ve:
            raise HTTPException(status_code=400, detail=str(ve))
        except Exception as gem_err:
            logger.error("Gemini image generation failed: %s", sanitize_secrets(str(gem_err)))
            raise HTTPException(status_code=502, detail="Gemini image generation failed.")

    # Route 2: DigitalOcean Gradient Image Generation
    if "stable-diffusion" in selected_model or "ideogram" in selected_model:
        if not settings.DO_MODEL_ACCESS_KEY:
            raise HTTPException(status_code=400, detail="DigitalOcean Gradient Key (DO_MODEL_ACCESS_KEY) is not configured.")
        try:
            url = "https://inference.do-ai.run/v1/images/generations"
            headers = {
                "Authorization": f"Bearer {settings.DO_MODEL_ACCESS_KEY}",
                "Content-Type": "application/json"
            }
            payload = {
                "prompt": req.prompt,
                "model": raw_model,
                "n": 1,
                "size": "1024x1024"
            }
            async with httpx.AsyncClient(timeout=45.0, follow_redirects=False, trust_env=False) as client:
                res = await client.post(url, headers=headers, json=payload)
                if res.status_code != 200:
                    logger.error("DO Image Gen API Error (%s)", res.status_code)
                    raise HTTPException(status_code=502, detail=f"DigitalOcean image API error (HTTP {res.status_code}).")

                data = res.json()
                img_item = (data.get("data") or [{}])[0]
                img_url = img_item.get("url")
                b64_json = img_item.get("b64_json")

            if img_url:
                img_bytes = await _download_safe_image(img_url)
                temp_path = await asyncio.to_thread(_write_managed_temp_bytes, img_bytes, "do_art_", ".png")
                temp_file_manager.register(temp_path)
                return FileResponse(temp_path, media_type="image/png", filename="do_image.png")
            elif b64_json:
                decoded = await asyncio.to_thread(base64.b64decode, b64_json)
                if len(decoded) > _MAX_IMAGE_DOWNLOAD_BYTES:
                    raise HTTPException(status_code=502, detail="Generated image exceeded size limit.")
                temp_path = await asyncio.to_thread(_write_managed_temp_bytes, decoded, "do_art_", ".png")
                temp_file_manager.register(temp_path)
                return FileResponse(temp_path, media_type="image/png", filename="do_image.png")
            else:
                raise HTTPException(status_code=502, detail="Invalid response structure from DigitalOcean Image API.")

        except HTTPException:
            raise
        except Exception as do_err:
            logger.error("DO Image Gen exception: %s", sanitize_secrets(str(do_err)))
            raise HTTPException(status_code=502, detail="DigitalOcean image generation failed.")

    # Route 3: Fallback Offline Card
    try:
        image_path = await asyncio.to_thread(
            generate_meme_image,
            f"AI ART ({raw_model}):",
            req.prompt[:70],
            "#0f172a",
            "#38bdf8",
        )
        temp_file_manager.register(image_path)
        return FileResponse(image_path, media_type="image/png", filename="ai_image.png")
    except Exception as e:
        logger.error("Fallback image card error: %s", sanitize_secrets(str(e)))
        raise HTTPException(status_code=500, detail="Image generation failed.")
