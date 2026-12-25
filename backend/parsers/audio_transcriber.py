import logging
import httpx
from typing import Optional
from backend.config import settings

logger = logging.getLogger("zauq.audio_transcriber")

_MAX_AUDIO_B64_CHARS = 14_000_000  # ~10MB decoded


class AudioTranscriber:
    """
    Multilingual Audio Transcriber using Gemini Flash.
    Provides lossless speech-to-text for Urdu, Hindi, Arabic, English, and all global languages
    when routing to text-only models (DigitalOcean, Ollama, Kaggle).
    """

    def __init__(self, api_key: Optional[str] = None):
        self.api_key = api_key

    async def transcribe(self, audio_bytes_b64: str, mime_type: str = "audio/ogg") -> str:
        """
        Transcribes audio bytes into exact spoken text in the original language.
        """
        api_key = self.api_key or settings.GEMINI_API_KEY
        if not api_key:
            logger.warning("GEMINI_API_KEY is not set for audio transcription.")
            return "[Audio file provided - API key missing for transcription]"
        if not audio_bytes_b64 or len(audio_bytes_b64) > _MAX_AUDIO_B64_CHARS:
            return "[Audio file rejected: exceeds maximum size limit]"

        url = "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent"
        headers = {
            "x-goog-api-key": api_key,
            "Content-Type": "application/json",
        }
        payload = {
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {
                            "inlineData": {
                                "mimeType": mime_type,
                                "data": audio_bytes_b64
                            }
                        },
                        {
                            "text": (
                                "Transcribe the exact spoken words in this audio verbatim. "
                                "Preserve the original spoken language (Urdu, Hindi, English, Arabic, etc.) and original script/alphabet. "
                                "Do NOT translate, do NOT summarize, do NOT output explanations. Output ONLY the raw spoken text."
                            )
                        }
                    ]
                }
            ],
            "generationConfig": {
                "temperature": 0.0,
                "maxOutputTokens": 2048
            }
        }

        try:
            async with httpx.AsyncClient(timeout=30.0, trust_env=False) as client:
                res = await client.post(url, headers=headers, json=payload)
                if res.status_code == 200:
                    data = res.json()
                    candidates = data.get("candidates") or []
                    if not candidates:
                        return "[Audio transcription returned no output]"
                    parts = (candidates[0].get("content") or {}).get("parts") or []
                    text = "".join(p.get("text", "") for p in parts if isinstance(p, dict)).strip()
                    return text or "[Audio transcription returned empty text]"
                else:
                    logger.error(f"Audio transcription failed ({res.status_code})")
                    return f"[Audio transcription error: HTTP {res.status_code}]"
        except Exception as e:
            logger.error("Audio transcription exception: %s", type(e).__name__)
            return "[Audio transcription failed]"


audio_transcriber = AudioTranscriber()
