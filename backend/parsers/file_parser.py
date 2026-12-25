import io
import os
import re
import csv
import base64
import zipfile
import itertools
import mimetypes
from typing import Dict, Any, List, Tuple
from pypdf import PdfReader
from docx import Document
import openpyxl

TEXT_EXTENSIONS = {
    ".txt", ".py", ".js", ".ts", ".html", ".css", ".json", ".yaml", ".yml",
    ".md", ".log", ".sh", ".sql", ".c", ".cpp", ".h", ".java", ".go", ".rs",
    ".php", ".xml", ".ini", ".env", ".toml", ".bat", ".ps1"
}

IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}

AUDIO_EXTENSIONS = {".ogg", ".mp3", ".wav", ".m4a", ".aac", ".flac", ".opus", ".webm", ".oga"}

_MAX_PDF_PAGES = 200
_MAX_ZIP_UNCOMPRESSED_BYTES = 20_000_000
_MAX_ZIP_ENTRIES = 500
_MAX_ZIP_RATIO = 100.0
_MAX_CSV_ROWS = 101
_MAX_CSV_COLS = 50
_MAX_XLSX_ROWS = 51


def _validate_zip_archive(
    content_bytes: bytes,
    max_uncompressed: int = _MAX_ZIP_UNCOMPRESSED_BYTES,
    max_entries: int = _MAX_ZIP_ENTRIES,
    max_ratio: float = _MAX_ZIP_RATIO,
) -> None:
    """Reject ZIP bombs and malformed archives before passing to openpyxl/python-docx."""
    if not content_bytes:
        raise ValueError("Empty archive")
    compressed_size = max(1, len(content_bytes))
    total_uncompressed = 0
    with zipfile.ZipFile(io.BytesIO(content_bytes), "r") as zf:
        infos = zf.infolist()
        if len(infos) > max_entries:
            raise ValueError("Archive exceeds maximum entry count")
        for info in infos:
            if info.file_size < 0 or info.compress_size < 0:
                raise ValueError("Invalid archive entry metadata")
            total_uncompressed += info.file_size
            if total_uncompressed > max_uncompressed:
                raise ValueError("Archive exceeds maximum uncompressed size")
            entry_comp = max(1, info.compress_size)
            if info.file_size > 1_000_000 and (info.file_size / entry_comp) > max_ratio:
                raise ValueError("Archive compression ratio exceeds safe limit")
    if total_uncompressed > 1_000_000 and (total_uncompressed / compressed_size) > max_ratio:
        raise ValueError("Archive overall compression ratio exceeds safe limit")


def _sanitize_generated_filename(raw: str) -> str:
    """Sanitize LLM-emitted filenames to prevent Zip Slip, path traversal, and markdown breakout."""
    if not raw or not isinstance(raw, str):
        return ""
    cleaned = raw.strip().strip("\"'`").replace("\x00", "")
    cleaned = re.sub(r"[\r\n\t]+", "", cleaned)
    cleaned = cleaned.replace("\\", "/")
    # Strip Windows drive letters (e.g., C:/)
    cleaned = re.sub(r"^[A-Za-z]:", "", cleaned)
    cleaned = cleaned.lstrip("/")
    if not cleaned:
        return ""

    safe_parts: List[str] = []
    for seg in cleaned.split("/"):
        seg = seg.strip()
        if not seg or seg in (".", ".."):
            continue
        seg = re.sub(r"[^A-Za-z0-9._-]", "_", seg).strip(".")
        if seg:
            safe_parts.append(seg)
    if not safe_parts:
        return ""
    result = "/".join(safe_parts)
    if len(result) > 128:
        base = safe_parts[-1]
        stem, ext = os.path.splitext(base)
        result = (stem[: max(1, 128 - len(ext))] + ext)[:128]
    return result


def parse_pdf(content_bytes: bytes) -> str:
    """Extracts text page-by-page from PDF bytes with page and character caps."""
    try:
        reader = PdfReader(io.BytesIO(content_bytes))
        pages_text = []
        total_len = 0
        for idx, page in enumerate(reader.pages):
            if idx >= _MAX_PDF_PAGES:
                pages_text.append(f"\n... [PDF Truncated at {_MAX_PDF_PAGES} pages]")
                break
            text = page.extract_text() or ""
            if text.strip():
                pages_text.append(f"--- Page {idx + 1} ---\n{text.strip()}")
                total_len += len(text)
            if total_len > 120000:
                pages_text.append("\n... [PDF Content Truncated for Size Limits]")
                break
        return "\n\n".join(pages_text) if pages_text else "[PDF file contains no extractable text]"
    except Exception:
        return "[PDF Parsing Error]"


def parse_docx(content_bytes: bytes) -> str:
    """Extracts text and tables from Word (.docx) bytes with ZIP-bomb guards."""
    try:
        _validate_zip_archive(content_bytes)
        doc = Document(io.BytesIO(content_bytes))
        output = []
        total_len = 0
        for p in doc.paragraphs:
            if p.text.strip():
                output.append(p.text.strip())
                total_len += len(p.text)
            if total_len > 120000:
                break

        if total_len <= 120000:
            for table_idx, table in enumerate(doc.tables):
                output.append(f"\n--- Table {table_idx + 1} ---")
                for row in table.rows:
                    row_cells = [cell.text.strip().replace("\n", " ") for cell in row.cells]
                    row_line = "| " + " | ".join(row_cells) + " |"
                    output.append(row_line)
                    total_len += len(row_line)
                    if total_len > 120000:
                        break
                if total_len > 120000:
                    break

        if total_len > 120000:
            output.append("\n... [Docx Content Truncated for Size Limits]")

        return "\n".join(output) if output else "[Docx file contains no text]"
    except ValueError:
        return "[Docx rejected: archive failed safety checks]"
    except Exception:
        return "[Docx Parsing Error]"


def parse_excel(content_bytes: bytes, filename: str) -> str:
    """Extracts sheet data from Excel (.xlsx) or CSV bytes into Markdown tables."""
    ext = os.path.splitext(filename.lower())[1]
    if ext == ".xls":
        return "[Legacy .xls binary format is not supported; please convert to .xlsx or .csv]"

    if ext == ".csv":
        try:
            text = content_bytes.decode("utf-8", errors="replace")
            reader = csv.reader(io.StringIO(text))
            rows = list(itertools.islice(reader, _MAX_CSV_ROWS))
            if not rows:
                return "[CSV file is empty]"
            header = [str(c)[:200] for c in rows[0][:_MAX_CSV_COLS]]
            markdown_rows = [
                "| " + " | ".join(header) + " |",
                "| " + " | ".join(["---"] * len(header)) + " |",
            ]
            for r in rows[1:]:
                cells = [str(c)[:200] for c in r[:_MAX_CSV_COLS]]
                markdown_rows.append("| " + " | ".join(cells) + " |")
            return "\n".join(markdown_rows)
        except Exception:
            return "[CSV Parsing Error]"

    wb = None
    try:
        _validate_zip_archive(content_bytes)
        wb = openpyxl.load_workbook(io.BytesIO(content_bytes), read_only=True, data_only=True)
        sheets_output = []
        for sheet_name in wb.sheetnames[:3]:
            sheet = wb[sheet_name]
            rows = list(itertools.islice(sheet.iter_rows(values_only=True), _MAX_XLSX_ROWS))
            if not rows:
                continue
            sheets_output.append(f"--- Sheet: {sheet_name} ---")
            header = [str(c if c is not None else "")[:200] for c in rows[0][:_MAX_CSV_COLS]]
            sheets_output.append("| " + " | ".join(header) + " |")
            sheets_output.append("| " + " | ".join(["---"] * len(header)) + " |")
            for r in rows[1:]:
                row_str = [str(c if c is not None else "")[:200] for c in r[:_MAX_CSV_COLS]]
                sheets_output.append("| " + " | ".join(row_str) + " |")
        return "\n\n".join(sheets_output) if sheets_output else "[Excel workbook is empty]"
    except ValueError:
        return "[Excel rejected: archive failed safety checks]"
    except Exception:
        return "[Excel Parsing Error]"
    finally:
        if wb is not None:
            try:
                wb.close()
            except Exception:
                pass


def parse_text(content_bytes: bytes) -> str:
    """Decodes plain text, code, JSON, and log files."""
    try:
        return content_bytes[:500_000].decode("utf-8", errors="replace")
    except Exception:
        return "[Text Decoding Error]"


def _fence_text_block(text: str, lang: str = "") -> str:
    fence = "```"
    while fence in text:
        fence += "`"
    return f"{fence}{lang}\n{text}\n{fence}"


def parse_attachment(content_bytes: bytes, filename: str, content_type: str = "") -> Dict[str, Any]:
    """
    Main file parsing dispatcher. Detects file type (Images, Audio/Voice Notes, Documents, Text)
    and returns parsed content payload.
    """
    ext = os.path.splitext(filename.lower())[1]

    # 1. Multimodal Images
    if ext in IMAGE_EXTENSIONS or content_type.startswith("image/"):
        mime = content_type or f"image/{ext.replace('.', '')}"
        b64_str = base64.b64encode(content_bytes).decode("utf-8")
        return {
            "type": "image",
            "filename": filename,
            "mime_type": mime,
            "bytes_b64": b64_str,
            "content": f"[Attached Image: {filename}]"
        }

    # 2. Multimodal Audio / Discord Voice Notes
    if ext in AUDIO_EXTENSIONS or content_type.startswith("audio/"):
        mime = content_type or (f"audio/{ext.replace('.', '')}" if ext != ".oga" else "audio/ogg")
        if mime == "audio/opus" or ext == ".opus":
            mime = "audio/ogg"
        b64_str = base64.b64encode(content_bytes).decode("utf-8")
        return {
            "type": "audio",
            "filename": filename,
            "mime_type": mime,
            "bytes_b64": b64_str,
            "content": f"[Attached Voice Note / Audio Recording: {filename}]"
        }

    # 3. Documents & Spreadsheets
    if ext == ".pdf":
        extracted = parse_pdf(content_bytes)
    elif ext == ".docx":
        extracted = parse_docx(content_bytes)
    elif ext in [".xlsx", ".xls", ".csv"]:
        extracted = parse_excel(content_bytes, filename)
    elif ext in TEXT_EXTENSIONS or content_type.startswith("text/") or "json" in content_type:
        extracted = parse_text(content_bytes)
    else:
        extracted = parse_text(content_bytes)

    # Truncate extremely long document extractions to 120,000 chars (~30,000 tokens)
    if len(extracted) > 120000:
        extracted = extracted[:119900] + "\n... [Document Content Truncated for Prompt Length]"

    return {
        "type": "text",
        "filename": filename,
        "content": _fence_text_block(extracted),
    }


def extract_generated_files(response_text: str) -> Tuple[str, List[Dict[str, Any]]]:
    """
    Parses generated files from model output enclosed in:
    1. <zauq_file filename="app.py">...code...</zauq_file>
    2. Explicit fenced blocks with filename annotations like ```python:app.py ... ```

    Returns a tuple of (cleaned_response_text, list_of_file_dicts)
    where file dict contains {"filename": str, "content": str, "content_type": str, "bytes_b64": str}.
    """
    if not response_text:
        return response_text, []

    # Encode only sanitized content, so download bytes match the visible preview.
    from backend.security.sanitizer import sanitize_secrets
    response_text = sanitize_secrets(response_text)

    files = []
    seen_filenames = set()

    def get_lang(fname: str) -> str:
        ext = os.path.splitext(fname.lower())[1]
        ext_map = {
            ".html": "html", ".htm": "html", ".py": "python", ".js": "javascript",
            ".ts": "typescript", ".json": "json", ".css": "css", ".sql": "sql",
            ".sh": "bash", ".md": "markdown", ".cpp": "cpp", ".c": "c",
            ".rs": "rust", ".go": "go", ".java": "java", ".yaml": "yaml", ".yml": "yaml"
        }
        return ext_map.get(ext, "")

    def _record_file(raw_filename: str, code_content: str, lang: str) -> str:
        filename = _sanitize_generated_filename(raw_filename)
        if not filename or not code_content:
            return ""
        if filename in seen_filenames:
            return ""
        seen_filenames.add(filename)
        mime, _ = mimetypes.guess_type(filename)
        b64_data = base64.b64encode(code_content.encode("utf-8")).decode("utf-8")
        files.append({
            "filename": filename,
            "content": code_content,
            "content_type": mime or "text/plain",
            "bytes_b64": b64_data
        })
        if len(code_content) <= 1200:
            return f"\n\n📄 **Generated File:** `{filename}` *(downloadable file attached below)*\n{_fence_text_block(code_content, lang)}\n"
        preview_snippet = "\n".join(code_content.split("\n")[:25])
        return f"\n\n📄 **Generated File:** `{filename}` *(full file attached below)*\n{_fence_text_block(f'{preview_snippet}\n... [Full code in attached {filename}]', lang)}\n"

    # Pattern 1: <zauq_file filename="...">...</zauq_file> or unclosed <zauq_file filename="...">...
    tag_pattern = r'<zauq_file\s+filename=["\']([^"\']+)["\']>(.*?)(?:</zauq_file>|\Z)'

    def tag_replacer(match: re.Match) -> str:
        raw_filename = match.group(1)
        code_content = match.group(2).strip()
        if code_content.startswith("```") and code_content.endswith("```"):
            lines = code_content.split("\n")
            if len(lines) >= 2:
                code_content = "\n".join(lines[1:-1]).strip()
        safe_name = _sanitize_generated_filename(raw_filename)
        return _record_file(raw_filename, code_content, get_lang(safe_name))

    cleaned_text = re.sub(tag_pattern, tag_replacer, response_text, flags=re.DOTALL)

    # Pattern 2: ```lang:filename.ext ... ``` if not already captured
    fenced_file_pattern = r'```([a-zA-Z0-9_\-\+]+):([a-zA-Z0-9_\-\.\/]+)\n(.*?)```'

    def fenced_replacer(match: re.Match) -> str:
        lang = match.group(1).strip()
        raw_filename = match.group(2)
        code_content = match.group(3).strip()
        safe_name = _sanitize_generated_filename(raw_filename)
        if safe_name and code_content and safe_name not in seen_filenames:
            return _record_file(raw_filename, code_content, lang)
        return match.group(0)

    cleaned_text = re.sub(fenced_file_pattern, fenced_replacer, cleaned_text, flags=re.DOTALL)

    return cleaned_text.strip(), files
