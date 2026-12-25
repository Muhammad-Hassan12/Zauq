import re
from typing import List


def split_message_chunks(text: str, max_length: int = 1900) -> List[str]:
    """
    Splits long text into clean chunks for Discord messages (guaranteed len <= max_length).
    Preserves fenced code block boundaries cleanly and always splits oversized single lines.
    """
    if not text:
        return ["*No output generated.*"]

    if max_length < 20:
        return [text[i:i + max_length] for i in range(0, len(text), max_length)]

    if len(text) <= max_length:
        return [text]

    chunks: List[str] = []
    current_chunk = ""
    in_code_block = False
    code_block_lang = ""

    def _close_reserve() -> int:
        return 4 if in_code_block else 0  # len("\n```")

    def _open_fence() -> str:
        return f"```{code_block_lang}\n" if in_code_block else ""

    def _flush() -> None:
        nonlocal current_chunk
        if current_chunk:
            chunk = current_chunk + ("\n```" if in_code_block else "")
            chunks.append(chunk[:max_length])
            current_chunk = ""

    for line in text.split("\n"):
        is_fence_line = line.startswith("```")

        if is_fence_line:
            if not in_code_block:
                # Opening fence: make sure opening fence + newline + future closing fits
                if current_chunk and len(current_chunk) + 1 + len(line) > max_length:
                    _flush()
                lang = line[3:].strip()
                if len(line) > max_length:
                    line = line[:max_length]
                current_chunk = f"{current_chunk}\n{line}" if current_chunk else line
                in_code_block = True
                code_block_lang = lang
            else:
                # Closing fence: append to current chunk if it fits, otherwise flush and emit closing
                if current_chunk and len(current_chunk) + 1 + len(line) <= max_length:
                    current_chunk += "\n" + line
                else:
                    if current_chunk:
                        chunks.append((current_chunk + "\n```")[:max_length])
                        current_chunk = ""
                    else:
                        chunks.append(line[:max_length])
                in_code_block = False
                code_block_lang = ""
            continue

        # Regular content line
        reserve = _close_reserve()
        prefix_if_new = _open_fence()
        sep_len = 1 if current_chunk else 0

        if len(current_chunk) + sep_len + len(line) + reserve <= max_length:
            current_chunk = f"{current_chunk}\n{line}" if current_chunk else line
            continue

        # Line does not fit in current_chunk; flush existing content first
        if current_chunk:
            _flush()
            current_chunk = prefix_if_new.rstrip("\n") if in_code_block else ""

        # Now try placing the line cleanly into the fresh chunk
        fresh_prefix = _open_fence()
        if len(fresh_prefix) + len(line) + reserve <= max_length:
            current_chunk = (fresh_prefix + line) if in_code_block else line
        else:
            # Oversized single line: slice strictly to fit within max_length including fence overhead
            available = max(1, max_length - len(fresh_prefix) - reserve)
            pieces = [line[i:i + available] for i in range(0, len(line), available)]
            for piece in pieces[:-1]:
                chunk = (fresh_prefix + piece + ("\n```" if in_code_block else ""))
                chunks.append(chunk[:max_length])
            current_chunk = (fresh_prefix + pieces[-1]) if in_code_block else pieces[-1]

    if current_chunk:
        if in_code_block and len(current_chunk) + 4 <= max_length:
            current_chunk += "\n```"
        chunks.append(current_chunk[:max_length])

    return chunks or ["*No output generated.*"]


def compress_assistant_history(text: str, max_chars: int = 350) -> str:
    """
    Intelligent Assistant History Compressor.
    Replaces raw code blocks with semantic tags [Provided <lang> snippet (~N lines)]
    and extracts key summary lines up to ~350 chars (~75 tokens) for history efficiency.
    """
    if not text:
        return ""

    def replace_code_block(match: re.Match) -> str:
        lang = match.group(1).strip() if match.group(1) else "code"
        code_body = match.group(2) or ""
        line_count = len(code_body.strip().split("\n"))
        return f"\n[Provided {lang} snippet (~{line_count} lines)]\n"

    pattern = r"```([a-zA-Z0-9_\-\+]*)\n(.*?)```"
    compressed = re.sub(pattern, replace_code_block, text, flags=re.DOTALL)
    compressed = re.sub(r"\n{3,}", "\n\n", compressed).strip()

    if len(compressed) > max_chars:
        trimmed = compressed[:max_chars]
        last_space = trimmed.rfind(" ")
        if last_space > 100:
            trimmed = trimmed[:last_space]
        compressed = trimmed + "..."

    return compressed
