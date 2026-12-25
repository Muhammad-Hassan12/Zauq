import asyncio
import tempfile
import edge_tts
from backend.utils.temp_manager import temp_file_manager

_MAX_TTS_CHARS = 2000
_TTS_TIMEOUT_SECONDS = 25.0

VOICE_PRESETS = {
    # English
    "christopher": "en-US-ChristopherNeural",
    "ava": "en-US-AvaNeural",
    "guy": "en-US-GuyNeural",
    "sonia": "en-GB-SoniaNeural",
    "brian": "en-GB-RyanNeural",
    # Urdu
    "asad": "ur-PK-AsadNeural",
    "uzma": "ur-PK-UzmaNeural",
    # Hindi
    "madhur": "hi-IN-MadhurNeural",
    "swara": "hi-IN-SwaraNeural",
    # Arabic
    "hamed": "ar-SA-HamedNeural",
    "zariyah": "ar-SA-ZariyahNeural",
    # Spanish
    "alvaro": "es-ES-AlvaroNeural",
    "elvira": "es-ES-ElviraNeural",
    # French
    "henri": "fr-FR-HenriNeural",
    "denise": "fr-FR-DeniseNeural",
    # German
    "conrad": "de-DE-ConradNeural",
    "katja": "de-DE-KatjaNeural",
    # Japanese
    "keita": "ja-JP-KeitaNeural",
    "nanami": "ja-JP-NanamiNeural"
}


async def generate_tts_audio(text: str, voice: str = "en-US-ChristopherNeural") -> str:
    """
    Synthesizes speech from text using Microsoft Edge TTS (free cloud neural synthesis).
    Saves and returns path to generated .mp3 file inside the managed private temp dir.
    """
    safe_text = (text or "").strip()[:_MAX_TTS_CHARS]
    if not safe_text:
        raise ValueError("TTS text cannot be empty.")

    selected_voice = VOICE_PRESETS.get((voice or "christopher").lower(), voice)
    communicate = edge_tts.Communicate(safe_text, selected_voice)

    with tempfile.NamedTemporaryFile(
        dir=temp_file_manager.get_temp_dir(),
        prefix="zauq_tts_",
        suffix=".mp3",
        delete=False,
    ) as tmp:
        output_path = tmp.name

    await asyncio.wait_for(communicate.save(output_path), timeout=_TTS_TIMEOUT_SECONDS)
    return output_path
