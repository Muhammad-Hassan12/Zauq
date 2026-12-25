import re
import tempfile
from PIL import Image, ImageDraw, ImageFont
from backend.utils.temp_manager import temp_file_manager

_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
_MAX_MEME_TEXT = 300


def generate_meme_image(
    top_text: str = "",
    bottom_text: str = "",
    bg_color: str = "#1e1e2e",
    text_color: str = "#ffffff",
    style: str = "classic"
) -> str:
    """
    Renders a meme image with top and bottom text overlay using PIL/Pillow.
    Saves to private managed temp directory and returns PNG filepath.
    """
    safe_bg = bg_color if (isinstance(bg_color, str) and _HEX_COLOR_RE.match(bg_color)) else "#1e1e2e"
    safe_fg = text_color if (isinstance(text_color, str) and _HEX_COLOR_RE.match(text_color)) else "#ffffff"
    safe_top = (top_text or "")[:_MAX_MEME_TEXT]
    safe_bottom = (bottom_text or "")[:_MAX_MEME_TEXT]

    width, height = 800, 600
    image = Image.new("RGB", (width, height), color=safe_bg)
    draw = ImageDraw.Draw(image)

    # Decorative header card styling
    draw.rectangle([20, 20, width - 20, height - 20], outline="#bb9af7", width=4)

    try:
        font = ImageFont.truetype("DejaVuSans-Bold.ttf", 36)
    except IOError:
        font = ImageFont.load_default()

    def draw_text_centered(text: str, y_pos: int):
        if not text:
            return
        words = text.upper().split()[:60]
        lines = []
        current_line = []

        for word in words:
            test_line = " ".join(current_line + [word])
            bbox = draw.textbbox((0, 0), test_line, font=font)
            line_w = bbox[2] - bbox[0]
            if line_w < (width - 80):
                current_line.append(word)
            else:
                if current_line:
                    lines.append(" ".join(current_line))
                current_line = [word]
        if current_line:
            lines.append(" ".join(current_line))

        line_height = 45
        for i, line in enumerate(lines[:6]):
            bbox = draw.textbbox((0, 0), line, font=font)
            text_w = bbox[2] - bbox[0]
            x = (width - text_w) // 2
            y = y_pos + (i * line_height)

            for offset_x in (-2, 0, 2):
                for offset_y in (-2, 0, 2):
                    draw.text((x + offset_x, y + offset_y), line, font=font, fill="#000000")
            draw.text((x, y), line, font=font, fill=safe_fg)

    if safe_top:
        draw_text_centered(safe_top, y_pos=50)
    if safe_bottom:
        draw_text_centered(safe_bottom, y_pos=height - 130)

    with tempfile.NamedTemporaryFile(
        dir=temp_file_manager.get_temp_dir(),
        prefix="zauq_meme_",
        suffix=".png",
        delete=False,
    ) as tmp:
        output_path = tmp.name
    image.save(output_path, format="PNG")
    return output_path
