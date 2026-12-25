from backend.memory.usage import record_usage
import asyncio
import logging
import re
import httpx
from typing import List, Dict, Any, AsyncGenerator, Optional
from backend.config import settings

logger = logging.getLogger("zauq.gemini_client")

def sanitize_response_output(text: str, *, strip_drafts: bool = False) -> str:
    """
    Strips internal thinking scratchpads (<thought>...</thought>), <think>...</think>,
    and (when strip_drafts=True for Gemma models) Draft listings (Draft 1, Draft 2, Draft 3).
    """
    if not text:
        return text

    text = re.sub(r"<thought>.*?</thought>", "", text, flags=re.DOTALL).strip()
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()

    if strip_drafts and ("Draft 3" in text or "Draft 2" in text or "Draft 1" in text):
        matches = list(re.finditer(r"(?:\*+\s*)?Draft\s*\d+[^\n:]*:\s*\*?\s*(.*?)(?=\n\s*\*+\s*Draft|\Z)", text, flags=re.DOTALL | re.IGNORECASE))
        if matches:
            last_draft = matches[-1].group(1).strip()
            if last_draft:
                text = last_draft

    return text

def format_grounding_citations(text: str, grounding_meta: Optional[Dict[str, Any]]) -> str:
    """
    Extracts web search citations from Google Search Grounding metadata
    and appends clean markdown reference links to the output.
    """
    if not grounding_meta:
        return text

    chunks = grounding_meta.get("groundingChunks", [])
    if not chunks:
        return text

    sources = []
    seen_uris = set()

    for chunk in chunks:
        web = chunk.get("web", {})
        uri = web.get("uri")
        title = web.get("title") or uri
        if uri and uri not in seen_uris:
            seen_uris.add(uri)
            clean_title = (title[:60] + "...") if len(title) > 60 else title
            sources.append(f"• [{clean_title}]({uri})")

    if sources:
        citations_block = "\n\n🌐 **Web Sources & Grounding:**\n" + "\n".join(sources[:5])
        return text + citations_block

    return text

from backend.agent.types import AgentModelTurn, ToolCall, ToolResultMessage
from backend.models.tool_schemas import to_gemini_tools, normalize_tool_call_name
from backend.tools.aliases import canonical_to_alias

class GeminiClient:
    _TRANSIENT_STATUS_CODES = frozenset({429, 502, 503, 504})

    def __init__(self, api_key: str = None):
        self.api_key = api_key or settings.GEMINI_API_KEY
        self.default_model = settings.GEMINI_DEFAULT_MODEL or "gemini-2.5-flash"

    async def _post_with_retry(
        self,
        client: httpx.AsyncClient,
        url: str,
        payload: Dict[str, Any],
        model_path: str,
        headers: Optional[Dict[str, str]] = None,
    ) -> httpx.Response:
        """Execute a POST request with 1 bounded retry on transient upstream/network errors."""
        req_kwargs = {"json": payload}
        if headers:
            req_kwargs["headers"] = headers
        try:
            response = await client.post(url, **req_kwargs)
        except httpx.TransportError as exc:
            logger.warning(f"Transient Gemini transport error for {model_path} ({type(exc).__name__}); retrying once.")
            await asyncio.sleep(0.8)
            response = await client.post(url, **req_kwargs)

        if response.status_code in self._TRANSIENT_STATUS_CODES:
            logger.warning(
                f"Transient Gemini HTTP {response.status_code} for {model_path}; retrying once."
            )
            await asyncio.sleep(0.8)
            response = await client.post(url, **req_kwargs)

        if (
            response.status_code == 400
            and "thinkingConfig" in payload.get("generationConfig", {})
            and "thinking" in response.text.lower()
        ):
            logger.info(f"Model {model_path} rejected thinkingConfig; retrying without thinkingConfig.")
            payload["generationConfig"].pop("thinkingConfig", None)
            response = await client.post(url, **req_kwargs)

        return response

    def _headers(self) -> Dict[str, str]:
        return {
            "x-goog-api-key": self.api_key,
            "Content-Type": "application/json",
        }

    def _prepare_payload(
        self,
        messages: List[Dict[str, Any]],
        system_prompt: Optional[str] = None,
        temperature: float = 0.7,
        media_parts: Optional[List[Dict[str, str]]] = None,
        image_parts: Optional[List[Dict[str, str]]] = None,
        enable_search: bool = False,
        thinking_enabled: bool = False,
        tools: Optional[List[Any]] = None,
        model_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        contents = []
        system_chunks = [system_prompt.strip()] if (system_prompt and system_prompt.strip()) else []
        all_media = (media_parts or []) + (image_parts or [])
        last_user = max((i for i, m in enumerate(messages) if isinstance(m, dict) and m.get('role') == 'user'), default=-1)

        for idx, raw_msg in enumerate(messages):
            msg = raw_msg.to_dict() if isinstance(raw_msg, ToolResultMessage) else raw_msg
            msg_role = msg.get("role", "user")
            if msg_role == "system":
                sys_txt = str(msg.get("content", "") or "").strip()
                if sys_txt:
                    system_chunks.append(sys_txt)
                continue
            continuation = msg.get('_provider_continuation', {})
            if msg_role in ('assistant', 'model') and continuation.get('provider') == 'gemini':
                import copy
                contents.append(copy.deepcopy(continuation['content']))
                continue

            if msg_role in ["tool", "function"]:
                name = msg.get("name") or msg.get("tool_name") or ""
                alias = canonical_to_alias(name) if name else name
                content_val = msg.get("content", "")
                contents.append({
                    "role": "user",
                    "parts": [{
                        "functionResponse": {
                            **({'id':msg['provider_call_id']} if msg.get('provider_call_id') else {}),
                            "name": alias,
                            "response": {"name": alias, "content": str(content_val)}
                        }
                    }]
                })
                continue

            if msg_role in ["model", "assistant"] and msg.get("tool_calls"):
                parts = []
                if msg.get("content"):
                    parts.append({"text": str(msg["content"])})
                for tc in msg.get("tool_calls", []):
                    tc_name = tc.get("name", "") if isinstance(tc, dict) else tc.name
                    tc_alias = canonical_to_alias(tc_name) if tc_name else tc_name
                    tc_args = tc.get("arguments", {}) if isinstance(tc, dict) else tc.arguments
                    parts.append({"functionCall": {"name": tc_alias, "args": tc_args}})
                contents.append({"role": "model", "parts": parts})
                continue

            role = "user" if msg_role == "user" else "model"
            parts = [{"text": str(msg.get("content", ""))}]

            if idx == last_user and role == "user" and all_media:
                for item in all_media:
                    mime = item.get("mime_type") or ("image/png" if item.get("type") == "image" else "audio/ogg")
                    b64_data = item.get("bytes_b64", "")
                    if b64_data:
                        parts.append({
                            "inlineData": {
                                "mimeType": mime,
                                "data": b64_data
                            }
                        })

            contents.append({
                "role": role,
                "parts": parts
            })

        merged = []
        for content in contents:
            if merged and content['role'] == 'user' and merged[-1]['role'] == 'user':
                merged[-1]['parts'].extend(content['parts'])
            else:
                merged.append(content)
        contents = merged

        thinking_budget = 16384 if thinking_enabled else None

        payload: Dict[str, Any] = {
            "contents": contents,
            "generationConfig": {
                "temperature": temperature,
                "maxOutputTokens": 65536
            }
        }

        from backend.models.capabilities import supports_thinking
        selected_model = (model_name or self.default_model).removeprefix("models/")
        if thinking_enabled and supports_thinking('gemini', selected_model):
            payload["generationConfig"]["thinkingConfig"] = {
                **({'thinkingLevel':'high'} if selected_model.startswith('gemini-3') else {'thinkingBudget':thinking_budget})
            }

        if system_chunks:
            payload["systemInstruction"] = {
                "parts": [{"text": "\n\n".join(system_chunks)}]
            }

        if tools:
            gemini_tools = to_gemini_tools(tools)
            if gemini_tools:
                payload["tools"] = gemini_tools
        elif enable_search and getattr(settings, "GEMINI_NATIVE_GROUNDING_ENABLED", False):
            payload["tools"] = [{"googleSearch": {}}]

        return payload

    async def generate(
        self,
        messages: List[Dict[str, Any]],
        system_prompt: Optional[str] = None,
        temperature: float = 0.7,
        model_name: Optional[str] = None,
        media_parts: Optional[List[Dict[str, str]]] = None,
        image_parts: Optional[List[Dict[str, str]]] = None,
        enable_search: bool = False,
        thinking_enabled: bool = False
    ) -> str:
        if not self.api_key:
            raise ValueError("GEMINI_API_KEY is not set in environment.")

        target_model = model_name or self.default_model
        if not target_model.startswith("models/"):
            model_path = target_model
        else:
            model_path = target_model.replace("models/", "")

        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_path}:generateContent"
        payload = self._prepare_payload(
            messages=messages,
            system_prompt=system_prompt,
            temperature=temperature,
            media_parts=media_parts,
            image_parts=image_parts,
            enable_search=enable_search,
            thinking_enabled=thinking_enabled,
            model_name=target_model,
        )

        call_timeout = (
            settings.PROVIDER_DEEP_CALL_TIMEOUT_SECONDS
            if thinking_enabled
            else settings.PROVIDER_CALL_TIMEOUT_SECONDS
        )
        async with httpx.AsyncClient(timeout=httpx.Timeout(call_timeout, connect=15.0)) as client:
            response = await self._post_with_retry(client, url, payload, model_path, headers=self._headers())
            if response.status_code != 200:
                if enable_search and response.status_code == 400:
                    payload.pop("tools", None)
                    response = await client.post(url, json=payload, headers=self._headers())

                if response.status_code != 200:
                    raise RuntimeError(f"Gemini API Error ({response.status_code}) for model {model_path}: {response.text}")

            data = response.json()
            record_usage('gemini', target_model, data)
            candidates = data.get("candidates") or []
            if not candidates:
                reason = (data.get("promptFeedback") or {}).get("blockReason", "no candidates")
                raise RuntimeError(f"Gemini returned no candidates (safety/block reason: {reason})")
            try:
                candidate = candidates[0]
                raw_text = '\n'.join(p['text'] for p in candidate['content']['parts'] if 'text' in p and not p.get('thought'))
                clean_text = sanitize_response_output(raw_text, strip_drafts=("gemma" in model_path.lower()))

                grounding_meta = candidate.get("groundingMetadata")
                return format_grounding_citations(clean_text, grounding_meta)
            except (KeyError, IndexError):
                raise RuntimeError(f"Unexpected response structure from Gemini API: {data}")

    async def generate_stream(
        self,
        messages: List[Dict[str, Any]],
        system_prompt: Optional[str] = None,
        temperature: float = 0.7,
        model_name: Optional[str] = None,
        media_parts: Optional[List[Dict[str, str]]] = None,
        image_parts: Optional[List[Dict[str, str]]] = None,
        enable_search: bool = False,
        thinking_enabled: bool = False
    ) -> AsyncGenerator[str, None]:
        if not self.api_key:
            raise ValueError("GEMINI_API_KEY is not set in environment.")

        target_model = model_name or self.default_model
        if not target_model.startswith("models/"):
            model_path = target_model
        else:
            model_path = target_model.replace("models/", "")

        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_path}:streamGenerateContent?alt=sse"
        payload = self._prepare_payload(
            messages=messages,
            system_prompt=system_prompt,
            temperature=temperature,
            media_parts=media_parts,
            image_parts=image_parts,
            enable_search=enable_search,
            thinking_enabled=thinking_enabled,
            model_name=target_model,
        )

        async with httpx.AsyncClient(timeout=600.0) as client:
            async with client.stream("POST", url, json=payload, headers=self._headers()) as response:
                if response.status_code != 200:
                    error_text = await response.aread()
                    raise RuntimeError(f"Gemini Streaming Error ({response.status_code}): {error_text.decode()}")

                async for line in response.aiter_lines():
                    if line.startswith("data: "):
                        json_str = line[6:].strip()
                        if not json_str:
                            continue
                        import json
                        try:
                            data = json.loads(json_str)
                            for part in data['candidates'][0]['content']['parts']:
                                if 'text' in part and not part.get('thought'):
                                    yield part['text']
                        except (KeyError, IndexError, json.JSONDecodeError):
                            continue

    async def generate_agent_turn(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Any]] = None,
        system_prompt: Optional[str] = None,
        temperature: float = 0.7,
        model_name: Optional[str] = None,
        media_parts: Optional[List[Dict[str, str]]] = None,
        image_parts: Optional[List[Dict[str, str]]] = None,
        thinking_enabled: bool = False,
    ) -> AgentModelTurn:
        """Normalized model step in the agent loop for Gemini function calling."""
        if not self.api_key:
            raise ValueError("GEMINI_API_KEY is not set in environment.")

        target_model = model_name or self.default_model
        model_path = target_model.replace("models/", "") if target_model.startswith("models/") else target_model

        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_path}:generateContent"
        payload = self._prepare_payload(
            messages=messages,
            system_prompt=system_prompt,
            temperature=temperature,
            media_parts=media_parts,
            image_parts=image_parts,
            enable_search=False,
            thinking_enabled=thinking_enabled,
            tools=tools,
            model_name=target_model,
        )

        call_timeout = (
            settings.PROVIDER_DEEP_CALL_TIMEOUT_SECONDS
            if thinking_enabled
            else settings.PROVIDER_CALL_TIMEOUT_SECONDS
        )
        async with httpx.AsyncClient(timeout=httpx.Timeout(call_timeout, connect=15.0)) as client:
            response = await self._post_with_retry(client, url, payload, model_path, headers=self._headers())
            if response.status_code != 200:
                raise RuntimeError(f"Gemini Agent Turn Error ({response.status_code}) for model {model_path}: {response.text}")

            data = response.json()
            record_usage('gemini', target_model, data)
            candidates = data.get("candidates") or []
            if not candidates:
                reason = (data.get("promptFeedback") or {}).get("blockReason", "no candidates")
                raise RuntimeError(f"Gemini returned no candidates (safety/block reason: {reason})")
            try:
                candidate = candidates[0]
                parts = candidate.get("content", {}).get("parts", [])

                text_blocks: List[str] = []
                tool_calls: List[ToolCall] = []

                for idx, part in enumerate(parts):
                    if "functionCall" in part:
                        fc = part["functionCall"]
                        raw_name = fc.get("name", "")
                        canon_name = normalize_tool_call_name(raw_name)
                        args = fc.get("args") or {}
                        call_id = fc.get("id") or f"gemini_call_{idx+1}"
                        tool_calls.append(ToolCall(id=call_id, name=canon_name, arguments=args, provider_call_id=fc.get('id')))
                    elif "text" in part and not part.get('thought'):
                        text_blocks.append(part["text"])

                raw_text = "\n".join(text_blocks)
                clean_text = sanitize_response_output(raw_text, strip_drafts=("gemma" in model_path.lower())) if raw_text else None

                return AgentModelTurn(
                    text=clean_text if clean_text else None,
                    tool_calls=tool_calls,
                    raw_metadata=data,
                    provider_continuation={'provider':'gemini', 'content':candidate['content']},
                )
            except (KeyError, IndexError) as e:
                raise RuntimeError(f"Unexpected response structure from Gemini API: {data} ({e})")


gemini_client = GeminiClient()
