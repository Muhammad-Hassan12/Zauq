import base64
import re
import httpx
from typing import Optional
from backend.config import settings

_MODEL_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,100}$")


class GeminiImageClient:
    def __init__(self, api_key: Optional[str] = None):
        self.api_key = api_key

    def _headers(self) -> dict[str, str]:
        api_key = self.api_key or settings.GEMINI_API_KEY
        if not api_key:
            raise ValueError("GEMINI_API_KEY is not configured.")
        return {
            "x-goog-api-key": api_key,
            "Content-Type": "application/json",
        }

    async def generate_image(self, prompt: str, model_name: str = "gemini-3.1-flash-image") -> bytes:
        headers = self._headers()
        clean_model = (model_name or "gemini-3.1-flash-image").strip()
        if not _MODEL_NAME_RE.fullmatch(clean_model):
            raise ValueError("Invalid image model name.")

        # If model is imagen endpoint
        if "imagen" in clean_model.lower():
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{clean_model}:generateImages"
            payload = {
                "prompt": prompt,
                "numberOfImages": 1,
                "outputMimeType": "image/png",
                "aspectRatio": "1:1"
            }
            async with httpx.AsyncClient(timeout=45.0, trust_env=False) as client:
                res = await client.post(url, headers=headers, json=payload)
                if res.status_code != 200:
                    raise RuntimeError(f"Imagen API Error (HTTP {res.status_code})")
                data = res.json()
                try:
                    b64_data = data["generatedImages"][0]["image"]["imageBytes"]
                    return base64.b64decode(b64_data)
                except (KeyError, IndexError):
                    raise RuntimeError("Unexpected response structure from Imagen API.")

        # Native Gemini multimodal image generation (gemini-3.1-flash-image / Nano Banana)
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{clean_model}:generateContent"
        payload = {
            "contents": [
                {
                    "parts": [{"text": f"Generate an image of: {prompt}"}]
                }
            ],
            "generationConfig": {
                "responseModalities": ["TEXT", "IMAGE"]
            }
        }

        async with httpx.AsyncClient(timeout=45.0, trust_env=False) as client:
            res = await client.post(url, headers=headers, json=payload)
            if res.status_code != 200:
                fallback_url = "https://generativelanguage.googleapis.com/v1beta/models/imagen-3.0-generate-002:generateImages"
                fallback_payload = {
                    "prompt": prompt,
                    "numberOfImages": 1,
                    "outputMimeType": "image/png",
                    "aspectRatio": "1:1"
                }
                fallback_res = await client.post(fallback_url, headers=headers, json=fallback_payload)
                if fallback_res.status_code == 200:
                    data = fallback_res.json()
                    try:
                        b64_data = data["generatedImages"][0]["image"]["imageBytes"]
                        return base64.b64decode(b64_data)
                    except (KeyError, IndexError):
                        pass
                raise RuntimeError(f"Gemini Image Gen Error (HTTP {res.status_code})")

            data = res.json()
            candidates = data.get("candidates", [])
            if not candidates:
                raise RuntimeError("No image candidate generated.")

            parts = (candidates[0].get("content") or {}).get("parts", [])
            for part in parts:
                if "inlineData" in part:
                    b64_data = part["inlineData"]["data"]
                    return base64.b64decode(b64_data)

            raise RuntimeError("No inline image data found in response.")


gemini_image_client = GeminiImageClient()
