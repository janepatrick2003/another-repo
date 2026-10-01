# type: ignore

import os
import re
import asyncio
import pickle
import httpx
import json as _json
from pathlib import Path
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
from typing import List, Any, AsyncGenerator, Dict, Annotated, Tuple
from pydantic import Field
from tiktoken import get_encoding
from openai import AsyncOpenAI
from anthropic import AsyncAnthropicFoundry
from azure.identity import ClientSecretCredential as SyncSC
from agent_framework import Agent, AgentSession
from agent_framework_foundry import FoundryChatClient
from agent_framework_anthropic import AnthropicClient
from agent_framework_openai import OpenAIChatCompletionClient  # NOT OpenAIChatClient — see _create_custom_provider_agent

# Patch AnthropicClient._prepare_message_for_anthropic to safely consolidate thinking blocks and signature deltas.
def _patched_prepare_message_for_anthropic(self, message):
    a_content = []
    reasoning_contents = []
    for content in message.contents:
        match getattr(content, "type", None):
            case "text":
                if getattr(content, "text", None):
                    a_content.append({"type": "text", "text": content.text})
            case "data":
                if hasattr(content, "has_top_level_media_type") and content.has_top_level_media_type("image"):
                    from agent_framework_anthropic._chat_client import _get_data_bytes_as_str
                    a_content.append({
                        "type": "image",
                        "source": {
                            "data": _get_data_bytes_as_str(content),
                            "media_type": content.media_type,
                            "type": "base64",
                        },
                    })
            case "uri":
                if hasattr(content, "has_top_level_media_type") and content.has_top_level_media_type("image"):
                    a_content.append({
                        "type": "image",
                        "source": {"type": "url", "url": content.uri},
                    })
            case "function_call":
                a_content.append({
                    "type": "tool_use",
                    "id": content.call_id,
                    "name": content.name,
                    "input": content.parse_arguments(),
                })
            case "function_result":
                if getattr(content, "items", None):
                    tool_content = []
                    for item in content.items:
                        if item.type == "text":
                            tool_content.append({"type": "text", "text": item.text or ""})
                        elif item.type == "data" and item.has_top_level_media_type("image"):
                            from agent_framework_anthropic._chat_client import _get_data_bytes_as_str
                            tool_content.append({
                                "type": "image",
                                "source": {
                                    "data": _get_data_bytes_as_str(item),
                                    "media_type": item.media_type,
                                    "type": "base64",
                                },
                            })
                        elif item.type == "uri" and item.has_top_level_media_type("image"):
                            tool_content.append({
                                "type": "image",
                                "source": {"type": "url", "url": item.uri},
                            })
                    tool_result_content = (
                        tool_content if tool_content else (content.result if content.result is not None else "")
                    )
                    a_content.append({
                        "type": "tool_result",
                        "tool_use_id": content.call_id,
                        "content": tool_result_content,
                        "is_error": getattr(content, "exception", None) is not None,
                    })
                else:
                    a_content.append({
                        "type": "tool_result",
                        "tool_use_id": content.call_id,
                        "content": content.result if content.result is not None else "",
                        "is_error": getattr(content, "exception", None) is not None,
                    })
            case "mcp_server_tool_call":
                a_content.append({
                    "type": "mcp_tool_use",
                    "id": content.call_id,
                    "name": content.tool_name,
                    "server_name": content.server_name or "",
                    "input": content.parse_arguments() or {},
                })
            case "mcp_server_tool_result":
                a_content.append({
                    "type": "mcp_tool_result",
                    "tool_use_id": content.call_id,
                    "content": content.output if content.output is not None else "",
                })
            case "text_reasoning":
                reasoning_contents.append(content)
            case _:
                pass

    if reasoning_contents:
        thinking_texts = [getattr(c, "text", "") for c in reasoning_contents if getattr(c, "text", None)]
        signatures = [getattr(c, "protected_data", None) for c in reasoning_contents if getattr(c, "protected_data", None)]
        combined_thinking = "".join(thinking_texts)
        combined_signature = signatures[-1] if signatures else None

        if combined_thinking or combined_signature:
            thinking_block = {"type": "thinking", "thinking": combined_thinking}
            if combined_signature:
                thinking_block["signature"] = combined_signature
            a_content.insert(0, thinking_block)

    from agent_framework_anthropic._chat_client import ROLE_MAP
    return {
        "role": ROLE_MAP.get(message.role, "user"),
        "content": a_content,
    }

AnthropicClient._prepare_message_for_anthropic = _patched_prepare_message_for_anthropic
from backend.ai.agent_registry import REGISTERED_AGENTS
from backend.infrastructure.aisearch.search_service import AISearchService
from backend.common.logger import logging, logger
from backend.common.settings import settings
from backend.common.observability import initialize_tracer, trace_agent_invocation
from backend.assets.instructions import BASE_SYSTEM_INSTRUCTIONS, TOOL_PROMPT_MAPPING, MERMAID_SYNTAX_INSTRUCTIONS, EXCALIDRAW_POLICY, MERMAID_SYNTAX_INSTRUCTIONS_EXPLICIT
from backend.infrastructure.blob.blob_service import BlobService
from backend.infrastructure.database.db import AsyncSessionLocal
from backend.infrastructure.doc_intelligence.service import DocIntelligenceService
from backend.infrastructure.document_generator.doc_generator import build_document
from backend.infrastructure.document_generator.xls_generator import build_xls_document
from backend.domains.files.model import FileProcessingStatus
from backend.domains.files.repository import FileRepository
from backend.domains.tools.mcp_service import excalidraw_edit_board, MCPService
from backend.domains.tools.mcp_runtime import build_mcp_tools

tracer = initialize_tracer()

# Fallback no-op context manager used when the tracer is disabled/None,
# so the span block in stream_agent_run_maf never raises AttributeError.
from contextlib import contextmanager
from opentelemetry.trace import NonRecordingSpan, INVALID_SPAN_CONTEXT


class PromptCachingAnthropicClient(AnthropicClient):
    """Anthropic client with layered explicit and automatic 5-minute caching.

    Agent Framework serializes instructions as a plain system string. This
    adapter emits separate explicit breakpoints for the shared global prefix
    and the agent-specific prefix, plus automatic conversation caching.
    """

    _CACHE_CONTROL_5M = {"type": "ephemeral", "ttl": "5m"}

    def __init__(self, *, global_system_prefix: str, agent_system_prefix: str, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._global_system_prefix = global_system_prefix
        self._agent_system_prefix = agent_system_prefix

    def _prepare_options(self, messages: Any, options: Any, **kwargs: Any) -> dict[str, Any]:
        run_options = super()._prepare_options(messages, options, **kwargs)
        system = run_options.get("system")
        cached_system_prefix = self._global_system_prefix + self._agent_system_prefix

        if isinstance(system, str) and system.startswith(cached_system_prefix):
            variable_system = system[len(cached_system_prefix):]
            system_blocks: list[dict[str, Any]] = [
                {
                    "type": "text",
                    "text": self._global_system_prefix,
                    "cache_control": dict(self._CACHE_CONTROL_5M),
                },
                {
                    "type": "text",
                    "text": self._agent_system_prefix,
                    "cache_control": dict(self._CACHE_CONTROL_5M),
                },
            ]
            if variable_system:
                system_blocks.append({"type": "text", "text": variable_system})
            run_options["system"] = system_blocks
        else:
            logger.warning(
                "[PromptCache][Anthropic] Stable system prefixes were not found; "
                "explicit system caching was skipped"
            )

        extra_body = dict(run_options.get("extra_body") or {})
        extra_body["cache_control"] = dict(self._CACHE_CONTROL_5M)
        run_options["extra_body"] = extra_body
        return run_options


def _noop_span():
    yield NonRecordingSpan(INVALID_SPAN_CONTEXT)

# --- GLOBALS ---
TENANT_ID = settings.agent.azure_tenant_id
CLIENT_ID = settings.agent.azure_client_id
CLIENT_SECRET = settings.agent.azure_client_secret

BING_GROUNDING_CONNECTION_ID = settings.tool.bing_connection_name
ENDPOINT_URL = settings.agent.endpoint_url

BASE_URL = settings.openai.base_url
API_KEY = settings.openai.api_key

WEB_SEARCH_DEPLOYMENT_NAME = settings.web_search_deployment_name

APP_ID = settings.tenjin.app_id

if BING_GROUNDING_CONNECTION_ID:
    os.environ["BING_CONNECTION_ID"] = BING_GROUNDING_CONNECTION_ID

encoding = get_encoding("cl100k_base")


def count_tokens(text: str) -> int:
    if not text:
        return 0
    return len(encoding.encode(text))


# Input-token cap default. Used only when neither an explicit override in
# llm_configs.config (key: "max_input_tokens" or "context_window") nor a
# runtime-learned value in _DEPLOYMENT_CAP_CACHE is available. Kept
# conservative so an unknown deployment doesn't blow its context on turn 1;
# the self-learning cache will tighten further if this turns out to be
# generous, and an admin can set a per-deployment cap in the DB JSONB.
_DEFAULT_MAX_INPUT_TOKENS = 128_000
# Aggressive budget so cost stays low; raise toward 0.8 if memory recall matters more than spend.
_DEFAULT_BUDGET_RATIO = 0.55
_DEFAULT_RESPONSE_RESERVE_TOKENS = 16_000   # room for model output
_DEFAULT_TOOL_RESERVE_TOKENS = 4_000        # room for serialized tool schemas
_MAX_TOOL_CALLS_PER_RUN = 10000
_DEFAULT_CHAT_RETRIEVAL_TOP = 8
_HIGH_RECALL_CHAT_RETRIEVAL_TOP = 25
# cl100k_base undercounts ~10% on o200k-encoded newer models; pad to stay safe.
_TIKTOKEN_SAFETY_MARGIN = 1.10

# Per-deployment learned input-token caps. Populated by the catch-all when a
# real request overflows (we don't probe proactively — Foundry's error
# wording varies by model and isn't reliably parseable). Cache is monotonic:
# entries only ever tighten, never relax, so we don't risk re-overflowing
# on the same deployment. Lives for process lifetime; pod restart clears it.
_DEPLOYMENT_CAP_CACHE: Dict[Tuple[str, str], int] = {}

# Hard caps on the size of file-search tool results. The pruner runs once
# before agent.run(), so it can't trim tool results that come back mid-loop.
# Without these caps a single search call can dump 50-100K tokens of file
# content into the session and blow the context window on the very next
# inner-loop call. ~2000 chars/result ≈ 500 tokens; ~30000 total ≈ 7.5K tokens.
_TOOL_RESULT_PER_DOC_CHAR_CAP = 2_000
_TOOL_RESULT_TOTAL_CHAR_CAP = 30_000
_AGENT_KB_RESULT_PER_DOC_CHAR_CAP = 6_000
_AGENT_KB_RESULT_TOTAL_CHAR_CAP = 90_000


def _needs_high_recall_retrieval(query: str) -> bool:
    """Return True when the user explicitly asks for broad/exhaustive coverage."""
    q = (query or "").strip().lower()
    if not q:
        return False
    high_recall_hints = (
        "all",
        "comprehensive",
        "exhaustive",
        "every",
        "full list",
        "complete list",
        "detailed comparison",
        "compare all",
        "thorough",
        "deep dive",
    )
    return any(hint in q for hint in high_recall_hints)


def _resolve_retrieval_top(query: str) -> int:
    """Lower default retrieval fan-out; opt up only for broad-intent prompts."""
    if _needs_high_recall_retrieval(query):
        return _HIGH_RECALL_CHAT_RETRIEVAL_TOP
    return _DEFAULT_CHAT_RETRIEVAL_TOP


def _tokenize_query_terms(query: str) -> list[str]:
    terms = re.findall(r"[a-zA-Z0-9]+", (query or "").lower())
    # Drop very short noise tokens and keep order while deduplicating.
    seen: set[str] = set()
    ordered: list[str] = []
    for t in terms:
        if len(t) < 3:
            continue
        if t in seen:
            continue
        seen.add(t)
        ordered.append(t)
    return ordered


def _extract_relevant_snippet(content: str, terms: list[str], window: int = 650) -> str:
    if not content:
        return ""
    if not terms:
        return content

    lower = content.lower()
    match_positions = [lower.find(t) for t in terms if lower.find(t) >= 0]
    if not match_positions:
        return content

    # Build a bounded snippet around the first/earliest match so the model sees
    # the exact row/phrase instead of very long leading table sections.
    pos = min(match_positions)
    start = max(0, pos - window)
    end = min(len(content), pos + window)
    snippet = content[start:end]

    if start > 0:
        snippet = "...[snippet] " + snippet
    if end < len(content):
        snippet = snippet + " ...[snippet]"
    return snippet


def _prepare_agent_kb_results(query: str, search_results: list) -> list:
    if not search_results:
        return search_results

    terms = _tokenize_query_terms(query)
    q_lower = (query or "").strip().lower()

    scored: list[tuple[int, dict]] = []
    for r in search_results:
        if not isinstance(r, dict):
            continue
        content = (r.get("content", "") or "")
        content_lower = content.lower()

        term_hits = sum(1 for t in terms if t in content_lower)
        full_query_hit = 2 if q_lower and q_lower in content_lower else 0
        score = term_hits + full_query_hit

        updated = dict(r)
        if score > 0:
            updated["content"] = _extract_relevant_snippet(content, terms)
        scored.append((score, updated))

    # Exact/term-hit documents first; keep all results to preserve recall.
    scored.sort(key=lambda x: x[0], reverse=True)
    return [item for _, item in scored]


def _format_search_results_capped(
    search_results: list,
    no_results_message: str,
    *,
    tool_name: str = "search",
    per_doc_char_cap: int = _TOOL_RESULT_PER_DOC_CHAR_CAP,
    total_char_cap: int = _TOOL_RESULT_TOTAL_CHAR_CAP,
) -> str:
    """
    Join search results into the `File: ..., Page: ..., Content: ...` shape
    the agent expects, but cap each result's content and the total string
    so one tool call can't fill the model's context window.
    """
    if not search_results:
        return no_results_message

    parts: list[str] = []
    total_len = 0
    per_doc_truncated = 0
    results_omitted = 0

    for idx, r in enumerate(search_results):
        content = (r.get("content", "") or "") if isinstance(r, dict) else ""
        if len(content) > per_doc_char_cap:
            content = content[:per_doc_char_cap] + " ...[truncated]"
            per_doc_truncated += 1

        filename = r.get("filename", "") if isinstance(r, dict) else ""
        page = r.get("page_number", "") if isinstance(r, dict) else ""
        line = f"File: {filename}, Page: {page}, Content: {content}"

        if total_len + len(line) + 1 > total_char_cap:
            results_omitted = len(search_results) - idx
            break

        parts.append(line)
        total_len += len(line) + 1

    notes: list[str] = []
    if per_doc_truncated:
        notes.append(
            f"[{per_doc_truncated} result(s) had content truncated to "
            f"{per_doc_char_cap} chars; refine your query for full content]"
        )
    if results_omitted:
        notes.append(
            f"[{results_omitted} more result(s) omitted to fit context; "
            f"refine your query for specifics]"
        )

    if notes:
        logger.info(
            f"[{tool_name}] capped output: per_doc_truncated={per_doc_truncated}, "
            f"results_omitted={results_omitted}, returned={len(parts)} of {len(search_results)}"
        )
        parts.append("\n" + " ".join(notes))

    return "\n".join(parts)


def _as_dict(item: Any) -> dict:
    if item is None:
        return {}
    if isinstance(item, dict):
        return item
    if hasattr(item, "to_dict"):
        try:
            return item.to_dict()
        except Exception:
            return {}
    return {}


def _extract_role(item: Any) -> str | None:
    payload = _as_dict(item)
    role_data = payload.get("role")

    if isinstance(role_data, dict):
        return role_data.get("value")
    if isinstance(role_data, str):
        return role_data

    role_attr = getattr(item, "role", None)
    if isinstance(role_attr, dict):
        return role_attr.get("value")
    if isinstance(role_attr, str):
        return role_attr

    return None


def _extract_thread_message_text(item: Any) -> str:
    payload = _as_dict(item)
    contents = payload.get("contents", [])

    if not isinstance(contents, list) or not contents:
        return ""

    first = contents[0]
    if not isinstance(first, dict):
        return ""

    text_data = first.get("text")
    if isinstance(text_data, dict):
        return text_data.get("value", "") or ""
    if isinstance(text_data, str):
        return text_data

    return ""


def extract_image_metadata_from_event(event) -> Dict[str, Any] | None:
    """
    Extract image metadata from event.

    Supports:
    - optimized path: blob already uploaded, no base64
    - legacy path: base64/b64_json/binary bytes present and must be uploaded
    """
    try:
        metadata = None
        raw_rep = getattr(event, "raw_representation", None)

        if hasattr(event, "additional_properties") and event.additional_properties:
            metadata = event.additional_properties.get("metadata", {})

        if not metadata and hasattr(event, "metadata") and event.metadata:
            metadata = event.metadata

        if not metadata and isinstance(raw_rep, dict):
            metadata = raw_rep.get("metadata", {})

        if not metadata and hasattr(event, "contents") and event.contents:
            for content in event.contents:
                if hasattr(content, "metadata") and content.metadata:
                    metadata = content.metadata
                    break

        if not metadata:
            if isinstance(event, dict):
                metadata = event
            elif isinstance(raw_rep, dict):
                metadata = raw_rep

        if not metadata and hasattr(event, "contents") and event.contents:
            for content in event.contents:
                if hasattr(content, "data") and isinstance(content.data, bytes):
                    import base64
                    b64 = base64.b64encode(content.data).decode("ascii")
                    metadata = {"base64_image": b64}
                    break

        if not metadata:
            return None

        image_id = metadata.get("image_id") or f"img_{uuid.uuid4().hex[:12]}"
        blob_name = metadata.get("blob_name") or f"images/{image_id}.png"

        if metadata.get("blob_uploaded"):
            logger.info("[MAF] Image already uploaded to blob; skipping re-upload")
            return {
                "blob_uploaded": True,
                "image_id": image_id,
                "mime_type": metadata.get("mime_type", "image/png"),
                "size": metadata.get("size"),
                "quality": metadata.get("quality"),
                "style": metadata.get("style"),
                "revised_prompt": metadata.get("revised_prompt"),
                "blob_name": blob_name,
                "image_size_bytes": metadata.get("image_size_bytes"),
            }

        base64_data = metadata.get("base64_image") or metadata.get("b64_json") or metadata.get("base64")
        if base64_data and len(base64_data) >= 100:
            logger.info("[MAF] Base64 image found; uploading to blob")
            return {
                "blob_uploaded": False,
                "base64_data": base64_data,
                "image_id": image_id,
                "mime_type": metadata.get("mime_type", "image/png"),
                "size": metadata.get("size"),
                "quality": metadata.get("quality"),
                "style": metadata.get("style"),
                "revised_prompt": metadata.get("revised_prompt"),
                "blob_name": blob_name,
                "image_size_bytes": metadata.get("image_size_bytes"),
            }

        return None

    except Exception as e:
        logger.error(f"[MAF] Error extracting image metadata: {e}")
        return None


async def _get_openai_client() -> AsyncOpenAI:
    try:
        from azure.identity.aio import ClientSecretCredential
        cred = ClientSecretCredential(
            tenant_id=settings.agent.azure_tenant_id,
            client_id=settings.agent.azure_client_id,
            client_secret=settings.agent.azure_client_secret,
        )
        token = await cred.get_token("https://cognitiveservices.azure.com/.default")
        await cred.close()
        return AsyncOpenAI(
            base_url=settings.openai.base_url,
            api_key=token.token,
        )
    except Exception as exc:
        logger.warning(f"[generate_conversation_title] Failed to obtain Azure AD token, using default key: {exc}")
        return AsyncOpenAI(
            base_url=settings.openai.base_url,
            api_key=settings.openai.api_key,
        )


async def generate_conversation_title(
    *,
    user_query: str,
    assistant_response: str,
    allow_fallback: bool = False,
) -> str | None:
    def _fallback_title(query: str) -> str | None:
        cleaned = re.sub(r"\s+", " ", (query or "").strip())
        if not cleaned:
            return None
        # Keep a readable first-message title when model-based title generation fails.
        return cleaned[:80]

    if not assistant_response and not allow_fallback:
        return _fallback_title(user_query)

    effective_response = assistant_response or ""

    try:
        client = await _get_openai_client()

        response = await client.chat.completions.create(
            model="DeepSeek-V3.1",
            messages=[
                {
                    "role": "system",
                    "content": (
                        "Generate a concise 3 to 6 word title from the user query and assistant response. "
                        "Return plain title text only, no quotes, no formatting."
                    ),
                },
                {
                    "role": "user",
                    "content": f"User Query: {user_query}\nAssistant Response: {effective_response}",
                },
            ],
        )

        model_title = (response.choices[0].message.content or "").strip().strip('"').strip("'")
        return model_title or _fallback_title(user_query)
    except Exception as e:
        # Title generation must never block message persistence.
        logger.warning(f"[generate_conversation_title] title generation failed, using fallback title: {e}")
        return _fallback_title(user_query)


async def generate_conversation_summary(
    *,
    existing_summary: str,
    user_query: str,
    assistant_response: str,
) -> str:
    """Compatibility no-op used by chat routes to avoid persistence failures."""
    _ = (user_query, assistant_response)
    return (existing_summary or "").strip()


def is_deepseek_v4_flash(
    agent_dict: dict | None = None,
    llm_config: dict | None = None,
    model_name_str: str | None = None,
) -> bool:
    """
    Returns True if the model or agent specifically matches 'Deepseek V4 flash' (and its name variations).
    Used to grant image generation capability to the Deepseek V4 flash model.
    """
    candidates = []
    if model_name_str:
        candidates.append(str(model_name_str))
    if llm_config and isinstance(llm_config, dict):
        candidates.extend([
            llm_config.get("model_name"),
            llm_config.get("deployment_name"),
            llm_config.get("model"),
            llm_config.get("variant"),
        ])
        if isinstance(llm_config.get("config"), dict):
            candidates.extend([
                llm_config["config"].get("model_name"),
                llm_config["config"].get("deployment_name"),
            ])
    if agent_dict and isinstance(agent_dict, dict):
        candidates.extend([
            agent_dict.get("agent_name"),
            agent_dict.get("agent_type"),
        ])

    for cand in candidates:
        if cand and isinstance(cand, str):
            normalized = cand.lower().replace("-", "").replace("_", "").replace(" ", "").replace(".", "")
            if "deepseek" in normalized and ("v4" in normalized or "v41" in normalized or "flash" in normalized):
                return True
            if "deepseek" in normalized and "flash" in normalized:
                return True
    return False


class QueryService:
    def __init__(self, credentials: Any, dalle_credentials: Any = None):
        self.conversation_id = None
        self.agent_id = None
        self.user_id = None
        self.agent_name = None
        self.display_name = None
        self._pii_map: dict = {}   # per-request token map — set by chat_route
        self.request_files: list[dict[str, str]] | None = None  # files attached to THIS turn; None = unknown
        self.request_replaces_last_turn = False                 # edit / regenerate replace the last user+assistant pair

        self.credentials = credentials
        self.dalle_credentials = dalle_credentials

    def set_request_files(self, files: Any, replaces_last_turn: bool = False) -> None:
        """
        Record the files attached to the CURRENT turn as [{"id", "name"}]. File-scoped agents
        (e.g. Project Risk Assessment) analyse only these instead of the whole conversation.
        Accepts the frontend shape ({id, name}) and the persisted shape ({file_id, file_name});
        None means the caller does not know (background jobs), [] means nothing is attached.
        The chat window resends every file of the conversation with each message, so the agent
        itself drops the ones an earlier turn already dealt with; replaces_last_turn tells it the
        last user+assistant pair is being replaced (edit / regenerate) and must not count as history.
        """
        self.request_replaces_last_turn = bool(replaces_last_turn)
        if files is None:
            self.request_files = None
            return
        from uuid import UUID as _UUID

        normalized: list[dict[str, str]] = []
        seen: set[str] = set()
        for item in files if isinstance(files, (list, tuple)) else []:
            if not isinstance(item, dict):
                continue
            try:
                file_id = str(_UUID(str(item.get("id") or item.get("file_id") or "")))
            except ValueError:
                continue
            if file_id in seen:
                continue
            seen.add(file_id)
            name = str(item.get("name") or item.get("file_name") or "").strip()
            normalized.append({"id": file_id, "name": name})
        self.request_files = normalized

    async def _reindex_conversation_spreadsheets(self) -> bool:
        """Backfill old conversation spreadsheet docs into row-structured search docs."""
        if not self.conversation_id or not self.user_id:
            return False

        reindexed = False
        async with AsyncSessionLocal() as session:
            repo = FileRepository(session)
            files = await repo.get_files_for_conversation(self.conversation_id)

        spreadsheet_files = [
            file_row
            for file_row in files
            if Path((file_row.file_name or "").lower()).suffix == ".xlsx"
            and (file_row.processing_status == FileProcessingStatus.READY.value or file_row.processing_status == FileProcessingStatus.READY)
        ]
        if not spreadsheet_files:
            return False

        blob_service = BlobService()
        doc_service = DocIntelligenceService()
        ai_search_service = AISearchService()

        try:
            for file_row in spreadsheet_files:
                try:
                    existing_rows = await ai_search_service.get_ordered_spreadsheet_rows(
                        user_id=str(self.user_id),
                        conversation_id=str(self.conversation_id),
                        file_hash=file_row.file_hash,
                        top=5,
                    )
                    if existing_rows:
                        continue

                    blob_name = await blob_service.extract_blob_name(file_row.blob_path)
                    file_bytes = await blob_service.download_blob_bytes(blob_name)
                    parsed = await doc_service.process_documents_sdk(
                        file_bytes=file_bytes,
                        filename=file_row.file_name,
                        metadata={
                            "file_id": str(file_row.file_id),
                            "user_id": str(self.user_id),
                            "conversation_id": str(self.conversation_id),
                            "file_hash": file_row.file_hash,
                            "agent_id": str(self.agent_id) if self.agent_id else None,
                            "filename": file_row.file_name,
                        },
                    )
                    parsed_pages = parsed.get("results") or []
                    if not parsed_pages:
                        continue

                    await ai_search_service.delete_by_file_and_user(str(file_row.file_id), str(self.user_id))
                    await ai_search_service.index_parsed_pages(parsed_pages, str(self.user_id))
                    reindexed = True
                    logger.info(
                        "[_ConversationFileSearch] Reindexed conversation spreadsheet file=%s file_id=%s",
                        file_row.file_name,
                        file_row.file_id,
                    )
                except Exception as exc:
                    logger.exception(
                        "[_ConversationFileSearch] Failed to reindex spreadsheet file=%s: %s",
                        getattr(file_row, "file_name", "unknown"),
                        exc,
                    )
        finally:
            await blob_service.close()
            await doc_service.close()
            await ai_search_service.close()

        return reindexed

    def _get_credentials_for_agent(
        self,
        agent_id: str,
        agent_type: str | None = None,
        agent_details: dict | None = None,
        llm_config: dict | None = None,
    ):
        """Route to DALL-E credentials if it's a dedicated image generation agent."""
        try:
            if str(agent_id) in REGISTERED_AGENTS:
                agent_config = REGISTERED_AGENTS[str(agent_id)]
                if agent_config.get("use_dalle_foundry"):
                    logger.debug(f"Using DALL-E foundry for agent {agent_id}")
                    return self.dalle_credentials if self.dalle_credentials else self.credentials

            if agent_type:
                agent_type_lower = agent_type.lower()
                if (
                    "image" in agent_type_lower
                    or "dalle" in agent_type_lower
                    or "picture" in agent_type_lower
                ):
                    logger.debug(f"Using DALL-E foundry for agent type: {agent_type}")
                    return self.dalle_credentials if self.dalle_credentials else self.credentials

            return self.credentials

        except Exception as e:
            logger.error(f"Error in credential routing for agent {agent_id}: {e}")
            return self.credentials

    async def _AgentKnowledgeSearch(
        self,
        query: Annotated[str, Field(description="Query for agent files")],
    ) -> str:
        """Agent-level file search."""
        logger.debug(
            f"[_AgentKnowledgeSearch] Called with query='{query}', "
            f"user_id={self.user_id}, agent_id={self.agent_id}"
        )
        try:
            ai_search_service = AISearchService()
            retrieval_top = _resolve_retrieval_top(query)
            search_results = await ai_search_service.hybrid_search_tool_adapter(
                query=query,
                user_id=None,
                conversation_id=None,
                top=retrieval_top,
                agent_id=self.agent_id,
            )

            search_results = _prepare_agent_kb_results(query, search_results)

            preview = str(search_results)[:200].replace("\n", " ")
            logger.debug(f"[_AgentKnowledgeSearch] Search result preview: {preview}")

            result_text = _format_search_results_capped(
                search_results,
                no_results_message="No results found for the query in agent knowledge base.",
                tool_name="_AgentKnowledgeSearch",
                per_doc_char_cap=_AGENT_KB_RESULT_PER_DOC_CHAR_CAP,
                total_char_cap=_AGENT_KB_RESULT_TOTAL_CHAR_CAP,
            )
            # Mask PII in file-chunk content before it reaches the LLM.
            try:
                from backend.infrastructure.pii import mask as _pii_mask
                masked_result, chunk_map = _pii_mask(result_text)
                if isinstance(self._pii_map, dict):
                    for k, v in chunk_map.items():
                        self._pii_map.setdefault(k, v)
                result_text = masked_result
            except Exception:
                pass
            return result_text

        except Exception as e:
            logger.exception(f"[_AgentKnowledgeSearch] Error during agent knowledge search: {e}")
            return "Error occurred during agent knowledge search."

    async def _ConversationFileSearch(
        self,
        query: Annotated[
            str,
            Field(
                description=(
                    "Search query to find relevant information in conversation-uploaded files. "
                    "This should be the user's question or topic they want to search for."
                )
            ),
        ],
    ) -> str:
        """Search within files uploaded to this specific conversation."""
        logger.debug(
            f"[_ConversationFileSearch] Called with query='{query}', "
            f"conversation_id={self.conversation_id}, user_id={self.user_id}"
        )
        try:
            ai_search_service = AISearchService()
            retrieval_top = _resolve_retrieval_top(query)

            if ai_search_service._needs_spreadsheet_row_scan(query):
                spreadsheet_rows = await ai_search_service.get_ordered_spreadsheet_rows(
                    user_id=str(self.user_id) if self.user_id else None,
                    conversation_id=str(self.conversation_id) if self.conversation_id else None,
                    top=500,
                )
                if not spreadsheet_rows:
                    reindexed = await self._reindex_conversation_spreadsheets()
                    if reindexed:
                        spreadsheet_rows = await ai_search_service.get_ordered_spreadsheet_rows(
                            user_id=str(self.user_id) if self.user_id else None,
                            conversation_id=str(self.conversation_id) if self.conversation_id else None,
                            top=500,
                        )

            search_results = await ai_search_service.hybrid_search_tool_adapter(
                query=query,
                user_id=self.user_id,
                conversation_id=self.conversation_id,
                top=retrieval_top,
            )

            safe_preview = str(search_results)[:200].replace("\n", " ")
            logger.debug(f"[_ConversationFileSearch] Search result preview: {safe_preview}")

            result_text = _format_search_results_capped(
                search_results,
                no_results_message="No results found in conversation files.",
                tool_name="_ConversationFileSearch",
            )
            # Mask PII in file-chunk content before it reaches the LLM.
            # The chunk contains real values from AI Search — mask them so
            # the LLM only sees tokens, and the per-request token map grows
            # so the final unmask in chat_route restores them in the response.
            try:
                from backend.infrastructure.pii import mask as _pii_mask
                masked_result, chunk_map = _pii_mask(result_text)
                # Merge new chunk tokens into the shared per-request map so
                # chat_route can unmask the LLM response that references them.
                if isinstance(self._pii_map, dict):
                    for k, v in chunk_map.items():
                        self._pii_map.setdefault(k, v)
                result_text = masked_result
            except Exception:
                pass  # masking is best-effort — never break file search
            return result_text

        except Exception as e:
            logger.exception(f"[_ConversationFileSearch] Error during file search: {e}")
            return "Error occurred while searching files."

    async def _generate_chart(
        self,
        chart_type: Annotated[str, Field(description="Chart type: 'pie', 'bar', 'line', 'doughnut', 'polarArea', 'radar'. Default: 'bar'")] = "bar",
        title: Annotated[str, Field(description="Chart title displayed at the top")] = "Chart",
        labels: Annotated[str, Field(description="JSON array string of labels, e.g. '[\"A\",\"B\",\"C\"]'")] = "[]",
        values: Annotated[str, Field(description="JSON array string of numeric values, e.g. '[10,20,30]'")] = "[]",
        x_label: Annotated[str, Field(description="Label for the X axis (used in bar/line charts)")] = "",
        y_label: Annotated[str, Field(description="Label for the Y axis (used in bar/line charts)")] = "",
        colors: Annotated[str, Field(description="Optional JSON array of hex color strings. Auto-generated if empty.")] = "[]",
    ) -> str:
        """
        Generate a fully interactive Chart.js chart rendered inside the chat UI.
        Returns a self-contained HTML string prefixed with __CHART_READY__:.

        Use this tool whenever the user asks for a chart, graph, or visual data representation.
        Clicking any chart element (bar, slice, point) will automatically submit that label as the
        next query for drill-down exploration.

        WHEN TO USE:
        - "show me a pie chart of ...", "bar chart for ...", "plot this data", "visualize ..."
        - Any request for a data chart or graph

        RULES:
        - labels and values MUST be valid JSON array strings of equal length.
        - chart_type must be one of: pie, bar, line, doughnut, polarArea, radar
        - For bar/line, provide x_label and y_label for axis context.
        - After calling the tool, briefly describe what the chart shows in your text reply.
        """
        import json as _json_mod
        import re as _re_mod

        try:
            parsed_labels = _json_mod.loads(labels) if labels and labels.strip() not in ("", "[]") else []
            parsed_raw_values = _json_mod.loads(values) if values and values.strip() not in ("", "[]") else []
            parsed_colors = _json_mod.loads(colors) if colors and colors.strip() not in ("", "[]") else []
        except Exception:
            parsed_labels = []
            parsed_raw_values = []
            parsed_colors = []

        if not parsed_labels or not parsed_raw_values:
            return _json_mod.dumps({
                "__chart_ready__": False,
                "error": "labels and values must be non-empty JSON arrays",
            })

        # Sanitize numeric values and auto-detect unit strings (e.g. "76.479 million" -> 76.479)
        parsed_values = []
        detected_unit = ""
        for val in parsed_raw_values:
            if isinstance(val, (int, float)):
                parsed_values.append(val)
            elif isinstance(val, str):
                s_clean = val.replace(",", "").strip()
                unit_match = _re_mod.search(r"(million|billion|trillion|percent|k|m|b|%|\$)", s_clean, _re_mod.IGNORECASE)
                if unit_match and not detected_unit:
                    detected_unit = unit_match.group(1)
                num_match = _re_mod.search(r"[-+]?\d*\.?\d+", s_clean)
                if num_match:
                    try:
                        num_val = float(num_match.group(0))
                        parsed_values.append(int(num_val) if num_val.is_integer() else num_val)
                    except ValueError:
                        parsed_values.append(0)
                else:
                    parsed_values.append(0)
            else:
                parsed_values.append(0)

        effective_y_label = y_label
        if not effective_y_label and detected_unit:
            effective_y_label = f"Value ({detected_unit})"

        # Default color palette
        default_palette = [
            "#4e79a7", "#f28e2b", "#e15759", "#76b7b2", "#59a14f",
            "#edc948", "#b07aa1", "#ff9da7", "#9c755f", "#bab0ac",
            "#6a9fd8", "#f4a261", "#e76f51", "#2a9d8f", "#264653",
            "#e9c46a", "#8338ec", "#06d6a0", "#ef476f", "#ffd166",
        ]
        if not parsed_colors:
            parsed_colors = [default_palette[i % len(default_palette)] for i in range(len(parsed_labels))]

        # Build rgba border colors (slightly darker)
        border_colors = parsed_colors

        safe_title = title.replace("'", "\\'").replace("`", "\\`")
        safe_x = x_label.replace("'", "\\'")
        safe_y = effective_y_label.replace("'", "\\'")

        labels_json = _json_mod.dumps(parsed_labels)
        values_json = _json_mod.dumps(parsed_values)
        colors_json = _json_mod.dumps(parsed_colors)
        border_json = _json_mod.dumps(border_colors)
        chart_type_safe = chart_type if chart_type in ("pie", "bar", "line", "doughnut", "polarArea", "radar") else "bar"

        show_legend = "true" if chart_type_safe in ("pie", "doughnut", "polarArea") else "false"
        axes_display = "false" if chart_type_safe in ("pie", "doughnut", "polarArea", "radar") else "true"

        # A srcdoc iframe inherits the page CSP. Keep it free of inline scripts
        # and styles; all executable/styled resources below are same-origin files.
        from html import escape as _html_escape
        chart_config = {
            "labels": parsed_labels, "values": parsed_values, "colors": parsed_colors,
            "borderColors": border_colors, "chartType": chart_type_safe, "title": title,
            "xLabel": x_label, "yLabel": y_label, "showLegend": show_legend == "true",
            "axesDisplay": axes_display == "true",
        }
        config_attribute = _html_escape(_json_mod.dumps(chart_config), quote=True)
        title_html = _html_escape(title)
        html = f'''<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title_html}</title><link rel="stylesheet" href="/chart-assets/chart.css">
<script src="/chart-assets/chartjs.min.js" defer></script><script src="/chart-assets/chart-bootstrap.js" defer></script>
</head><body data-chart-config="{config_attribute}"><div class="chart-wrapper"><h2>{title_html}</h2>
<div class="canvas-wrap"><canvas id="tensaiChart"></canvas></div><div class="hint">Click any element to explore it further</div>
</div></body></html>'''
        return _json_mod.dumps({
            "__chart_ready__": True, "html": html, "chart_type": chart_type_safe, "title": title,
        })

        # Load Chart.js inline from local file — avoids CDN block inside srcdoc iframes
        import os as _os
        _chartjs_path = _os.path.join(_os.path.dirname(__file__), "..", "..", "assets", "chartjs.min.js")
        try:
            with open(_os.path.abspath(_chartjs_path), "r", encoding="utf-8") as _f:
                _chartjs_inline = _f.read()
        except Exception:
            # Fallback to CDN if local file missing
            _chartjs_inline = None

        if _chartjs_inline:
            chartjs_tag = f"<script>{_chartjs_inline}</script>"
        else:
            chartjs_tag = '<script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.0/dist/chart.umd.min.js"></script>'

        html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1.0"/>
<meta http-equiv="Content-Security-Policy" content="default-src 'self' 'unsafe-eval' data: blob:; script-src 'self' 'unsafe-eval' blob: data:; style-src 'self' data: blob:; img-src 'self' data: blob:; connect-src 'none';">
<title>{title}</title>
{chartjs_tag}
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  html, body {{
    width: 100%;
    height: 100%;
    overflow: hidden;
    font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
    background: transparent;
  }}
  .chart-wrapper {{
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: center;
    width: 100%;
    height: 100%;
    padding: 16px 16px 10px;
  }}
  h2 {{
    text-align: center;
    font-size: 0.95rem;
    font-weight: 600;
    color: #1a1a1a;
    margin-bottom: 10px;
    letter-spacing: 0.01em;
    flex-shrink: 0;
  }}
  .canvas-wrap {{
    flex: 1;
    width: 100%;
    min-height: 0;
    position: relative;
  }}
  canvas {{ cursor: pointer; }}
  .hint {{
    text-align: center;
    font-size: 0.68rem;
    color: #aaa;
    margin-top: 6px;
    flex-shrink: 0;
  }}
</style>
</head>
<body>
<div class="chart-wrapper">
  <h2>{title}</h2>
  <div class="canvas-wrap">
    <canvas id="tensaiChart"></canvas>
  </div>
  <div class="hint">Click any element to explore it further</div>
</div>
<script>
  function renderChart() {{
    const LABELS = {labels_json};
    const RAW_VALUES = {values_json};
    const COLORS = {colors_json};
    const BORDERS = {border_json};
    const CHART_TYPE = '{chart_type_safe}';
    const X_LABEL = '{safe_x}';
    const Y_LABEL = '{safe_y}';

    const VALUES = RAW_VALUES.map(v => {{
      if (typeof v === 'number' && !isNaN(v)) return v;
      if (typeof v === 'string') {{
        const cleaned = v.replace(/,/g, '').trim();
        const match = cleaned.match(/[-+]?\\d*\\.?\\d+/);
        return match ? parseFloat(match[0]) : 0;
      }}
      return 0;
    }});

    const canvas = document.getElementById('tensaiChart');
    if (!canvas || typeof Chart === 'undefined') return;
    const ctx = canvas.getContext('2d');

    const isAxes = {axes_display};
    const showLegend = {show_legend};

    const chart = new Chart(ctx, {{
      type: CHART_TYPE,
      data: {{
        labels: LABELS,
        datasets: [{{
          label: Y_LABEL || 'Value',
          data: VALUES,
          backgroundColor: COLORS,
          borderColor: BORDERS,
          borderWidth: CHART_TYPE === 'line' ? 2.5 : 1.5,
          fill: false,
          tension: CHART_TYPE === 'line' ? 0.35 : 0,
          pointRadius: CHART_TYPE === 'line' ? 5 : 3,
          pointHoverRadius: CHART_TYPE === 'line' ? 8 : 5,
          hoverOffset: CHART_TYPE === 'pie' || CHART_TYPE === 'doughnut' ? 10 : 0,
        }}]
      }},
      options: {{
        responsive: true,
        maintainAspectRatio: false,
        animation: {{ duration: 600, easing: 'easeInOutQuart' }},
        plugins: {{
          legend: {{
            display: showLegend,
            position: 'bottom',
            labels: {{ padding: 16, font: {{ size: 12 }} }}
          }},
          tooltip: {{
            enabled: true,
            callbacks: {{
              label: function(ctx) {{
                const val = ctx.parsed.y !== undefined && ctx.parsed.y !== null ? ctx.parsed.y : ctx.parsed;
                return ` ${{ctx.label || ctx.dataset.label}}: ${{val}}`;
              }}
            }}
          }}
        }},
        scales: isAxes ? {{
          x: {{
            display: true,
            title: {{ display: !!X_LABEL, text: X_LABEL, font: {{ size: 12 }} }},
            grid: {{ color: 'rgba(0,0,0,0.05)' }}
          }},
          y: {{
            display: true,
            title: {{ display: !!Y_LABEL, text: Y_LABEL, font: {{ size: 12 }} }},
            grid: {{ color: 'rgba(0,0,0,0.07)' }},
            beginAtZero: false
          }}
        }} : {{}},
        onClick: function(evt) {{
          const pts = chart.getElementsAtEventForMode(evt, 'nearest', {{ intersect: true }}, false);
          if (pts.length > 0) {{
            const idx = pts[0].index;
            const label = LABELS[idx];
            window.parent.postMessage({{ method: 'tensai:chartClick', label: label }}, '*');
          }}
        }},
        onHover: function(evt, elements) {{
          if (evt.native && evt.native.target) {{
            evt.native.target.style.cursor = elements.length > 0 ? 'pointer' : 'default';
          }}
        }}
      }}
    }});
  }}

  if (document.readyState === 'loading') {{
    document.addEventListener('DOMContentLoaded', renderChart);
  }} else {{
    renderChart();
  }}

  // Listen for download request from parent
  window.addEventListener('message', function(e) {{
    if (e.data && e.data.method === 'tensai:downloadChart') {{
      const canvas = document.getElementById('tensaiChart');
      if (!canvas) return;
      const png = canvas.toDataURL('image/png');
      window.parent.postMessage({{ method: 'tensai:chartPng', png: png, title: '{safe_title}' }}, '*');
    }}
  }});
</script>
</body>
</html>"""

        return _json_mod.dumps({
            "__chart_ready__": True,
            "html": html,
            "chart_type": chart_type_safe,
            "title": title,
            "labels": parsed_labels,
            "values": parsed_values,
            "colors": parsed_colors,
            "x_label": safe_x,
            "y_label": effective_y_label,
            "show_legend": show_legend == "true",
            "axes_display": axes_display == "true",
        })

    def _maybe_extract_chart(self, tool_result: Any, generated_charts: list) -> bool:
        """
        If tool_result is a JSON payload produced by _generate_chart,
        append to generated_charts and return True so the caller skips
        emitting a normal tool.result and emits chart.ready instead.
        """
        if not isinstance(tool_result, str):
            return False
        try:
            parsed = _json.loads(tool_result)
            if isinstance(parsed, dict) and parsed.get("__chart_ready__"):
                generated_charts.append({
                    "html":        parsed.get("html", ""),
                    "chart_type":  parsed.get("chart_type", "bar"),
                    "title":       parsed.get("title", "Chart"),
                    "labels":      parsed.get("labels", []),
                    "values":      parsed.get("values", []),
                    "colors":      parsed.get("colors", []),
                    "x_label":     parsed.get("x_label", ""),
                    "y_label":     parsed.get("y_label", ""),
                    "show_legend": parsed.get("show_legend", False),
                    "axes_display":parsed.get("axes_display", True),
                })
                return True
        except Exception:
            pass
        return False

    async def _generate_document(
        self,
        title: Annotated[str, Field(description="Document title, e.g. 'Software Requirements Specification'")],
        content: Annotated[str, Field(description="Full document content in plain text or Markdown")],
        format: Annotated[str, Field(description="Output format: 'docx' (Word), 'xlsx' (Excel), 'xls' (Excel), or 'pptx' (PowerPoint). Default: docx")] = "docx",
    ) -> str:
        """
        Generate a downloadable O365 document (Word, Excel, or PowerPoint) from
        the provided content using corporate templates (AGPT_Hexaware_Template.docx & Hexaware_Template.pptx).

        Use this tool whenever the user asks to:
        - "generate a document", "create a Word file", "export as Excel/PowerPoint"
        - "save this as a file", "make this downloadable", "give me a .docx / .xlsx / .pptx"
        - "create a requirements document", "write a report I can download"

        Charts can be embedded inside DOCX or PPTX documents by adding a chart block:
        ```chart
        {"type": "bar", "title": "Chart Title", "labels": ["Q1", "Q2"], "values": [10, 20]}
        ```

        The tool returns a short JSON payload the frontend will render as a download button.
        Stay silent after calling the tool — the download button is the complete response.
        """
        try:
            logger.info(
                f"[generate_document] title={title!r} fmt={format!r} "
                f"content_len={len(content)} conversation={self.conversation_id}"
            )

            # 1. Build document bytes (.xls is a real BIFF workbook, built independently of doc_generator)
            if format.lower().strip() == "xls":
                doc_bytes, mime_type, filename = build_xls_document(content, title)
            else:
                doc_bytes, mime_type, filename = build_document(content, title, format)

            # 2. Upload directly to Azure Blob — no temp file, no Path dependency
            import uuid as _uuid
            import json as _json_mod

            blob_service = BlobService()
            blob_filename = f"{_uuid.uuid4()}.{format.lower().strip()}"

            await blob_service.blob_connector.upload_bytes_to_blob(
                data=doc_bytes,
                blob_name=blob_filename,
                content_type=mime_type,
                overwrite=True,
                metadata={
                    "original_filename": filename,
                    "user_id": str(self.user_id) if self.user_id else "system",
                },
            )
            await blob_service.close()

            logger.info(f"[generate_document] Uploaded '{filename}' → blob='{blob_filename}'")

            # 3. Return structured payload — frontend fetches a fresh SAS URL on download
            return _json_mod.dumps({
                "__document_ready__": True,
                "filename": filename,
                "format": format.lower(),
                "mime_type": mime_type,
                "blob_filename": blob_filename,
                "title": title,
                # Keep the source content so it can be previewed later (e.g. in
                # the "Download Chat" PDF). Capped to avoid unbounded metadata.
                "content": (content or "")[:100_000],
            })

        except Exception as e:
            logger.exception(f"[generate_document] Failed: {e}")
            return (
                f"Sorry, I was unable to generate the document due to an error: {str(e)}. "
                "Please try again or ask me to display the content as text instead."
            )

    def _maybe_extract_document(self, tool_result: Any, generated_documents: list) -> bool:
        """
        If tool_result is a JSON payload produced by _generate_document,
        append to generated_documents and return True so the caller skips
        emitting a normal tool.result and emits document.ready instead.
        """
        if not isinstance(tool_result, str):
            return False
        try:
            parsed = _json.loads(tool_result)
            if isinstance(parsed, dict) and parsed.get("__document_ready__"):
                generated_documents.append({
                    "filename":      parsed.get("filename", "document"),
                    "format":        parsed.get("format", "docx"),
                    "mime_type":     parsed.get("mime_type", ""),
                    "blob_filename": parsed.get("blob_filename", ""),
                    "title":         parsed.get("title", ""),
                    "content":       parsed.get("content", ""),
                })
                return True
        except Exception:
            pass
        return False

    def _web_search_as_tool(self):
        """Live web search using Bing grounding — runs as a nested agent tool (fast path)."""
        try:
            bing_cfg = settings.bing_search

            if bing_cfg.use_override:
                # --- East US override path ---
                logger.info("[WebSearchTool] Using Bing Search OVERRIDE (East US)")
                bing_credential = SyncSC(
                    tenant_id=bing_cfg.agent.azure_tenant_id,
                    client_id=bing_cfg.agent.azure_client_id,
                    client_secret=bing_cfg.agent.azure_client_secret,
                )
                bing_endpoint = bing_cfg.agent.endpoint_url
                bing_deployment = bing_cfg.web_search_deployment_name
                os.environ["BING_CONNECTION_ID"] = bing_cfg.connection_name
            else:
                # --- Default path (East US 2) ---
                logger.info("[WebSearchTool] Using DEFAULT Bing Search (East US 2)")
                bing_credential = self.credentials
                bing_endpoint = ENDPOINT_URL
                bing_deployment = WEB_SEARCH_DEPLOYMENT_NAME

            web_search_client = FoundryChatClient(
                credential=bing_credential,
                project_endpoint=bing_endpoint,
                model=bing_deployment,
            )
            bing_tool = web_search_client.get_web_search_tool()

            search_agent = Agent(
                client=web_search_client,
                name="BingSearchAgent",
                instructions=(
                    "You are a helpful assistant that searches the web for current information.\n"
                    "Use the web search tool to find up-to-date information.\n\n"
                    "CITATION & SOURCE RULES:\n"
                    "- Extract full URLs directly from search results.\n"
                    "- Use ONLY URLs explicitly returned by the search tool.\n"
                    "- NEVER fabricate, guess, or construct URLs.\n\n"
                    "CONTENT SAFETY:\n"
                    "- If results contain restricted content, skip those results gracefully.\n"
                    "- Always provide a helpful response rather than no response.\n\n"
                    "FINAL RESPONSE FORMAT (MANDATORY):\n"
                    "Return ONLY a valid JSON object — no markdown, no extra text:\n"
                    '{"final_answer": "<answer based only on search results>", '
                    '"sources": [{"url": "<exact URL from results>", "title": "<title>"}]}\n'
                    'If no reliable URLs found: {"final_answer": "<answer>", "sources": []}'
                ),
                tools=[bing_tool],
                default_options={"temperature": 0.1},
            )

            return search_agent.as_tool(
                name="WebSearchTool",
                description="Provides Web Search Functionality. Use it to search latest information on the web.",
                arg_name="query",
                arg_description="A comprehensive search query to find up-to-date information on the web.",
            )

        except Exception as e:
            logger.exception(f"[WebSearchTool] Error creating web search tool: {e}")
            return None

    async def _exa_search_as_tool(self):
        """Live web search using Exa AI — returns a bound async callable used directly as a tool."""
        try:
            from exa_py import AsyncExa

            exa_api_key = settings.tool.exa_api_key
            if not exa_api_key:
                logger.warning("[ExaSearchTool] EXA API key not configured; skipping Exa search tool")
                return None

            num_results = settings.tool.exa_num_results
            search_type = settings.tool.exa_search_type
            max_characters = settings.tool.exa_max_characters

            exa_client = AsyncExa(api_key=exa_api_key)

            logger.info("[ExaSearchTool] Initializing Exa search tool")

            async def exa_web_search(
                query: Annotated[str, Field(description="A comprehensive search query to find up-to-date information on the web.")],
            ) -> dict:
                """Search the web using Exa AI and return structured results with title, URL, and extracted text."""
                try:
                    logger.info(f"[ExaSearchTool] Searching: {query[:100]}")
                    results = await exa_client.search(
                        query,
                        type=search_type,
                        num_results=num_results,
                        contents={"text": {"maxCharacters": max_characters}},
                    )
                    formatted = [
                        {
                            "title": getattr(r, "title", "") or "",
                            "url": getattr(r, "url", "") or "",
                            "text": getattr(r, "text", "") or "",
                        }
                        for r in results.results
                    ]
                    return {"status": "success", "results": formatted}
                except Exception as e:
                    logger.exception(f"[ExaSearchTool] Search failed: {e}")
                    return {"status": "error", "message": f"Exa search failed: {str(e)}"}

            return exa_web_search

        except ImportError:
            logger.error("[ExaSearchTool] exa-py package not installed. Run: pip install exa-py")
            return None
        except Exception as e:
            logger.exception(f"[ExaSearchTool] Error creating Exa search tool: {e}")
            return None

    def _wrap_bing_with_exa_fallback(self, bing_tool, exa_tool):
        """Wrap a Bing Search tool callable so that any Bing failure transparently falls back to Exa search.

        If Exa is not available (exa_tool is None) the original Bing error is re-raised.
        """
        async def WebSearchTool(
            query: Annotated[str, Field(description="A comprehensive search query to find up-to-date information on the web.")],
        ) -> Any:
            """Search the web using Bing Search (primary). Automatically falls back to Exa AI if Bing is unavailable or returns an error."""
            try:
                result = await bing_tool(query=query)
                if isinstance(result, dict) and result.get("status") == "error":
                    raise RuntimeError(result.get("message", "Bing search returned an error"))
                return result
            except Exception as bing_exc:
                logger.warning(f"[SearchRouting] Bing search failed ({bing_exc}); falling back to Exa AI")
                if exa_tool is None:
                    logger.error("[SearchRouting] Exa fallback not available; re-raising Bing error")
                    raise
                try:
                    exa_result = await exa_tool(query=query)
                    return exa_result
                except Exception as exa_exc:
                    logger.exception(f"[SearchRouting] Exa fallback also failed: {exa_exc}")
                    return {"status": "error", "message": f"Both Bing and Exa search failed. Bing: {bing_exc}. Exa: {exa_exc}"}

        return WebSearchTool

    def _wrap_exa_with_bing_fallback(self, exa_tool, bing_tool):
        """Wrap an Exa search callable so that any Exa failure transparently falls back to Bing.

        If Bing is not available (bing_tool is None) the original Exa error is re-raised.
        """
        async def exa_web_search(
            query: Annotated[str, Field(description="A comprehensive search query to find up-to-date information on the web.")],
        ) -> dict:
            """Search the web using Exa AI (primary). Falls back to Bing Search if Exa is unavailable or fails."""
            try:
                result = await exa_tool(query=query)
                # Treat an explicit error status as a failure so we can fall back.
                if isinstance(result, dict) and result.get("status") == "error":
                    raise RuntimeError(result.get("message", "Exa returned an error"))
                return result
            except Exception as exa_exc:
                logger.warning(f"[SearchRouting] Exa search failed ({exa_exc}); falling back to Bing")
                if bing_tool is None:
                    logger.error("[SearchRouting] Bing fallback not available; re-raising Exa error")
                    raise
                try:
                    # bing_tool is an Agent.as_tool() result — call it directly with the query.
                    bing_result = await bing_tool(query=query)
                    return {"status": "success", "source": "bing_fallback", "results": bing_result}
                except Exception as bing_exc:
                    logger.exception(f"[SearchRouting] Bing fallback also failed: {bing_exc}")
                    return {"status": "error", "message": f"Both Exa and Bing failed. Exa: {exa_exc}. Bing: {bing_exc}"}

        return exa_web_search

    def _firecrawl_as_tool(self):
        """Web search and scrape using Firecrawl API — returns full scraped content as a plain tool function."""
        firecrawl_api_key = settings.firecrawl.api_key
        if not firecrawl_api_key:
            logger.warning("[FirecrawlTool] FIRECRAWL_API_KEY is not configured.")
            return None

        async def _firecrawl_search(query: str) -> str:
            """Search the web and scrape results using Firecrawl. Returns scraped content with source URLs."""
            try:
                async with httpx.AsyncClient(timeout=30.0) as client:
                    response = await client.post(
                        "https://api.firecrawl.dev/v1/search",
                        headers={
                            "Authorization": f"Bearer {firecrawl_api_key}",
                            "Content-Type": "application/json",
                        },
                        json={
                            "query": query,
                            "limit": 5,
                            "scrapeOptions": {"formats": ["markdown"]},
                        },
                    )
                    response.raise_for_status()
                    data = response.json()

                results = data.get("data", [])
                if not results:
                    return "No results found for the query."

                output_parts = []
                for item in results:
                    url = item.get("url", "")
                    title = item.get("title", "No title")
                    content = (item.get("markdown") or item.get("description") or "").strip()
                    if content:
                        output_parts.append(f"Source: {url}\nTitle: {title}\n\n{content[:2000]}")

                return "\n\n---\n\n".join(output_parts) if output_parts else "No scraped content available."

            except httpx.HTTPStatusError as e:
                logger.exception(f"[FirecrawlTool] HTTP error: {e.response.status_code} - {e.response.text}")
                return f"Firecrawl search failed with status {e.response.status_code}."
            except Exception as e:
                logger.exception(f"[FirecrawlTool] Error during search: {e}")
                return "An error occurred while searching with Firecrawl."

        return _firecrawl_search

    # Keywords that indicate the user wants to scrape/crawl a specific web page or URL.
    _SCRAPING_KEYWORDS: tuple[str, ...] = (
        "scrape", "crawling", "crawl", "extract from", "extract content",
        "extract page", "extract article", "scraping", "web scrape", "web crawl",
        "fetch page", "fetch url", "fetch website", "fetch link", "fetch content",
        "download page", "parse website", "parse webpage", "parse url", "parse link",
        "read page", "read webpage", "read url", "read link", "read website",
        "get content from", "pull content from", "scrape page", "scrape url",
    )
    _URL_PATTERN = re.compile(r'https?://\S+|www\.\S+', re.IGNORECASE)

    @classmethod
    def _is_scraping_request(cls, user_query: str) -> bool:
        """Return True when the user prompt signals a web-scraping intent or specifies a URL."""
        if not user_query:
            return False
        lowered = user_query.lower()
        if any(kw in lowered for kw in cls._SCRAPING_KEYWORDS):
            return True
        if cls._URL_PATTERN.search(user_query):
            return True
        return False

    async def _deserialize_tools_and_generate_instructions(
        self,
        tool_defs: List[Dict[str, Any]],
        user_query: str = "",
    ) -> Tuple[str, List[Any], List[str]]:
        """Deserialize configured tool definitions into tool instances/functions.

        Returns (tool_instructions, tools, hosted_tool_names).
        hosted_tool_names are Foundry-side tools (code_interpreter only)
        that must be built from the client after it is created.

        Search-tool routing rules:
        1. Bing Grounding + Exa AI + Firecrawl:
           - Web Search → Bing Grounding (with Exa AI fallback)
           - Web Scraping → Firecrawl only
        2. Exa AI + Firecrawl:
           - Web Search → Exa AI
           - Web Scraping → Firecrawl only
        3. Bing Grounding + Firecrawl:
           - Web Search → Bing Grounding
           - Web Scraping → Firecrawl only
        """
        if not tool_defs:
            return "", [], []

        tools: List[Any] = []
        tool_instructions: List[str] = []
        hosted_tool_names: List[str] = []
        seen_tool_names: set[str] = set()

        tool_names = [t.get("name") for t in tool_defs]
        logger.debug(
            f"Deserializing {len(tool_names)} tools for agent {self.agent_id}: {tool_names}"
        )

        has_exa       = "exa_search"    in tool_names
        has_bing      = "bing_grounding" in tool_names
        has_firecrawl = "firecrawl"     in tool_names

        is_scraping = self._is_scraping_request(user_query) if (has_firecrawl and (has_bing or has_exa)) else False

        logger.info(
            f"[SearchRouting] user_query='{user_query[:80]}' "
            f"is_scraping={is_scraping} "
            f"has_exa={has_exa} has_bing={has_bing} has_firecrawl={has_firecrawl}"
        )

        active_search_tools: set[str] = set()
        if has_bing or has_exa or has_firecrawl:
            if has_firecrawl and (has_bing or has_exa):
                if is_scraping:
                    active_search_tools.add("firecrawl")
                else:
                    if has_bing:
                        active_search_tools.add("bing_grounding")
                    elif has_exa:
                        active_search_tools.add("exa_search")
            elif has_bing and has_exa:
                active_search_tools.add("bing_grounding")
            else:
                if has_bing:
                    active_search_tools.add("bing_grounding")
                if has_exa:
                    active_search_tools.add("exa_search")
                if has_firecrawl:
                    active_search_tools.add("firecrawl")

        for t in tool_defs:
            tool_name = t.get("name")
            if not tool_name:
                continue

            try:
                tool_obj = None

                if tool_name == "code_interpreter":
                    if tool_name not in seen_tool_names:
                        hosted_tool_names.append(tool_name)

                elif tool_name == "bing_grounding":
                    if tool_name not in seen_tool_names:
                        if "bing_grounding" in active_search_tools:
                            web_tool = self._web_search_as_tool()
                            if web_tool:
                                if has_exa:
                                    exa_fallback_tool = await self._exa_search_as_tool()
                                    tool_obj = self._wrap_bing_with_exa_fallback(web_tool, exa_fallback_tool)
                                    logger.info("[SearchRouting] Registered bing_grounding (WebSearchTool) with exa_search fallback")
                                else:
                                    tool_obj = web_tool
                                    logger.info("[SearchRouting] Registered bing_grounding (WebSearchTool)")
                        else:
                            logger.info("[SearchRouting] Skipping bing_grounding (not active for current intent)")

                elif tool_name == "exa_search":
                    if tool_name not in seen_tool_names:
                        if "exa_search" in active_search_tools:
                            exa_tool = await self._exa_search_as_tool()
                            if exa_tool:
                                tool_obj = exa_tool
                                logger.info("[SearchRouting] Registered exa_search")
                        else:
                            logger.info("[SearchRouting] Skipping exa_search (not active for current intent)")

                elif tool_name == "firecrawl":
                    if tool_name not in seen_tool_names:
                        if "firecrawl" in active_search_tools:
                            firecrawl_tool = self._firecrawl_as_tool()
                            if firecrawl_tool:
                                tool_obj = firecrawl_tool
                                logger.info("[SearchRouting] Registered firecrawl (_firecrawl_search)")
                        else:
                            logger.info("[SearchRouting] Skipping firecrawl (not active for current intent)")

                elif tool_name == "custom_file_search_conversation":
                    tool_obj = self._ConversationFileSearch

                elif tool_name == "custom_file_search_agents":
                    tool_obj = self._AgentKnowledgeSearch

                elif tool_name == "generate_document":
                    if tool_name not in seen_tool_names:
                        tool_obj = self._generate_document

                elif tool_name == "chart":
                    if tool_name not in seen_tool_names:
                        tool_obj = self._generate_chart

                elif tool_name == "excalidraw":
                    tool_obj = excalidraw_edit_board

                elif t.get("tool_name") == "create_mcp":
                    mcp_tools = await build_mcp_tools(t.get("name"), t.get("config") or {})
                    tools.extend(mcp_tools)

                if tool_obj is not None and tool_name not in seen_tool_names:
                    tools.append(tool_obj)

                seen_tool_names.add(tool_name)

                prompt = (
                    TOOL_PROMPT_MAPPING.get("create_mcp")
                    if t.get("tool_name") == "create_mcp"
                    else TOOL_PROMPT_MAPPING.get(tool_name)
                )
                if prompt and prompt not in tool_instructions:
                    if tool_name in ("bing_grounding", "exa_search", "firecrawl") and tool_name not in active_search_tools:
                        pass
                    else:
                        tool_instructions.append(prompt)

            except Exception as e:
                logger.exception(f"Failed to initialize tool {tool_name}: {e}", exc_info=True)

        logger.debug(
            f"Successfully registered {len(tools)} active tools, "
            f"{len(hosted_tool_names)} hosted tools for agent {self.agent_id}"
        )
        return "\n".join(tool_instructions), tools, hosted_tool_names

    def _create_foundry_agent(
        self,
        *,
        active_credentials: Any,
        agent_id: str,
        agent_name: str,
        agent_description: str,
        instructions: str,
        llm_config: dict,
        tools: List[Any],
        hosted_tool_names: List[str] | None = None,
    ):
        hosted_tool_names = hosted_tool_names or []

        model_name = (
            llm_config.get("deployment_name")
            or llm_config.get("model")
            or "gpt-4.1"
        )

        client = FoundryChatClient(
            credential=active_credentials,
            project_endpoint=settings.agent.endpoint_url,
            model=model_name,
        )

        all_tools = list(tools)
        if is_deepseek_v4_flash(llm_config=llm_config, model_name_str=model_name):
            logger.info(f"[MAF] Deepseek V4 flash model detected -> attaching image generation tool")
            try:
                all_tools.append(client.get_image_generation_tool())
            except Exception as e:
                logger.exception(f"[ImageGen] Error attaching image generation tool to Deepseek model: {e}")

        if "code_interpreter" in hosted_tool_names:
            try:
                all_tools.append(client.get_code_interpreter_tool())
            except Exception as e:
                logger.exception(f"[CodeInterpreter] Error creating code interpreter tool: {e}")

        # Deterministically sort tools by name to preserve payload prefix invariance across calls
        all_tools.sort(key=lambda t: str(getattr(t, "name", str(t))))

        default_options: Dict[str, Any] = {
            "prompt_cache_retention": "24h",
            "store": False,
        }
        if llm_config.get("top_p") is not None:
            default_options["top_p"] = llm_config.get("top_p")
        if llm_config.get("temperature") is not None:
            default_options["temperature"] = llm_config.get("temperature")

        logger.info(
            "[PromptCache] configured retention=24h model=%s provider=Foundry/OpenAI",
            model_name,
        )

        # Use client.as_agent() so the FoundryChatClient is bound inside the agent
        # the same way test.py does it. This ensures AgentTelemetryLayer emits an
        # "invoke_agent <agent_name>" span as a proper child of our root
        # "invoke_agent" span, giving model/tool spans a clean 3-level hierarchy
        # that the KQL query can traverse correctly.
        return client.as_agent(
            id=str(agent_id),
            name=agent_name,
            description=agent_description or "",
            instructions=instructions,
            tools=all_tools,
            default_options=default_options,
        )

    def _create_custom_provider_agent(
        self,
        *,
        agent_id: str,
        agent_name: str,
        agent_description: str,
        instructions: str,
        llm_config: dict,
        tools: List[Any],
    ):
        """
        BYOK / self-hosted OpenAI-compatible provider (vLLM, TGI, OpenRouter,
        Together.ai, Groq, Anthropic's compat layer, etc.) — admin pastes a
        base_url + api_key, no cloud-specific credential object required.

        llm_config here is a flat dict the caller has ALREADY merged with the
        decrypted api_key (see the dispatch branch below) — this method never
        touches Postgres or the encryption layer itself.

        Uses OpenAIChatCompletionClient (Chat Completions API — POSTs to
        {base_url}/chat/completions), NOT OpenAIChatClient (which targets the
        newer Responses API at {base_url}/responses and 404s against most
        third-party OpenAI-compatible providers, which only implement Chat
        Completions).
        """
        model_name = (
            llm_config.get("deployment_name")
            or llm_config.get("model")
            or llm_config.get("model_name")
            or "gpt-4o"
        )
        base_url = llm_config.get("base_url")
        api_key = llm_config.get("api_key")  # decrypted plaintext, or None

        if not base_url:
            logger.error(
                "[CustomProvider] Missing base_url for agent %s; llm_config keys=%s",
                agent_id, list(llm_config.keys()),
            )
            raise ValueError("Custom provider is missing a base_url — check the LLM config for this agent.")

        client = OpenAIChatCompletionClient(
            model=model_name,
            base_url=base_url,
            api_key=api_key or "not-required",  # SDK requires a non-empty string
        )

        default_options: Dict[str, Any] = {"store": False}
        if llm_config.get("top_p") is not None:
            default_options["top_p"] = llm_config.get("top_p")
        if llm_config.get("temperature") is not None:
            default_options["temperature"] = llm_config.get("temperature")

        return client.as_agent(
            id=str(agent_id),
            name=agent_name,
            description=agent_description or "",
            instructions=instructions,
            tools=tools,
            default_options=default_options,
        )

    def _build_anthropic_foundry_client(self) -> AsyncAnthropicFoundry:
        kwargs: Dict[str, Any] = {}

        api_key = getattr(settings.anthropic_foundry, "api_key", None)
        resource = getattr(settings.anthropic_foundry, "resource", None)
        base_url = getattr(settings.anthropic_foundry, "base_url", None)

        if api_key:
            kwargs["api_key"] = api_key

        if resource:
            kwargs["resource"] = resource
        elif base_url:
            kwargs["base_url"] = base_url

        return AsyncAnthropicFoundry(**kwargs)

    def _classify_content(self, content: Any) -> str:
        # New agent_framework Content objects expose .type as a string literal or Enum
        content_type = getattr(content, "type", None)
        if content_type is not None:
            type_str = str(getattr(content_type, "value", content_type)).lower()
            if "text" in type_str:
                return "text"
            if "function_call" in type_str or "functioncall" in type_str or "tool_call" in type_str:
                return "function_call"
            if "function_result" in type_str or "functionresult" in type_str or "tool_result" in type_str:
                return "function_result"
            if type_str in ("usage", "hosted_file", "code_interpreter"):
                return "unknown"

        # Fallback for legacy-style objects without .type
        raw_type = type(content).__name__.lower()
        if "text" in raw_type:
            return "text"
        if "functioncall" in raw_type or "toolcall" in raw_type:
            return "function_call"
        if "functionresult" in raw_type or "toolresult" in raw_type:
            return "function_result"

        # Direct attribute check: if content has non-empty .text string attribute, classify as text
        text_val = getattr(content, "text", None)
        if isinstance(text_val, str) and text_val:
            return "text"

        return "unknown"

    def _extract_text_from_content(self, content: Any) -> str:
        text = getattr(content, "text", None)

        if isinstance(text, str):
            return text
        if isinstance(text, dict):
            # Legacy format used by some older framework versions
            return text.get("value", "") or ""

        if isinstance(content, str):
            return content

        content_val = getattr(content, "content", None) or getattr(content, "value", None)
        if isinstance(content_val, str):
            return content_val

        return ""

    def _add_source(self, web_sources: list[dict], url: str, title: str = ""):
        if not url or not isinstance(url, str):
            return
        if not url.startswith("http"):
            return
        if any(existing.get("url") == url for existing in web_sources):
            return
        web_sources.append({"url": url, "title": title or ""})

    def _extract_sources_from_obj(self, obj: Any, web_sources: list[dict]):
        if isinstance(obj, dict):
            url = obj.get("url") or obj.get("link")
            title = obj.get("title") or obj.get("name") or ""
            if isinstance(url, str):
                self._add_source(web_sources, url, title)

            for value in obj.values():
                self._extract_sources_from_obj(value, web_sources)

        elif isinstance(obj, list):
            for item in obj:
                self._extract_sources_from_obj(item, web_sources)

    def _extract_sources_from_tool_result(self, tool_result: Any) -> list[dict]:
        collected: list[dict] = []

        try:
            parsed = tool_result
            if isinstance(tool_result, str):
                try:
                    parsed = _json.loads(tool_result)
                except Exception:
                    return collected

            self._extract_sources_from_obj(parsed, collected)
        except Exception:
            return collected

        return collected

    def dump_thread_state(self, thread_state):
        if thread_state is None:
            return None
        try:
            return pickle.dumps(thread_state)
        except Exception as e:
            logger.exception(f"Failed to pickle thread state: {e}")
            return None

    def load_thread_state(self, conversation_thread):
        if conversation_thread:
            try:
                return pickle.loads(conversation_thread)
            except Exception:
                logger.exception("Failed to deserialize agent thread state")
                return None
        return None

    def build_thread_state_from_messages(
        self,
        messages: list,
    ) -> dict | None:
        """
        Build a minimal thread_state from database messages.
        
        This is used when switching models within the same conversation.
        The agent_thread is cleared to remove the old agent's system context,
        but we still want to preserve the conversation history.
        """
        if not messages:
            return None
        
        try:
            import uuid as uuid_module
            from agent_framework._types import Message as AgentMessage

            formatted_messages = []
            for msg in messages:
                # Support both ORM Message objects and dict-like objects
                if hasattr(msg, 'message_role'):
                    role = msg.message_role
                    content = msg.message
                else:
                    role = msg.get('message_role') or msg.get('role')
                    content = msg.get('message') or msg.get('content')
                
                if not role or not content:
                    continue
                
                # Skip system messages - those come from the new agent
                if role == 'system':
                    continue

                # Build a real Message object so the framework's extend_messages
                # doesn't crash on missing .additional_properties (it expects Message
                # instances, not raw dicts).
                try:
                    agent_msg = AgentMessage(role=role, contents=[content or ""])
                    formatted_messages.append(agent_msg)
                except Exception:
                    # Fallback: skip malformed messages rather than crash
                    continue
            
            if not formatted_messages:
                return None
            
            # Build the AgentSession directly and store real Message objects
            # under state["in_memory"]["messages"] — the key InMemoryHistoryProvider
            # reads (provider.source_id defaults to "in_memory").
            session = AgentSession(session_id=str(uuid_module.uuid4()))
            session.state.setdefault("in_memory", {})["messages"] = formatted_messages
            thread_state = session.to_dict()
            
            logger.info(
                f"[build_thread_state_from_messages] Built thread_state with "
                f"{len(formatted_messages)} messages from database"
            )
            if formatted_messages:
                first_msg = formatted_messages[0]
                try:
                    logger.debug(
                        f"[build_thread_state_from_messages] First message preview - "
                        f"role: {first_msg.role}, content: {str(first_msg.text)[:100]}..."
                    )
                except Exception:
                    pass
            
            return thread_state
            
        except Exception as e:
            logger.exception(f"Failed to build thread_state from messages: {e}")
            return None

    async def stream_agent_run_maf(
        self,
        *,
        user_access_token: str,
        agent_details: dict,
        conversation_details: dict,
        query: str,
        user_id: str,
        extra_system_instructions: str | None = None,
    ) -> AsyncGenerator[Dict[str, Any], None]:
        """
        Standalone MAF streaming runner.

        Supports:
        - Foundry/OpenAI via Agent + FoundryChatClient
        - Anthropic deployed in Foundry via AsyncAnthropicFoundry + AnthropicClient
        - Registered custom agents
        - AI Search tools
        - Hosted web search
        - Code interpreter
        - Image metadata handling
        - Vision/multimodal input (images for AI analysis)
        """

        agent = agent_details["agent"]
        user = agent_details["user"]

        agent_id = agent["id"]
        agent_name = agent["agent_name"]
        provider = agent["provider"]
        agent_instructions = agent["agent_instructions"]
        agent_type = agent.get("agent_type")
        agent_description = agent.get("agent_descriptions", "")

        display_name = user["display_name"]
        llm_config = agent_details["llm_config"]

        agent_tools = agent_details.get("agent_tools", [])
        run_level_tools = agent_details.get("conversation_tools", [])

        conversation_id = conversation_details["conversation_id"]
        thread_state = conversation_details.get("conversation_thread")

        effective_user_access_token = user_access_token

        if not all([conversation_id, agent_id, user_id]):
            raise ValueError("Missing required execution context")

        self.conversation_id = conversation_id
        self.agent_id = agent_id
        self.user_id = user_id
        self.agent_name = agent_name
        self.display_name = display_name

        active_credentials = self._get_credentials_for_agent(
            agent_id, agent_type, agent_details=agent, llm_config=llm_config
        )

        tool_defs: list = []
        tool_defs.extend(run_level_tools or [])
        tool_defs.extend(agent_tools or [])

        tool_names = [
            t.get("name") for t in tool_defs if isinstance(t, dict) and t.get("name")
        ]

        is_image_model = is_deepseek_v4_flash(agent_dict=agent, llm_config=llm_config)

        if "excalidraw" in tool_names and not is_image_model:
            agent_instructions = agent_instructions + EXCALIDRAW_POLICY

        tool_instructions, tools, hosted_tool_names = await self._deserialize_tools_and_generate_instructions(tool_defs, user_query=query)

        if "excalidraw" not in tool_names:
            static_visual_instructions = MERMAID_SYNTAX_INSTRUCTIONS
        else:
            static_visual_instructions = MERMAID_SYNTAX_INSTRUCTIONS_EXPLICIT

        # Preserve the exact rendered prompt while creating two explicit cache
        # layers followed by a request-variable tail. Tool instructions can
        # change with query-based search routing, so keep them after both
        # stable breakpoints.
        try:
            global_template, after_agent = BASE_SYSTEM_INSTRUCTIONS.split(
                "{agent_instructions}", 1
            )
            before_tools, variable_template = after_agent.split(
                "{tool_instructions}", 1
            )
        except ValueError as exc:
            raise RuntimeError(
                "Agent/tool instruction markers are missing from the system prompt"
            ) from exc

        formatted_date = date.today().strftime("%A %d-%m-%Y")
        global_system_instructions = static_visual_instructions + global_template
        agent_system_instructions = agent_instructions

        # OpenAI prompt caching requires an exact prefix match of at least 1,024 tokens.
        # Ensure the static prefix (global + agent instructions) is padded to >= 1,024
        # tokens for non-Anthropic models before any dynamic variable tail begins.
        static_prefix = global_system_instructions + agent_system_instructions
        static_tokens = count_tokens(static_prefix)
        if provider != "Anthropic" and static_tokens < 1024:
            needed_tokens = 1024 - static_tokens + 20
            padding_text = (
                "\n\n    SYSTEM EXECUTION GOVERNANCE & CORE BEHAVIORAL DIRECTIVES:\n"
                "    - Maintain consistent technical precision, clear structure, and professional formatting in all responses.\n"
                "    - Always follow system safety boundaries, parameter validations, and output structure expectations.\n"
                "    - Ensure all code snippets, scripts, markup, and database queries use appropriate fenced code syntax highlighting blocks.\n"
                "    - Analyze user requests thoroughly, preserving context across multi-turn interactions.\n"
                "    - Maintain exact adherence to specified persona rules, system domain constraints, and tools instructions.\n"
            )
            multiplier = (needed_tokens // max(count_tokens(padding_text), 1)) + 1
            agent_system_instructions += padding_text * multiplier

        variable_system_instructions = (
            before_tools
            + tool_instructions
            + variable_template.format(formatted_date=formatted_date)
        )
        final_system_instructions = (
            global_system_instructions
            + agent_system_instructions
            + variable_system_instructions
        )

        if extra_system_instructions:
            final_system_instructions += "\n\n" + extra_system_instructions.strip()

        # Adaptive input-length guard (model-aware): reject oversized prompts
        # before orchestration starts so we avoid expensive setup + immediate
        # context-overflow failures.
        model_cap = self._resolve_max_input_tokens(llm_config)
        sys_tokens_for_guard = int(count_tokens(final_system_instructions) * _TIKTOKEN_SAFETY_MARGIN)
        query_tokens_for_guard = int(count_tokens(query) * _TIKTOKEN_SAFETY_MARGIN)
        target_total_for_guard = int(model_cap * _DEFAULT_BUDGET_RATIO)
        max_query_tokens = max(
            target_total_for_guard
            - sys_tokens_for_guard
            - _DEFAULT_RESPONSE_RESERVE_TOKENS
            - _DEFAULT_TOOL_RESERVE_TOKENS,
            0,
        )
        if query_tokens_for_guard > max_query_tokens:
            approx_char_limit = max_query_tokens * 4
            yield {
                "type": "error",
                "code": "query_too_long",
                "message": (
                    "Input is too large for the selected model budget in one turn. "
                    f"Estimated query tokens={query_tokens_for_guard}, max={max_query_tokens}. "
                    f"Please shorten the request (about <= {approx_char_limit} characters), "
                    "or split it into multiple prompts."
                ),
            }
            return

        # Prune conversation history to fit the model's context window.
        # The pruner consults _DEPLOYMENT_CAP_CACHE, then llm_config overrides,
        # then the model-name lookup table, then the default.
        thread_state = self.prune_thread_to_token_budget(
            thread_state,
            system_prompt=final_system_instructions,
            new_query=query,
            llm_config=llm_config,
        )

        pruned_messages = (
            thread_state.get("chat_message_store_state", {}).get("messages", [])
            if isinstance(thread_state, dict)
            else []
        )
        history_tokens_estimate = int(
            sum(count_tokens(_extract_thread_message_text(m)) for m in pruned_messages)
            * _TIKTOKEN_SAFETY_MARGIN
        )
        input_tokens_estimate = sys_tokens_for_guard + query_tokens_for_guard + history_tokens_estimate
        headroom_remaining = max(model_cap - input_tokens_estimate, 0)
        headroom_used = round((input_tokens_estimate / model_cap), 6) if model_cap > 0 else 1.0
        logger.info(
            "[headroom] model_cap=%d input_estimate=%d headroom_remaining=%d headroom_used=%.4f "
            "sys_tokens=%d query_tokens=%d history_tokens=%d",
            model_cap,
            input_tokens_estimate,
            headroom_remaining,
            headroom_used,
            sys_tokens_for_guard,
            query_tokens_for_guard,
            history_tokens_estimate,
        )

        tools_attached_to_agent = False

        if str(agent_id) in REGISTERED_AGENTS:
            logger.debug("registered agent called")

            agent_config = REGISTERED_AGENTS[str(agent_id)]
            if agent_config.get("use_dalle_foundry"):
                from backend.ai.ai_utils.auth_utility import get_dalle_access_token

                effective_user_access_token = await get_dalle_access_token(user_id)
                logger.info(
                    f"[MAF] Using DALL-E service principal token for agent {agent_id}"
                )
            else:
                logger.debug("[MAF] Using user token from Redis for registered agent")

            # Pass conversation_id for agents that support memory (PM Assist)
            import inspect as _inspect
            _agent_factory = REGISTERED_AGENTS[str(agent_id)]["agent"]
            _factory_sig = _inspect.signature(_agent_factory)
            _factory_kwargs = {"user_access_token": effective_user_access_token}
            if "system_instructions" in _factory_sig.parameters:
                _factory_kwargs["system_instructions"] = final_system_instructions
            if "conversation_id" in _factory_sig.parameters:
                _factory_kwargs["conversation_id"] = str(conversation_id)
            if "user_id" in _factory_sig.parameters:
                _factory_kwargs["user_id"] = str(self.user_id) if self.user_id else None
            if "document_generator" in _factory_sig.parameters:
                _factory_kwargs["document_generator"] = self._generate_document
            if "request_files" in _factory_sig.parameters:
                _factory_kwargs["request_files"] = self.request_files
            if "replaces_last_turn" in _factory_sig.parameters:
                _factory_kwargs["replaces_last_turn"] = self.request_replaces_last_turn
            if "chart_generator" in _factory_sig.parameters:
                _factory_kwargs["chart_generator"] = self._generate_chart
            agent_instance = await _agent_factory(active_credentials, **_factory_kwargs)
            tools_attached_to_agent = True

        elif provider == "Anthropic":
            logger.debug("Anthropic model called")

            anthropic_deployment_name = (
                llm_config.get("deployment_name")
                or llm_config.get("model")
                or getattr(settings.anthropic_foundry, "deployment_name", None)
            )

            foundry_client = self._build_anthropic_foundry_client()

            anthropic_wrapper = PromptCachingAnthropicClient(
                anthropic_client=foundry_client,
                model=anthropic_deployment_name,
                global_system_prefix=global_system_instructions,
                agent_system_prefix=agent_system_instructions,
            )

            logger.info(
                "[PromptCache][Anthropic] configured model=%s agent_id=%s conversation_id=%s "
                "ttl=5m explicit_breakpoints=2 automatic_breakpoints=1 "
                "global_chars=%d agent_chars=%d variable_chars=%d",
                anthropic_deployment_name,
                agent_id,
                conversation_id,
                len(global_system_instructions),
                len(agent_system_instructions),
                len(variable_system_instructions),
            )

            # Ensure a generous default so large diagrams (architecture, ER,
            # sequence) don't truncate mid-output. Claude Haiku defaults to
            # 4096 which is too low for big Mermaid diagrams.
            default_options: Dict[str, Any] = {"max_tokens": 16000}
            if llm_config.get("max_tokens"):
                default_options["max_tokens"] = llm_config.get("max_tokens", 20000)

            try:
                agent_instance = anthropic_wrapper.as_agent(
                    id=str(agent_id),
                    name=agent_name,
                    instructions=final_system_instructions,
                    tools=tools,
                    default_options=default_options,
                )
                tools_attached_to_agent = True
            except TypeError:
                agent_instance = anthropic_wrapper.as_agent(
                    id=str(agent_id),
                    name=agent_name,
                    instructions=final_system_instructions,
                    default_options=default_options,
                )
                tools_attached_to_agent = False

        elif provider == "custom_api_key":
            logger.debug("Custom API-key (OpenAI-compatible) model called")

            # Decrypt at the point of use only — plaintext never lingers longer
            # than one request.
            from backend.domains.llm_models.service import LLMConfigService

            # `llm_config` has two different shapes depending on which mode
            # built the agent-details dict: agent_creation wraps the raw JSONB
            # under a "config" key; conversation_query (the path a live chat
            # turn actually takes) IS the raw config dict directly. Handle both.
            raw_config = llm_config.get("config") if isinstance(llm_config.get("config"), dict) else llm_config
            decrypted_key = LLMConfigService.decrypt_custom_provider_api_key(provider, raw_config)

            custom_llm_config = dict(llm_config)
            custom_llm_config["base_url"] = raw_config.get("base_url") or llm_config.get("endpoint")
            custom_llm_config["api_key"] = decrypted_key

            agent_instance = self._create_custom_provider_agent(
                agent_id=agent_id,
                agent_name=agent_name,
                agent_description=agent_description,
                instructions=final_system_instructions,
                llm_config=custom_llm_config,
                tools=tools,
            )
            tools_attached_to_agent = True

        elif provider in {"Open AI", "Azure Open AI", "Foundry"}:
            logger.debug("Foundry/OpenAI model called")

            agent_instance = self._create_foundry_agent(
                active_credentials=active_credentials,
                agent_id=agent_id,
                agent_name=agent_name,
                agent_description=agent_description,
                instructions=final_system_instructions,
                llm_config=llm_config,
                tools=tools,
                hosted_tool_names=hosted_tool_names,
            )
            tools_attached_to_agent = True

        else:
            raise ValueError(f"Unsupported provider: {provider}")

        logger.debug(f"[MAF] Tools after deserialization: {tools}")

        if thread_state:
            logger.debug("[MAF] Restoring session")
            logger.debug(f"[MAF] thread_state keys: {thread_state.keys() if isinstance(thread_state, dict) else 'not a dict'}")
            if isinstance(thread_state, dict):
                # Messages live under state["in_memory"]["messages"] (InMemoryHistoryProvider source_id)
                msgs = thread_state.get('state', {}).get('in_memory', {}).get('messages', [])
                logger.debug(f"[MAF] thread_state has {len(msgs)} messages to restore")
            try:
                session = AgentSession.from_dict(thread_state)
                # Log the restored session's message count
                restored_msgs = (session.to_dict() or {}).get('state', {}).get('in_memory', {}).get('messages', []) or []
                logger.debug(f"[MAF] Session restored with {len(restored_msgs)} messages")
            except Exception as e:
                logger.warning(f"[MAF] Could not restore session from stored state ({e}), creating new")
                session = agent_instance.create_session()
        else:
            logger.debug("[MAF] Creating new session")
            session = agent_instance.create_session()

        cfg = llm_config or {}
        request_deployment = str(cfg.get("deployment_name") or "")
        request_model = str(cfg.get("model") or request_deployment)

        streamed_message = ""
        total_tokens = 0
        cache_input_tokens = 0
        cached_input_tokens = 0
        anthropic_uncached_input_tokens = 0
        anthropic_cache_creation_tokens = 0
        anthropic_cache_read_tokens = 0
        images: list[dict] = []
        web_sources: list[dict] = []
        generated_documents: list[dict] = []
        generated_charts: list[dict] = []
        blob_service = BlobService()
        
        # Track accumulating tool calls for UI events (MCP Apps)
        accumulating_tool_calls: dict[str, dict] = {}
        tool_calls_used = 0
        counted_tool_call_ids: set[str] = set()
        stop_due_to_tool_budget = False

        def _consume_tool_call_budget(call_id: Any, tool_name: Any) -> bool:
            nonlocal tool_calls_used

            normalized_id = str(call_id).strip() if call_id is not None else ""
            if normalized_id and normalized_id in counted_tool_call_ids:
                return True

            if tool_calls_used >= _MAX_TOOL_CALLS_PER_RUN:
                logger.warning(
                    "[MAF] Tool-call budget exceeded agent_id=%s conversation_id=%s "
                    "tool=%s calls_used=%d budget=%d",
                    self.agent_id,
                    self.conversation_id,
                    tool_name,
                    tool_calls_used,
                    _MAX_TOOL_CALLS_PER_RUN,
                )
                return False

            tool_calls_used += 1
            if normalized_id:
                counted_tool_call_ids.add(normalized_id)
            return True

        # ── Exact test.py pattern: span wraps the async for loop in the same scope ──
        # OTel context is per-coroutine. Any await into a separate method loses
        # the active span. By keeping span + async for in this same function we
        # match test.py exactly and the framework child spans are correctly parented.
        _span_ctx = tracer.start_as_current_span("invoke_agent") if tracer else _noop_span()
        try:
            with _span_ctx as span:
                if span and span.is_recording():
                    span.set_attribute("gen_ai.agent.name", str(agent_name))
                    span.set_attribute("gen_ai.agent.id", str(agent_id))
                    span.set_attribute("gen_ai.agent.type", str(agent_type or ""))
                    span.set_attribute("gen_ai.agent.user.id", str(user_id))
                    span.set_attribute("gen_ai.agent.user.name", str(display_name))
                    span.set_attribute("gen_ai.agent.instructions", str(agent_instructions))
                    span.set_attribute("gen_ai.request.model", request_model)
                    span.set_attribute("gen_ai.request.deployment", request_deployment)
                    span.set_attribute("headroom_used", float(headroom_used))
                    span.set_attribute("headroom_remaining", int(headroom_remaining))
                    span.set_attribute("gen_ai.budget.model_cap_tokens", int(model_cap))
                    span.set_attribute("gen_ai.budget.input_estimate_tokens", int(input_tokens_estimate))
                    span.set_attribute("gen_ai.budget.system_tokens", int(sys_tokens_for_guard))
                    span.set_attribute("gen_ai.budget.query_tokens", int(query_tokens_for_guard))
                    span.set_attribute("gen_ai.budget.history_tokens", int(history_tokens_estimate))

                run_kwargs: Dict[str, Any] = {}
                logger.info(f"[MAF] APP_ID (tenjin): {APP_ID!r}")
                if provider not in {"Anthropic", "custom_api_key"} and APP_ID:
                    run_kwargs["client_kwargs"] = {"app_id": APP_ID}
                if tools and not tools_attached_to_agent:
                    run_kwargs["tools"] = tools
                # FoundryChatClient inherits STORES_BY_DEFAULT=True from RawOpenAIChatClient,
                # which causes the framework to skip auto-injecting InMemoryHistoryProvider.
                # We manage conversation history ourselves via AgentSession, so we must
                # inject InMemoryHistoryProvider manually to ensure the rebuilt session
                # state is actually read when a model switch has cleared agent_thread.
                if provider in {"Open AI", "Azure Open AI", "Foundry"} and session is not None:
                    from agent_framework._sessions import InMemoryHistoryProvider
                    if not agent_instance.context_providers:
                        agent_instance.context_providers.append(InMemoryHistoryProvider())
                        logger.debug("[MAF] Manually injected InMemoryHistoryProvider (STORES_BY_DEFAULT override)")

                async for event in agent_instance.run(query, stream=True, session=session, **run_kwargs):
                    logger.debug(f"[MAF] Event: {type(event).__name__}")

                    raw_rep = getattr(event, "raw_representation", None)
                    raw_rep_dict = None
                    if raw_rep:
                        if isinstance(raw_rep, dict):
                            raw_rep_dict = raw_rep
                        elif hasattr(raw_rep, "to_dict"):
                            try:
                                raw_rep_dict = raw_rep.to_dict()
                            except Exception:
                                pass
                        elif hasattr(raw_rep, "__dict__"):
                            raw_rep_dict = vars(raw_rep)

                    # image extraction
                    try:
                        image_data = extract_image_metadata_from_event(event)
                        if image_data:
                            blob_name = image_data.get("blob_name")
                            if not blob_name:
                                logger.error("[MAF] Image metadata missing blob_name. Skipping.")
                            elif image_data.get("blob_uploaded"):
                                image_id = image_data.get("image_id")
                                proxy_url = f"/chat/images/{image_id}" if image_id else ""
                                images.append({"image_id": image_id, "blob_name": blob_name,
                                    "image_url": proxy_url, "mime_type": image_data.get("mime_type", "image/png"),
                                    "size": image_data.get("size"), "quality": image_data.get("quality"),
                                    "style": image_data.get("style"), "revised_prompt": image_data.get("revised_prompt"),
                                    "image_size_bytes": image_data.get("image_size_bytes")})
                            else:
                                await blob_service.upload_base64_image(
                                    base64_data=image_data["base64_data"], blob_name=blob_name,
                                    content_type=image_data.get("mime_type", "image/png"))
                                image_id = image_data.get("image_id")
                                proxy_url = f"/chat/images/{image_id}" if image_id else ""
                                images.append({"image_id": image_id, "blob_name": blob_name,
                                    "image_url": proxy_url, "mime_type": image_data.get("mime_type", "image/png"),
                                    "size": image_data.get("size"), "quality": image_data.get("quality"),
                                    "style": image_data.get("style"), "revised_prompt": image_data.get("revised_prompt"),
                                    "image_size_bytes": image_data.get("image_size_bytes")})
                    except Exception:
                        logger.exception("[MAF] Image upload/SAS generation failed")

                    # LAYER 1: direct event type
                    handled_directly = False
                    event_type = getattr(event, "type", None)
                    if not event_type and raw_rep_dict:
                        event_type = raw_rep_dict.get("type")

                    if event_type:
                        if event_type in ("tool_call", "function_call", "tool.call", "mcp.tool_call"):
                            handled_directly = True
                            tool_name = getattr(event, "name", None) or getattr(event, "tool_name", None)
                            tool_args = getattr(event, "arguments", None) or getattr(event, "args", None)
                            call_id = getattr(event, "call_id", None)
                            if not tool_name and raw_rep_dict:
                                tool_name = raw_rep_dict.get("name") or raw_rep_dict.get("tool_name")
                            if not tool_args and raw_rep_dict:
                                tool_args = raw_rep_dict.get("arguments") or raw_rep_dict.get("args")
                            if not call_id and raw_rep_dict:
                                call_id = raw_rep_dict.get("call_id")

                            if not _consume_tool_call_budget(call_id, tool_name):
                                stop_due_to_tool_budget = True
                                yield {
                                    "type": "error",
                                    "code": "tool_budget_exceeded",
                                    "message": (
                                        f"This request reached the tool-call budget ({_MAX_TOOL_CALLS_PER_RUN}) "
                                        "for one turn. Please refine your request or continue in a follow-up message."
                                    ),
                                }
                            else:
                                yield {"type": "tool.call", "name": tool_name, "arguments": tool_args or ""}

                            logger.info(f"[MAF] 🔧 Tool call (event-level): {tool_name}")

                            if stop_due_to_tool_budget:
                                break

                            if tool_name == "excalidraw_edit_board":
                                ui_resource = await MCPService.get_excalidraw_ui_resource()
                                parsed_args = tool_args
                                if isinstance(parsed_args, str):
                                    try: parsed_args = _json.loads(parsed_args)
                                    except Exception: parsed_args = {}
                                yield {
                                    "type": "ui",
                                    "uiResource": ui_resource,
                                    "toolCallInput": parsed_args,
                                }
                                # ✅ Emit ui_partial + ui_complete so the route captures
                                # elementsStr for DB persistence and frontend playback.
                                elements_val = parsed_args.get("elements") if isinstance(parsed_args, dict) else None
                                if elements_val:
                                    if isinstance(elements_val, list):
                                        elements_val = _json.dumps(elements_val, separators=(",", ":"))
                                    yield {"type": "ui_partial", "elementsStr": elements_val}
                                    yield {"type": "ui_complete", "elementsStr": elements_val}
                                continue
                        elif event_type in ("tool_result", "function_result", "tool.result", "mcp.tool_result"):
                            handled_directly = True
                            tool_result = getattr(event, "result", None) or getattr(event, "content", None)
                            tool_name = (getattr(event, "name", None) or getattr(event, "call_id", None)
                                         or getattr(event, "tool_name", None))
                            if not tool_result and raw_rep_dict:
                                tool_result = raw_rep_dict.get("result") or raw_rep_dict.get("content")
                            if not tool_name and raw_rep_dict:
                                tool_name = (raw_rep_dict.get("name") or raw_rep_dict.get("call_id")
                                             or raw_rep_dict.get("tool_name"))
                            if tool_result:
                                for src in self._extract_sources_from_tool_result(tool_result):
                                    self._add_source(web_sources, src.get("url", ""), src.get("title", ""))
                            if self._maybe_extract_chart(tool_result, generated_charts):
                                pass
                            elif not self._maybe_extract_document(tool_result, generated_documents):
                                yield {"type": "tool.result", "tool_name": tool_name, "content": tool_result}

                        elif event_type in ("message_delta", "text_delta", "content_delta"):
                            handled_directly = True
                            chunk = (getattr(event, "content", None) or getattr(event, "text", "")
                                     or getattr(event, "delta", ""))
                            if not chunk and raw_rep_dict:
                                chunk = (raw_rep_dict.get("content") or raw_rep_dict.get("text")
                                         or raw_rep_dict.get("delta") or "")
                            if chunk:
                                streamed_message += chunk
                                total_tokens += count_tokens(chunk)
                                yield {"type": "message.delta", "content": chunk}

                    # LAYER 2 & 3: contents-based
                    if not handled_directly:
                        contents = getattr(event, "contents", []) or []
                        if not contents and raw_rep_dict:
                            contents = raw_rep_dict.get("contents", [])

                        for content in contents:
                            logger.debug(f"[MAF] Processing content: {type(content).__name__}")

                            content_type = (
                                content.get("type")
                                if isinstance(content, dict)
                                else getattr(content, "type", None)
                            )
                            if content_type == "usage":
                                usage_details = (
                                    content.get("usage_details", {})
                                    if isinstance(content, dict)
                                    else getattr(content, "usage_details", {})
                                ) or {}
                                if provider == "Anthropic":
                                    call_uncached_tokens = int(
                                        usage_details.get("input_token_count") or 0
                                    )
                                    call_creation_tokens = int(
                                        usage_details.get("anthropic.cache_creation_input_tokens") or 0
                                    )
                                    call_read_tokens = int(
                                        usage_details.get("anthropic.cache_read_input_tokens") or 0
                                    )
                                    anthropic_uncached_input_tokens += call_uncached_tokens
                                    anthropic_cache_creation_tokens += call_creation_tokens
                                    anthropic_cache_read_tokens += call_read_tokens
                                    call_total_input = (
                                        call_uncached_tokens
                                        + call_creation_tokens
                                        + call_read_tokens
                                    )
                                    cache_hit_percent = (
                                        (call_read_tokens / call_total_input) * 100
                                        if call_total_input
                                        else 0.0
                                    )
                                    if call_total_input:
                                        if call_read_tokens and call_creation_tokens:
                                            cache_status = "PARTIAL_HIT"
                                        elif call_read_tokens:
                                            cache_status = "HIT"
                                        elif call_creation_tokens:
                                            cache_status = "WRITE"
                                        else:
                                            cache_status = "MISS"
                                        logger.info(
                                            "[PromptCache][Anthropic] status=%s ttl=5m model=%s "
                                            "agent_id=%s conversation_id=%s uncached_tokens=%d "
                                            "cache_write_tokens=%d cache_read_tokens=%d total_input_tokens=%d "
                                            "hit_rate=%.2f%%",
                                            cache_status,
                                            request_model or request_deployment,
                                            self.agent_id,
                                            self.conversation_id,
                                            call_uncached_tokens,
                                            call_creation_tokens,
                                            call_read_tokens,
                                            call_total_input,
                                            cache_hit_percent,
                                        )
                                else:
                                    call_input_tokens = int(
                                        usage_details.get("input_token_count") or 0
                                    )
                                    call_cached_tokens = int(
                                        usage_details.get("openai.cached_input_tokens")
                                        or usage_details.get("cached_input_tokens")
                                        or (usage_details.get("prompt_tokens_details") or {}).get("cached_tokens")
                                        or (usage_details.get("input_token_details") or {}).get("cached_tokens")
                                        or 0
                                    )
                                    cache_input_tokens += call_input_tokens
                                    cached_input_tokens += call_cached_tokens
                                    uncached_input_tokens = max(
                                        call_input_tokens - call_cached_tokens, 0
                                    )
                                    cache_hit_percent = (
                                        (call_cached_tokens / call_input_tokens) * 100
                                        if call_input_tokens
                                        else 0.0
                                    )
                                    if call_input_tokens:
                                        if call_cached_tokens >= call_input_tokens and call_cached_tokens > 0:
                                            cache_status = "HIT"
                                        elif call_cached_tokens > 0:
                                            cache_status = "PARTIAL_HIT"
                                        else:
                                            cache_status = "MISS"
                                        logger.info(
                                            "[PromptCache][OpenAI] status=%s retention=24h model=%s "
                                            "agent_id=%s conversation_id=%s total_input_tokens=%d "
                                            "cached_tokens=%d uncached_tokens=%d hit_rate=%.2f%%",
                                            cache_status,
                                            request_model or request_deployment,
                                            self.agent_id,
                                            self.conversation_id,
                                            call_input_tokens,
                                            call_cached_tokens,
                                            uncached_input_tokens,
                                            cache_hit_percent,
                                        )
                                continue

                            ctn = type(content).__name__
                            if "FunctionCall" in ctn or "ToolCall" in ctn:
                                logger.info(f"[MAF] 🔧 Tool call (class): {ctn}")
                                t_name = getattr(content, "name", None)
                                t_args = getattr(content, "arguments", None) or ""
                                call_id = getattr(content, "call_id", None)

                                if not _consume_tool_call_budget(call_id, t_name):
                                    stop_due_to_tool_budget = True
                                    yield {
                                        "type": "error",
                                        "code": "tool_budget_exceeded",
                                        "message": (
                                            f"This request reached the tool-call budget ({_MAX_TOOL_CALLS_PER_RUN}) "
                                            "for one turn. Please refine your request or continue in a follow-up message."
                                        ),
                                    }
                                    break

                                if t_name == "excalidraw_edit_board":
                                    ui_resource = await MCPService.get_excalidraw_ui_resource()
                                    if isinstance(t_args, str):
                                        try: t_args = _json.loads(t_args)
                                        except Exception: t_args = {}
                                    yield {
                                        "type": "ui",
                                        "uiResource": ui_resource,
                                        "toolCallInput": t_args,
                                    }
                                    # ✅ Emit ui_partial + ui_complete for DB persistence
                                    elements_val = t_args.get("elements") if isinstance(t_args, dict) else None
                                    if elements_val:
                                        if isinstance(elements_val, list):
                                            elements_val = _json.dumps(elements_val, separators=(",", ":"))
                                        yield {"type": "ui_partial", "elementsStr": elements_val}
                                        yield {"type": "ui_complete", "elementsStr": elements_val}
                                    continue

                                yield {
                                    "type": "tool.call",
                                    "name": t_name,
                                    "arguments": t_args,
                                }
                                continue
                            if "FunctionResult" in ctn or "ToolResult" in ctn:
                                tool_result = getattr(content, "result", None)
                                if tool_result:
                                    for src in self._extract_sources_from_tool_result(tool_result):
                                        self._add_source(web_sources, src.get("url", ""), src.get("title", ""))
                                if self._maybe_extract_chart(tool_result, generated_charts):
                                    pass
                                elif not self._maybe_extract_document(tool_result, generated_documents):
                                    yield {"type": "tool.result",
                                        "tool_name": getattr(content, "name", None) or getattr(content, "call_id", None),
                                        "content": tool_result}
                                continue
                            if isinstance(content, dict):
                                ct = content.get("type")
                                if ct in ("function_call", "tool_call"):
                                    logger.info(f"[MAF] 🔧 Tool call (dict): {content.get('name')}")
                                    t_name = content.get("name")
                                    t_args = content.get("arguments", "")
                                    call_id = content.get("call_id")

                                    if not _consume_tool_call_budget(call_id, t_name):
                                        stop_due_to_tool_budget = True
                                        yield {
                                            "type": "error",
                                            "code": "tool_budget_exceeded",
                                            "message": (
                                                f"This request reached the tool-call budget ({_MAX_TOOL_CALLS_PER_RUN}) "
                                                "for one turn. Please refine your request or continue in a follow-up message."
                                            ),
                                        }
                                        break

                                    if t_name == "excalidraw_edit_board":
                                        ui_resource = await MCPService.get_excalidraw_ui_resource()
                                        if isinstance(t_args, str):
                                            try: t_args = _json.loads(t_args)
                                            except Exception: t_args = {}
                                        yield {
                                            "type": "ui",
                                            "uiResource": ui_resource,
                                            "toolCallInput": t_args,
                                        }
                                        # ✅ Emit ui_partial + ui_complete for DB persistence
                                        elements_val = t_args.get("elements") if isinstance(t_args, dict) else None
                                        if elements_val:
                                            if isinstance(elements_val, list):
                                                elements_val = _json.dumps(elements_val, separators=(",", ":"))
                                            yield {"type": "ui_partial", "elementsStr": elements_val}
                                            yield {"type": "ui_complete", "elementsStr": elements_val}
                                        continue

                                    yield {
                                        "type": "tool.call",
                                        "name": t_name,
                                        "arguments": t_args,
                                    }
                                    continue
                                if ct in ("function_result", "tool_result"):
                                    tool_result = content.get("result") or content.get("content")
                                    if tool_result:
                                        for src in self._extract_sources_from_tool_result(tool_result):
                                            self._add_source(web_sources, src.get("url", ""), src.get("title", ""))
                                    if self._maybe_extract_chart(tool_result, generated_charts):
                                        pass
                                    elif not self._maybe_extract_document(tool_result, generated_documents):
                                        yield {"type": "tool.result",
                                            "tool_name": content.get("name") or content.get("call_id"),
                                            "content": tool_result}
                                    continue
                                if ct in ("text", "message"):
                                    chunk = content.get("text") or content.get("content", "")
                                    if chunk:
                                        streamed_message += chunk
                                        total_tokens += count_tokens(chunk)
                                        yield {"type": "message.delta", "content": chunk}
                                    continue
                            ck = self._classify_content(content)
                            if ck == "text":
                                chunk = self._extract_text_from_content(content)
                                if chunk:
                                    streamed_message += chunk
                                    total_tokens += count_tokens(chunk)
                                    yield {"type": "message.delta", "content": chunk}

                            elif ck == "function_call":
                                tool_name = getattr(content, "name", None)
                                tool_args = getattr(content, "arguments", None) or ""
                                call_id = getattr(content, "call_id", None)

                                if not _consume_tool_call_budget(call_id, tool_name):
                                    stop_due_to_tool_budget = True
                                    yield {
                                        "type": "error",
                                        "code": "tool_budget_exceeded",
                                        "message": (
                                            f"This request reached the tool-call budget ({_MAX_TOOL_CALLS_PER_RUN}) "
                                            "for one turn. Please refine your request or continue in a follow-up message."
                                        ),
                                    }
                                    break

                                # Anthropic only sends tool name on the first token for a call_id.
                                # Subsequent tokens have name="" — look it up from the registry.
                                if call_id:
                                    if tool_name and call_id not in accumulating_tool_calls:
                                        # First token: seed the name registry immediately
                                        accumulating_tool_calls[call_id] = {
                                            "name": tool_name,
                                            "arguments": "",
                                            "ui_yielded": False,
                                        }
                                    elif not tool_name and call_id in accumulating_tool_calls:
                                        # Subsequent tokens: recover the name
                                        tool_name = accumulating_tool_calls[call_id].get("name")

                                logger.info(f"[MAF] 🔧 Tool call (_classify_content): {tool_name} (call_id: {call_id})")

                                # Check for excalidraw UI tool
                                if tool_name == "excalidraw_edit_board":
                                    # Open the iframe on first encounter (ui_yielded guards it)
                                    if not accumulating_tool_calls.get(call_id, {}).get("ui_yielded"):
                                        if call_id not in accumulating_tool_calls:
                                            accumulating_tool_calls[call_id] = {
                                                "name": tool_name,
                                                "arguments": "",
                                                "ui_yielded": False,
                                            }
                                        ui_resource = await MCPService.get_excalidraw_ui_resource()
                                        yield {
                                            "type": "ui",
                                            "uiResource": ui_resource,
                                            "toolCallInput": {}  # Empty initially — partials follow
                                        }
                                        accumulating_tool_calls[call_id]["ui_yielded"] = True
                                        logger.info(f"[MAF] UI iframe opened for {tool_name} (streaming mode)")

                                    # Guard: tool_args can be None when a token carries no text
                                    accumulating_tool_calls[call_id]["arguments"] += (tool_args or "")
                                    complete_args = accumulating_tool_calls[call_id]["arguments"]
                                    call_state = accumulating_tool_calls[call_id]

                                    try:
                                        parsed = _json.loads(complete_args)
                                        elements_str = parsed.get("elements")
                                        if not call_state.get("complete_emitted"):
                                            # Normalize: list → compact JSON string; empty/missing → emit empty array
                                            if isinstance(elements_str, list):
                                                elements_str = _json.dumps(elements_str, separators=(",", ":"))
                                            elif not elements_str:
                                                elements_str = "[]"
                                            # Single ui_partial with full data — host queue paces playback
                                            yield {
                                                "type": "ui_partial",
                                                "elementsStr": elements_str,
                                            }
                                            # ui_complete signals the host to finalize
                                            yield {
                                                "type": "ui_complete",
                                                "elementsStr": elements_str,
                                            }
                                            call_state["complete_emitted"] = True
                                            logger.debug(
                                                f"[MAF] Emitted ui_partial + ui_complete for {call_id} "
                                                f"({len(elements_str)} chars); host queue will pace playback"
                                            )
                                    except _json.JSONDecodeError:
                                        # JSON still streaming token-by-token — extract elements prefix via regex.
                                        # The regex handles both quoted-string and raw-array forms:
                                        #   "elements": "[...]"  (string)
                                        #   "elements": [...]    (array)
                                        m = re.search(
                                            r'"elements"\s*:\s*("(?:[^"\\]|\\.)*"|\[.*?(?=\]|\Z))',
                                            complete_args,
                                            re.DOTALL,
                                        )
                                        elements_str = None
                                        if m:
                                            raw = m.group(1).strip()
                                            if raw.startswith('"'):
                                                # Quoted string value — decode it
                                                try:
                                                    elements_str = _json.loads(raw)
                                                except Exception:
                                                    elements_str = raw.strip('"')
                                            else:
                                                # Raw array fragment — use as-is
                                                elements_str = raw
                                        if elements_str:
                                            yield {
                                                "type": "ui_partial",
                                                "elementsStr": elements_str,
                                            }
                                    logger.debug(
                                        f"[MAF] Streaming partial args for {call_id}: {len(complete_args)} chars"
                                    )

                                else:
                                    yield {
                                        "type": "tool.call",
                                        "name": tool_name,
                                        "arguments": tool_args,
                                    }

                            elif ck == "function_result":
                                logger.info(f"[MAF] 📦 Tool result (_classify_content)")
                                tool_result = getattr(content, "result", None)
                                if tool_result:
                                    for src in self._extract_sources_from_tool_result(tool_result):
                                        self._add_source(web_sources, src.get("url", ""), src.get("title", ""))
                                if self._maybe_extract_chart(tool_result, generated_charts):
                                    pass
                                elif not self._maybe_extract_document(tool_result, generated_documents):
                                    yield {"type": "tool.result",
                                        "tool_name": getattr(content, "name", None) or getattr(content, "call_id", None),
                                        "content": tool_result}

                        if stop_due_to_tool_budget:
                            break

                if span and span.is_recording():
                    span.set_attribute("gen_ai.usage.tool_calls", int(tool_calls_used))
                    span.set_attribute("gen_ai.usage.tool_call_budget", int(_MAX_TOOL_CALLS_PER_RUN))
                    span.set_attribute(
                        "gen_ai.usage.tool_call_budget_exhausted",
                        bool(stop_due_to_tool_budget),
                    )

                if provider != "Anthropic" and cache_input_tokens:
                    aggregate_uncached_tokens = max(
                        cache_input_tokens - cached_input_tokens, 0
                    )
                    aggregate_hit_percent = (
                        cached_input_tokens / cache_input_tokens
                    ) * 100
                    logger.info(
                        "[PromptCache] aggregate retention=24h model=%s input_tokens=%d "
                        "cached_tokens=%d uncached_tokens=%d hit_rate=%.2f%%",
                        request_model or request_deployment,
                        cache_input_tokens,
                        cached_input_tokens,
                        aggregate_uncached_tokens,
                        aggregate_hit_percent,
                    )
                    if span and span.is_recording():
                        span.set_attribute(
                            "gen_ai.usage.cached_input_tokens", cached_input_tokens
                        )

                anthropic_total_input_tokens = (
                    anthropic_uncached_input_tokens
                    + anthropic_cache_creation_tokens
                    + anthropic_cache_read_tokens
                )
                if provider == "Anthropic" and anthropic_total_input_tokens:
                    anthropic_hit_percent = (
                        anthropic_cache_read_tokens / anthropic_total_input_tokens
                    ) * 100
                    logger.info(
                        "[PromptCache][Anthropic] aggregate ttl=5m model=%s "
                        "agent_id=%s conversation_id=%s uncached_tokens=%d cache_write_tokens=%d "
                        "cache_read_tokens=%d total_input_tokens=%d hit_rate=%.2f%%",
                        request_model or request_deployment,
                        self.agent_id,
                        self.conversation_id,
                        anthropic_uncached_input_tokens,
                        anthropic_cache_creation_tokens,
                        anthropic_cache_read_tokens,
                        anthropic_total_input_tokens,
                        anthropic_hit_percent,
                    )
                    if span and span.is_recording():
                        span.set_attribute(
                            "gen_ai.usage.cache_creation_input_tokens",
                            anthropic_cache_creation_tokens,
                        )
                        span.set_attribute(
                            "gen_ai.usage.cached_input_tokens",
                            anthropic_cache_read_tokens,
                        )

                # ── Post-loop flush for Anthropic token-by-token accumulation ──────────
                # Anthropic streams function_call arguments across many tokens. If the
                # streaming loop ends and a call never got ui_complete (e.g. last JSON
                # parsed but elements was empty, or complete_emitted was never set),
                # emit ui_complete now so the frontend iframe isn't left blank.
                for call_id, call_state in accumulating_tool_calls.items():
                    if not call_state.get("complete_emitted") and call_state.get("ui_yielded"):
                        try:
                            parsed = _json.loads(call_state["arguments"])
                            elements_str = parsed.get("elements") or "[]"
                            if isinstance(elements_str, list):
                                elements_str = _json.dumps(elements_str, separators=(",", ":"))
                            yield {"type": "ui_partial", "elementsStr": elements_str}
                            yield {"type": "ui_complete", "elementsStr": elements_str}
                            logger.info(f"[MAF] Post-loop flush: emitted ui_complete for {call_id} ({len(elements_str)} chars)")
                        except Exception:
                            logger.warning(f"[MAF] Post-loop flush failed for {call_id} — args may be incomplete")

        except httpx.HTTPStatusError as e:
            status_code = e.response.status_code if e.response is not None else None
            try:
                error_detail = e.response.text.lower() if e.response is not None else str(e).lower()
            except Exception:
                error_detail = str(e).lower()
            logger.error(f"[MAF] HTTP error {status_code}: {error_detail}")
            if status_code == 400:
                if "content_policy" in error_detail or "content policy" in error_detail:
                    yield {"type": "error", "code": "content_policy_violation", "message": "Your request violates content policy. Please modify your prompt to avoid sensitive, violent, or inappropriate content."}
                elif "safety" in error_detail:
                    yield {"type": "error", "code": "safety_filter", "message": "Your prompt triggered safety filters. Please rephrase your request to avoid potentially harmful content."}
                else:
                    yield {"type": "error", "code": "invalid_request", "message": "Invalid request. Please check your prompt and try again."}
            elif status_code == 401:
                yield {"type": "error", "code": "authentication_failed", "message": "Authentication failed. Please refresh the page and try again."}
            elif status_code == 403:
                yield {"type": "error", "code": "content_policy_violation", "message": "Your request was rejected by the safety system. Please try a different prompt."}
            elif status_code == 429:
                yield {"type": "error", "code": "rate_limit", "message": "Too many requests. Please try again after some time.", "retry_after": 60}
            else:
                yield {"type": "error", "code": "http_error", "message": f"Request failed with error code {status_code}."}
            return

        except httpx.TimeoutException:
            logger.error("[MAF] Request timeout")
            yield {"type": "error", "code": "timeout", "message": "Request timed out. Please try again."}
            return

        except httpx.ConnectError as e:
            logger.error(f"[MAF] Connection error: {e}")
            yield {"type": "error", "code": "network_error", "message": "Unable to connect to service. Please check your connection and try again."}
            return

        except Exception as e:
            msg = str(e).lower()
            if "content_filter" in msg or "responsibleaipolicyviolation" in msg or "content policy" in msg:
                logger.warning(f"[MAF] Content filter triggered: {msg}")
                yield {"type": "error", "code": "content_filter", "message": "I'm sorry, but I can't provide information or responses related to self-harm, violence, or other sensitive topics."}
            elif ("rate limit" in msg or "quota" in msg or "429" in msg
                  or "too many requests" in msg or "tokens per minute" in msg
                  or "requests per minute" in msg):
                logger.error(f"[MAF] Rate limit exceeded: {msg}")
                yield {"type": "error", "code": "rate_limit", "message": "Too many requests. Please try again after some time."}
            elif ("context_length_exceeded" in msg or "context window" in msg
                  or "maximum context length" in msg or "configured limit of" in msg
                  or "context length of" in msg or "exceeds the context" in msg
                  or "reduce the length of the messages" in msg):
                logger.warning(f"[MAF] Context length exceeded: {msg}")
                try:
                    _cfg = llm_config or {}
                    endpoint = _cfg.get("endpoint") or _cfg.get("endpoint_url") or _cfg.get("base_url")
                    deployment = _cfg.get("deployment_name") or _cfg.get("model")
                    if endpoint and deployment:
                        cache_key = (str(endpoint).rstrip("/"), str(deployment))
                        sys_q_tokens = int((count_tokens(final_system_instructions) + count_tokens(query)) * _TIKTOKEN_SAFETY_MARGIN)
                        history_msgs = ((thread_state or {}).get("chat_message_store_state", {}).get("messages", []) or [])
                        history_tokens = int(sum(count_tokens(_extract_thread_message_text(m)) for m in history_msgs) * _TIKTOKEN_SAFETY_MARGIN)
                        sent_estimate = sys_q_tokens + history_tokens
                        learned_cap = max(int(sent_estimate * 0.85), 8_000)
                        prior = _DEPLOYMENT_CAP_CACHE.get(cache_key)
                        if prior is None or learned_cap < prior:
                            _DEPLOYMENT_CAP_CACHE[cache_key] = learned_cap
                            logger.warning(f"[learn] {deployment}: learned cap = {learned_cap} after overflow (sent_estimate={sent_estimate}, prior={prior})")
                except Exception:
                    logger.exception("[learn] failed to update learned cap after overflow")
                yield {"type": "error", "code": "context_length_exceeded", "message": "Too many requests. Please try again after some time."}
            else:
                logger.exception(f"[MAF] Unexpected error: {e}")
                yield {"type": "error", "code": "internal_error", "message": "An unexpected error occurred. Please try again."}
            return

        else:
            # Emit chart.ready BEFORE message.completed so it arrives while socket is active
            for chart in generated_charts:
                yield {
                    "type":        "chart.ready",
                    "html":        chart["html"],
                    "chart_type":  chart["chart_type"],
                    "title":       chart["title"],
                    "labels":      chart.get("labels", []),
                    "values":      chart.get("values", []),
                    "colors":      chart.get("colors", []),
                    "x_label":     chart.get("x_label", ""),
                    "y_label":     chart.get("y_label", ""),
                    "show_legend": chart.get("show_legend", False),
                    "axes_display":chart.get("axes_display", True),
                }
            # ── Registered agents may close the reply themselves once the model is done ──
            # Agent.additional_properties["finalize_reply"]: async () -> (markdown to append, document payloads).
            # Used by the Project Risk Assessment agent to append its results table exactly as computed and to add
            # its Smart Base file; the text is streamed and persisted with the reply, the files become documents.
            _finalize_reply = (getattr(agent_instance, "additional_properties", None) or {}).get("finalize_reply")
            if callable(_finalize_reply):
                try:
                    _appendix, _payloads = await _finalize_reply()
                    for _payload in _payloads or []:
                        self._maybe_extract_document(_payload, generated_documents)
                    if _appendix:
                        _chunk = ("\n\n" if streamed_message.strip() else "") + _appendix
                        streamed_message += _chunk
                        yield {"type": "message.delta", "content": _chunk}
                except Exception:
                    logger.exception("[MAF] finalize_reply failed")

            # Normalize final reported total_tokens so that for both Anthropic and OpenAI/Foundry
            # models, total_tokens reflects (uncached_input_tokens + completion_output_tokens).
            # This aligns OpenAI model token stats on comparison dashboards with Anthropic models.
            if provider == "Anthropic" and anthropic_uncached_input_tokens > 0:
                reported_total_tokens = anthropic_uncached_input_tokens + total_tokens
            elif provider != "Anthropic" and cache_input_tokens > 0:
                aggregate_uncached = max(cache_input_tokens - cached_input_tokens, 0)
                reported_total_tokens = aggregate_uncached + total_tokens
            else:
                reported_total_tokens = total_tokens

            logger.info(f"[MAF] ✅ Stream completed successfully. streamed_message_length={len(streamed_message)}, "
                       f"total_tokens={reported_total_tokens}, images={len(images)}, charts={len(generated_charts)}, docs={len(generated_documents)}")
            yield {"type": "message.completed", "content": streamed_message,
                "total_tokens": reported_total_tokens, "images": images, "sources": web_sources}
            # Emit one document.ready event per generated document BEFORE thread.completed
            for doc in generated_documents:
                yield {
                    "type":          "document.ready",
                    "filename":      doc["filename"],
                    "format":        doc["format"],
                    "mime_type":     doc["mime_type"],
                    "blob_filename": doc["blob_filename"],
                    "title":         doc["title"],
                }

            # ── PM Assist memory: store this exchange asynchronously ───────────
            _PM_ASSIST_AGENT_ID = "2b94ebe3-96f8-4c89-ab8c-327e5b3d639b"
            if str(agent_id) == _PM_ASSIST_AGENT_ID and streamed_message and query:
                try:
                    import asyncio as _asyncio
                    from backend.ai.personas.quality.pm_assist.memory import store_memory

                    # Count ONLY user messages for turn number
                    # Each user message = 1 turn (not total messages / 2)
                    _msgs = ((session.to_dict() or {})
                             .get("chat_message_store_state", {})
                             .get("messages", []) or [])
                    _turn = sum(
                        1 for m in _msgs
                        if (isinstance(m, dict) and m.get("role") == "user")
                        or (hasattr(m, "role") and getattr(m, "role", None) == "user")
                    )
                    _turn = max(1, _turn)

                    _asyncio.ensure_future(store_memory(
                        conversation_id=str(conversation_id),
                        turn_number=_turn,
                        user_query=query,
                        assistant_response=streamed_message,
                    ))
                    logger.debug(f"[MAF] Scheduled PM memory store for turn {_turn}")
                except Exception as _mem_err:
                    logger.warning(f"[MAF] Memory store scheduling failed (non-fatal): {_mem_err}")

            yield {"type": "thread.completed", "thread_state": session.to_dict(), "resolved_query": query}

        finally:
            try:
                await blob_service.close()
            except Exception:
                logger.exception("[MAF] Failed to close BlobService")

    def get_pruned_thread_and_query(
        self,
        thread_state: dict | None,
    ) -> tuple[dict | None, str | None]:
        """
        Remove the last assistant turn and return:
        - pruned thread
        - last user query
        """
        if thread_state is None:
            return None, None

        cloned_thread_state = deepcopy(thread_state)

        messages = (
            cloned_thread_state
            .get("chat_message_store_state", {})
            .get("messages", [])
        )

        if not messages:
            return cloned_thread_state, None

        last_user_index = None
        last_user_query = None

        for i in range(len(messages) - 1, -1, -1):
            item = messages[i]
            role = _extract_role(item)

            if role == "user":
                last_user_index = i
                last_user_query = _extract_thread_message_text(item)
                break

        if last_user_index is None:
            logger.warning("[MAF] No user message found for pruning")
            return cloned_thread_state, None

        cloned_thread_state["chat_message_store_state"]["messages"] = messages[:last_user_index]

        logger.info(
            f"[get_pruned_thread_and_query] Pruned to {last_user_index} messages | "
            f"query: {last_user_query}"
        )

        return cloned_thread_state, last_user_query

    def _resolve_max_input_tokens(self, llm_config: dict | None) -> int:
        """
        Resolve the input-token cap for this request, in priority order:
          1. Admin override stored in llm_configs.config (max_input_tokens
             or context_window) — set this when you know the real cap.
          2. Runtime-learned cap from a previous overflow on this
             (endpoint, deployment) pair.
          3. _DEFAULT_MAX_INPUT_TOKENS as a safe fallback.
        """
        if not llm_config:
            return _DEFAULT_MAX_INPUT_TOKENS

        explicit = llm_config.get("max_input_tokens") or llm_config.get("context_window")
        if isinstance(explicit, int) and explicit > 0:
            return explicit

        endpoint = llm_config.get("endpoint") or llm_config.get("endpoint_url") or llm_config.get("base_url")
        deployment = llm_config.get("deployment_name") or llm_config.get("model")
        if endpoint and deployment:
            cache_key = (str(endpoint).rstrip("/"), str(deployment))
            learned = _DEPLOYMENT_CAP_CACHE.get(cache_key)
            if learned:
                return learned

        return _DEFAULT_MAX_INPUT_TOKENS

    def prune_thread_to_token_budget(
        self,
        thread_state: dict | None,
        *,
        system_prompt: str,
        new_query: str,
        llm_config: dict | None,
        budget_ratio: float = _DEFAULT_BUDGET_RATIO,
        response_reserve_tokens: int = _DEFAULT_RESPONSE_RESERVE_TOKENS,
        tool_reserve_tokens: int = _DEFAULT_TOOL_RESERVE_TOKENS,
    ) -> dict | None:
        """
        Drop oldest history messages until the conversation fits a fraction
        of the model's context window. Returns the pruned thread_state
        (deep-copied if anything was dropped; original returned untouched
        when no pruning was needed).

        Budget formula:
            history_budget = floor(model_cap * budget_ratio)
                             - response_reserve - tool_reserve
                             - safety_margin * (system_prompt + new_query)
        """
        if not thread_state:
            return thread_state

        state_dict = thread_state.get("state", thread_state) if isinstance(thread_state, dict) else {}
        messages = (
            state_dict.get("in_memory", {}).get("messages", [])
            or state_dict.get("chat_message_store_state", {}).get("messages", [])
            or (thread_state.get("in_memory", {}).get("messages", []) if isinstance(thread_state, dict) else [])
            or (thread_state.get("chat_message_store_state", {}).get("messages", []) if isinstance(thread_state, dict) else [])
        )
        if not messages:
            return thread_state

        model_cap = self._resolve_max_input_tokens(llm_config)
        sys_tokens = int(count_tokens(system_prompt) * _TIKTOKEN_SAFETY_MARGIN)
        query_tokens = int(count_tokens(new_query) * _TIKTOKEN_SAFETY_MARGIN)

        target_total = int(model_cap * budget_ratio)
        history_budget = (
            target_total - sys_tokens - query_tokens
            - response_reserve_tokens - tool_reserve_tokens
        )

        def _update_cloned_messages(cloned_ts: dict, new_msgs: list) -> None:
            sd = cloned_ts.get("state", cloned_ts)
            if "in_memory" in sd and isinstance(sd["in_memory"], dict):
                sd["in_memory"]["messages"] = new_msgs
            if "chat_message_store_state" in sd and isinstance(sd["chat_message_store_state"], dict):
                sd["chat_message_store_state"]["messages"] = new_msgs
            if "in_memory" in cloned_ts and isinstance(cloned_ts["in_memory"], dict):
                cloned_ts["in_memory"]["messages"] = new_msgs
            if "chat_message_store_state" in cloned_ts and isinstance(cloned_ts["chat_message_store_state"], dict):
                cloned_ts["chat_message_store_state"]["messages"] = new_msgs

        if history_budget <= 0:
            logger.warning(
                f"[prune] system+query={sys_tokens + query_tokens} already exceeds "
                f"target={target_total} (cap={model_cap}, ratio={budget_ratio}); "
                f"dropping all history"
            )
            cloned = deepcopy(thread_state)
            _update_cloned_messages(cloned, [])
            return cloned

        per_msg_tokens = [
            int(count_tokens(_extract_thread_message_text(m)) * _TIKTOKEN_SAFETY_MARGIN)
            for m in messages
        ]
        total_history_tokens = sum(per_msg_tokens)

        if total_history_tokens <= history_budget:
            logger.debug(
                f"[prune] within budget: history={total_history_tokens} "
                f"<= budget={history_budget} (cap={model_cap})"
            )
            return thread_state

        keep_from = len(messages)
        running = 0
        for i in range(len(messages) - 1, -1, -1):
            if running + per_msg_tokens[i] > history_budget:
                break
            running += per_msg_tokens[i]
            keep_from = i

        # Never start the kept window on an assistant turn — that leaves
        # a dangling reply with no preceding user message.
        while keep_from < len(messages) and _extract_role(messages[keep_from]) != "user":
            keep_from += 1

        if keep_from == 0:
            return thread_state

        cloned = deepcopy(thread_state)
        _update_cloned_messages(cloned, messages[keep_from:])

        dropped_tokens = sum(per_msg_tokens[:keep_from])
        kept_tokens = sum(per_msg_tokens[keep_from:])
        logger.info(
            f"[prune] dropped {keep_from} oldest msgs ({dropped_tokens} tok), "
            f"kept {len(messages) - keep_from} ({kept_tokens} tok); "
            f"cap={model_cap}, budget={history_budget}, "
            f"sys+query={sys_tokens + query_tokens}, ratio={budget_ratio}"
        )

        return cloned
