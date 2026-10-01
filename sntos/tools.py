"""
Project Risk Assessment Agent — Tools
--------------------------------------
All retrieval logic here is PRIVATE to the Risk Assessment agent.

Design rules (these exist because the LLM used to be the courier for data and the
decision-maker for which files to analyse, which made results differ run to run):

  1. EVERY REQUEST STANDS ALONE. The files a request analyses are the files attached to THAT
     message (`request_files`), decided in code — never by the chat history and never by what an
     earlier message already analysed. The same files asked about again are analysed again
     (see scope.py). The agent (agent.py) does not even show earlier turns to the model.
  2. THE PROJECT PROFILING DOCUMENT ANALYSIS IS DETERMINISTIC. `risk_generate_profiling_result`
     reads the workbook itself and matches it against Risk_Modelling.xlsx (server-side) with strict
     pairwise matching — the model never passes values or tables.
  3. THE SOW DOCUMENT ANALYSIS IS VALIDATED. The model identifies SOW risks (needs reasoning) but
     `risk_generate_sow_result` checks every row (category from the Risk register list, description,
     impact, SOW clause) before it is accepted.
  4. THE RESULTS ARE PUBLISHED BY CODE, NOT BY THE MODEL. When the model has finished, `finalize_reply`
     (called by the chat service) appends one results table to the reply — Project Profiling risks
     first, then SOW risks — and creates one Smart Base file (the Risk register template). The model
     can neither alter the table nor create arbitrary documents.

Two retrieval sources:

  * Risk Modelling KB (Risk_Modelling.xlsx) — indexed at startup, scoped by agent_id
    (`risk_knowledge_search`) and read directly from disk for matching.
  * Conversation input files (Project Profiling .xlsx/.xls + SOW) — scoped by
    conversation_id AND file_id.
"""

import asyncio
import json
import re
from typing import Annotated, Awaitable, Callable, Optional
from uuid import UUID

from azure.core.credentials import AzureKeyCredential
from azure.search.documents.aio import SearchClient
from azure.search.documents.models import (
    QueryCaptionType,
    QueryType,
    VectorizedQuery,
)
from pydantic import Field

from backend.ai.personas.quality.risk_assessment import profiling as rp
from backend.ai.personas.quality.risk_assessment import risk_register as rr
from backend.ai.personas.quality.risk_assessment import scope as sc
from backend.ai.personas.quality.risk_assessment.memory import _MEMORY_TYPE, retrieve_memory
from backend.common.logger import logger
from backend.common.settings import settings
from backend.domains.files.repository import FileRepository
from backend.domains.library.repository import LibraryRepository
from backend.infrastructure.aisearch.ai_search_connector import AzureAISearchConnector, ODataFilterBuilder
from backend.infrastructure.aisearch.embeddings import generate_embedding
from backend.infrastructure.blob.blob_service import BlobService
from backend.infrastructure.database.db import AsyncSessionLocal
from backend.infrastructure.document_generator.xls_generator import register_xls_template

# ── Config ─────────────────────────────────────────────────────────────────────
_AI_CFG          = settings.ai_search
_SEMANTIC_CONFIG = "pm-semantic"   # reuse existing semantic config on the shared index

KB_FILE_PATH = rp.KB_FILE_PATH

# ── Output caps ────────────────────────────────────────────────────────────────
_TOTAL_CHAR_CAP   = 16_000      # safety cap for KB / search result output
_PER_DOC_CHAR_CAP = 2_000       # per-doc cap for search results
_SEMANTIC_TOP     = 8           # results from semantic ranker (KB)
_INPUT_TOP        = 12          # results for conversation input search
_SCAN_TOP         = 1000        # index docs fetched when enumerating / reading one file
# A 22-page SOW is ~60k characters (~15k tokens); the original 40k cap silently dropped its last third. The read
# result stays in the chat's history, so an oversized cap makes every later message in the chat expensive too.
# 100k covers a ~35-page SOW; anything longer is cut with an explicit notice (see risk_read_input_file), never silently.
_READ_CHAR_CAP    = 100_000

NO_FILES_MESSAGE = sc.NO_FILES_MESSAGE
# For the file-reading tools: a status line for the model, not text to show the user.
NO_FILES_IN_SCOPE = (
    "NO_FILES_IN_SCOPE: no Project Profiling workbook or SOW is attached to this message. If the user asks for a risk "
    f"assessment, reply with EXACTLY: {NO_FILES_MESSAGE}"
)
InputFile = sc.InputFile
required_actions_text = sc.required_actions_text
# The Smart Base file is the Risk register template (risk_register.py) with every risk of the request, not a plain table.
register_xls_template(rp.SMART_BASE_TITLE, rr.build_risk_register_from_markdown, filename=rp.SMART_BASE_FILENAME)
# How many earlier replies `risk_recall_memory` may show, and how much of each (follow-up questions only).
_RECALL_REPLIES = 6
_RECALL_REPLY_CHARS = 400

_DOC_ID_RE   = re.compile(r"-p(\d+)-c(\d+)$")
_HTML_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
_HTML_TAG     = re.compile(
    r"</?(?:table|thead|tbody|tfoot|tr|td|th|figure|figcaption|p|br|ul|ol|li|span|div|b|i|u|strong|em|sup|sub|h[1-6])\b[^>]*>",
    re.IGNORECASE,
)


# ── Helpers ────────────────────────────────────────────────────────────────────

def _sow_categories() -> tuple[str, ...]:
    """The categories column D of the Risk register accepts; () when the template cannot be read (logged)."""
    try:
        return rr.categories()
    except rr.RiskRegisterError as exc:
        logger.error(f"[RiskAssessment] Risk register template unusable: {exc}")
        return ()


def _build_agent_filter(agent_id: str, extra: Optional[str] = None) -> str:
    """OData filter scoped to this agent's KB documents only (Risk_Modelling.xlsx)."""
    base = f"agent_id/any(a: a eq '{agent_id}') and filename eq 'Risk_Modelling.xlsx'"
    return f"{base} and {extra}" if extra else base


def _build_conversation_filter(conversation_id: str) -> str:
    """
    OData filter for every file attached to THIS conversation. Excludes this agent's
    own memory documents so they never surface as inputs.
    """
    conv = ODataFilterBuilder.validate_uuid(str(conversation_id), "conversation_id")
    return f"conversation_id/any(c: c eq '{conv}') and (filetype ne '{_MEMORY_TYPE}')"


def _rrf_merge(keyword_results: list[dict], vector_results: list[dict], k: int = 60) -> list[dict]:
    """Reciprocal Rank Fusion — dedup + merge keyword and vector result lists."""
    scores: dict[str, float] = {}
    docs: dict[str, dict] = {}
    for results in (keyword_results, vector_results):
        for rank, doc in enumerate(results):
            doc_id = doc.get("id") or (str(doc.get("filename", "")) + str(doc.get("page_number", "")))
            scores[doc_id] = scores.get(doc_id, 0.0) + 1.0 / (k + rank + 1)
            docs[doc_id] = doc
    ranked = sorted(scores.items(), key=lambda x: x[1], reverse=True)
    return [docs[doc_id] for doc_id, _ in ranked]


def _clean_doc_text(text: str) -> str:
    """Drop parser markup (page header/footer comments, table tags) without losing any wording."""
    text = _HTML_COMMENT.sub(" ", text or "")
    text = re.sub(r"</t[dh]\s*>", " | ", text, flags=re.IGNORECASE)
    text = re.sub(r"</tr\s*>", "\n", text, flags=re.IGNORECASE)
    text = _HTML_TAG.sub(" ", text)
    text = re.sub(r"[ \t\f\v]+", " ", text)
    return re.sub(r"\n\s*\n+", "\n", text).strip()


def _format_results(
    results: list[dict],
    no_results_msg: str,
    per_doc_cap: int = _PER_DOC_CHAR_CAP,
    total_cap: int = _TOTAL_CHAR_CAP,
) -> str:
    """Format search results with per-doc and total character caps."""
    if not results:
        return no_results_msg
    parts: list[str] = []
    total_len = 0
    for r in results:
        content = _clean_doc_text(r.get("content", "") or "")
        if len(content) > per_doc_cap:
            content = content[:per_doc_cap] + " ...[truncated]"
        line = f"File: {r.get('filename', '')}, Page: {r.get('page_number', '')}, Content: {content}"
        if total_len + len(line) + 1 > total_cap:
            break
        parts.append(line)
        total_len += len(line) + 1
    return "\n".join(parts)


def _doc_order(doc: dict) -> tuple[int, int, str]:
    """Reading order of index docs: ids look like '<file_id>-p<page>-c<chunk>'."""
    doc_id = str(doc.get("id") or "")
    match = _DOC_ID_RE.search(doc_id)
    if match:
        return int(match.group(1)), int(match.group(2)), ""
    try:
        page = int(doc.get("page_number") or 0)
    except (TypeError, ValueError):
        page = 0
    return page, 0, doc_id


def _page_no(doc: dict) -> int:
    try:
        return int(doc.get("page_number") or 0)
    except (TypeError, ValueError):
        return 0


# ── Main tool class ────────────────────────────────────────────────────────────

class RiskAssessmentSearchTools:
    """
    Tools exclusively for the Project Risk Assessment agent.

    request_files:
        Files attached to THIS request, as [{"id": <file uuid>, "name": <filename>}]. All of them are analysed, every
        time the user asks — also when an earlier message already analysed the same files (scope.py).
        None means "unknown" (background jobs) → fall back to the whole conversation.
        [] means "the user attached nothing" → nothing is analysed.
    document_generator:
        QueryService._generate_document — reachable only through the two generator tools.
    """

    def __init__(
        self,
        agent_id: str,
        conversation_id: str = "",
        user_id: Optional[str] = None,
        request_files: Optional[list[dict]] = None,
        document_generator: Optional[Callable[..., Awaitable[str]]] = None,
    ):
        self.agent_id        = agent_id
        self.conversation_id = conversation_id
        self.user_id         = user_id
        self._request_files  = request_files
        self._document_generator = document_generator

        self._connector = AzureAISearchConnector()
        self._index     = self._connector.index_name
        self._endpoint  = _AI_CFG.endpoint
        self._api_key   = _AI_CFG.api_key

        self._scope: Optional[list[InputFile]] = None
        self._sow_read = False
        self._sow_truncation = ""   # non-empty when the SOW was longer than _READ_CHAR_CAP (told to the user in the summary)
        self._generated: set[str] = set()                     # analyses that completed in this message
        self._results: dict[str, list[rp.ResultRow]] = {}      # role → its rows for the results table
        self._locks = {rp.ROLE_PROFILING: asyncio.Lock(), rp.ROLE_SOW: asyncio.Lock()}
        self._finalized = False

    def _get_search_client(self) -> SearchClient:
        return SearchClient(
            endpoint=self._endpoint,
            index_name=self._index,
            credential=AzureKeyCredential(self._api_key),
        )

    # ── KB semantic search (primary path) ─────────────────────────────────────

    async def _semantic_search(
        self, query: str, top: int, filter_expr: str,
    ) -> list[dict]:
        """Azure AI Search semantic ranker with extractive captions."""
        client = self._get_search_client()
        try:
            embedding = await generate_embedding(query)
            vector_query = VectorizedQuery(
                vector=embedding,
                k_nearest_neighbors=top,
                fields="embedding",
            )
            results = await client.search(
                search_text=query,
                query_type=QueryType.SEMANTIC,
                semantic_configuration_name=_SEMANTIC_CONFIG,
                query_caption=QueryCaptionType.EXTRACTIVE,
                vector_queries=[vector_query],
                top=top,
                filter=filter_expr,
            )
            docs = []
            async for doc in results:
                captions = doc.get("@search.captions") or []
                caption_text = captions[0].text if captions else ""
                docs.append({
                    "filename":       doc.get("filename", ""),
                    "page_number":    doc.get("page_number", ""),
                    "reranker_score": doc.get("@search.reranker_score", 0),
                    # Full chunk content preferred for the KB so risk descriptions
                    # copy verbatim; caption is a fallback only.
                    "content":        (doc.get("content", "") or "") or caption_text,
                    "caption":        caption_text,
                })
            return docs
        except Exception as e:
            logger.warning(f"[RiskAssessment] Semantic search failed, falling back to hybrid RRF: {e}")
            return []
        finally:
            await client.close()

    # ── Hybrid RRF fallback ────────────────────────────────────────────────────

    async def _keyword(self, query: str, top: int, filter_expr: str) -> list[dict]:
        try:
            return await self._connector.search(
                self._index, query=query, top=top, filter_expr=filter_expr
            )
        except Exception as e:
            logger.exception(f"[RiskAssessment] Keyword search failed: {e}")
            return []

    async def _vector(self, embedding: list[float], top: int, filter_expr: str) -> list[dict]:
        try:
            return await self._connector.vector_search(
                self._index, embedding=embedding, top=top, filter_expr=filter_expr
            )
        except Exception as e:
            logger.exception(f"[RiskAssessment] Vector search failed: {e}")
            return []

    async def _hybrid_rrf_fallback(self, query: str, top: int, filter_expr: str) -> list[dict]:
        embedding = await generate_embedding(query)
        kw = await self._keyword(query, top=top, filter_expr=filter_expr)
        vr = await self._vector(embedding, top=top, filter_expr=filter_expr)
        return _rrf_merge(kw, vr)[:top]

    async def _search(self, query: str, top: int, filter_expr: str) -> tuple[list[dict], bool]:
        """Returns (results, used_semantic). Tries semantic first, falls back to RRF."""
        results = await self._semantic_search(query, top=top, filter_expr=filter_expr)
        if results:
            return results, True
        results = await self._hybrid_rrf_fallback(query, top=top, filter_expr=filter_expr)
        return results, False

    # ── File scope (what may be analysed in THIS request) ─────────────────────

    async def _lookup_file_name(self, file_id: str) -> str:
        try:
            async with AsyncSessionLocal() as session:
                row = await FileRepository(session).get_file_by_id(UUID(file_id))
                if row is None:
                    row = await LibraryRepository(session).get_by_id(UUID(file_id))
                return (getattr(row, "file_name", "") or "").strip()
        except Exception as exc:
            logger.warning(f"[RiskAssessment] file name lookup failed for {file_id}: {exc}")
            return ""

    async def _resolve_request_files(self) -> list[InputFile]:
        files: list[InputFile] = []
        seen: set[str] = set()
        for item in self._request_files or []:
            if not isinstance(item, dict):
                continue
            file_id = sc.normalize_id(item.get("id") or item.get("file_id"))
            if not file_id or file_id in seen:
                continue
            seen.add(file_id)
            name = str(item.get("name") or item.get("file_name") or "").strip()
            if not name or name.casefold() == "unnamed":
                name = await self._lookup_file_name(file_id)
            files.append(InputFile(file_id, name, rp.classify_filename(name)))
        return files

    async def _list_conversation_files(self) -> list[InputFile]:
        """
        Every file of this conversation that still exists — used only when the attachment list of the message is unknown.
        Read from the database and sorted by name, so the choice of "the" file of a kind is repeatable.
        """
        conversation = UUID(self.conversation_id)
        found: dict[str, str] = {}
        async with AsyncSessionLocal() as session:
            for row in await FileRepository(session).get_files_for_conversation(conversation):
                found[str(row.file_id).lower()] = row.file_name or ""
            for row in await LibraryRepository(session).get_attached_files_for_conversation(conversation):
                found.setdefault(str(row.file_id).lower(), row.file_name or "")
        ordered = sorted(found, key=lambda file_id: (found[file_id].casefold(), file_id))
        return [InputFile(file_id, found[file_id], rp.classify_filename(found[file_id])) for file_id in ordered]

    async def resolve_scope(self) -> list[InputFile]:
        """
        Files this request analyses: the ones attached to the message, in the order the chat window sent them (the most
        recent last). Cached for the request. Nothing is left out because an earlier message analysed it.
        """
        if self._scope is not None:
            return self._scope

        if self._request_files is None:
            # Not a chat message (no attachment list): the whole conversation is all there is to go on.
            try:
                files = await self._list_conversation_files()
            except Exception as exc:
                logger.warning(f"[RiskAssessment] could not list conversation files: {exc}")
                files = []
        else:
            files = await self._resolve_request_files()

        self._scope = files
        logger.info(
            "[RiskAssessment] scope resolved: attached=%s profiling=%s sow=%s",
            "unknown" if self._request_files is None else len(self._request_files),
            [f.name for f in files if f.role == rp.ROLE_PROFILING],
            [f.name for f in files if f.role == rp.ROLE_SOW],
        )
        return files

    @staticmethod
    def _pick(files: list[InputFile], role: str) -> Optional[InputFile]:
        candidates = [f for f in files if f.role == role]
        return candidates[-1] if candidates else None

    def _scope_filter(self, files: list[InputFile]) -> str:
        conv = ODataFilterBuilder.validate_uuid(str(self.conversation_id), "conversation_id")
        ids = " or ".join(
            f"file_id/any(f: f eq '{ODataFilterBuilder.validate_uuid(f.file_id, 'file_id')}')" for f in files
        )
        return f"conversation_id/any(c: c eq '{conv}') and ({ids})"

    def request_context_block(self) -> str:
        """Appended to the system prompt for every request (see agent.py)."""
        header = (
            "## THIS REQUEST'S FILES (generated by the system for the current message — authoritative)\n"
            "Every message is an independent request. The files listed here are the ones attached to THIS message: "
            "analyse them every time the user asks, even if the same files were analysed earlier in this chat. "
            "Earlier messages and earlier results never change this list."
        )
        if self._request_files is None or self._scope is None:
            return (
                f"{header}\nThe attachment list for this message was not supplied: call `risk_list_input_files` "
                "first (no arguments) and follow its REQUIRED ACTIONS."
            )
        profiling = self._pick(self._scope, rp.ROLE_PROFILING)
        sow = self._pick(self._scope, rp.ROLE_SOW)
        ignored = [f.name or f.file_id for f in self._scope if f.role == rp.ROLE_OTHER]
        lines = [
            header,
            f"- Project Profiling workbook: {profiling.name if profiling else 'NOT attached'}",
            f"- SOW document: {sow.name if sow else 'NOT attached'}",
        ]
        for label, role, chosen in (
            ("Project Profiling workbooks", rp.ROLE_PROFILING, profiling),
            ("SOW documents", rp.ROLE_SOW, sow),
        ):
            count = sum(1 for f in self._scope if f.role == role)
            if count > 1 and chosen:
                lines.append(
                    f"- Note: {count} {label} are attached; only the most recent one ({chosen.name}) is analysed. Say so "
                    "in your reply and tell the user to remove the other attachments to analyse a different one."
                )
        if ignored:
            lines.append(f"- Other attached files (ignored, unrelated names): {', '.join(ignored)}")
        lines.append(
            "REQUIRED ACTIONS FOR THIS MESSAGE (they apply when the user asks for a risk assessment or analysis — the "
            "normal reason to attach these files; for a plain greeting reply with the greeting only and call no tools):"
        )
        lines.append(sc.required_actions_text(bool(profiling), bool(sow), _sow_categories() if sow else ()))
        return "\n".join(lines)

    # ── Direct file access (the Project Profiling document analysis reads the workbook itself) ──

    async def _download_file(self, file_id: str) -> tuple[bytes, str]:
        """Bytes of an attached file from blob storage, after an ownership check."""
        async with AsyncSessionLocal() as session:
            row = await FileRepository(session).get_file_by_id(UUID(file_id))
            if row is not None and str(row.conversation_id) != str(self.conversation_id):
                row = None
            if row is None:
                row = await LibraryRepository(session).get_by_id(UUID(file_id))
                if row is not None and (not self.user_id or str(row.user_id) != str(self.user_id)):
                    row = None
        if row is None:
            raise FileNotFoundError(f"file {file_id} is not available in this conversation")

        blob_service = BlobService()
        try:
            blob_name = await blob_service.extract_blob_name(row.blob_path)
            return await blob_service.download_blob_bytes(blob_name), row.file_name
        finally:
            await blob_service.close()

    async def _fetch_docs(self, file: InputFile, select: str) -> list[dict]:
        """Index docs of one file. Upload indexing is asynchronous, so retry briefly before giving up."""
        flt = self._scope_filter([file])
        rows: list[dict] = []
        for attempt in range(3):
            rows = await self._connector.search(
                self._index, query="*", top=_SCAN_TOP, filter_expr=flt, select=select
            )
            if rows:
                break
            if attempt < 2:
                await asyncio.sleep(1.0)
        return sorted(rows or [], key=_doc_order)

    def _record(self, role: str, rows: list[rp.ResultRow]) -> None:
        """Keep an analysis' rows for the results table and the Smart Base file published after the reply."""
        self._results[role] = rows
        self._generated.add(role)

    # ── Tool 1: which files are in scope for this request ─────────────────────

    async def risk_list_input_files(self) -> str:
        """
        List the Project Profiling workbook and SOW document attached to THIS request, and the actions required for
        them. Normally the same information is already in the 'THIS REQUEST'S FILES' section of the instructions; call
        this only when that section says the attachment list was not supplied.
        """
        logger.info(f"[RiskAssessment] risk_list_input_files conv={self.conversation_id}")
        if not self.conversation_id:
            return NO_FILES_MESSAGE
        try:
            files = await self.resolve_scope()
            profiling = self._pick(files, rp.ROLE_PROFILING)
            sow = self._pick(files, rp.ROLE_SOW)
            if not profiling and not sow:
                return NO_FILES_MESSAGE

            if self._request_files is None:
                scope = "whole conversation (the attachment list for this message was not supplied)"
            else:
                scope = "this message's files"
            lines = [
                f"SCOPE: {scope}",
                f"- Project Profiling File: {profiling.name if profiling else 'Not provided'}",
                f"- SOW Document: {sow.name if sow else 'Not provided'}",
                "REQUIRED ACTIONS:",
                required_actions_text(bool(profiling), bool(sow), _sow_categories() if sow else ()),
            ]
            return "\n".join(lines)
        except Exception as e:
            logger.exception(f"[RiskAssessment] risk_list_input_files error: {e}")
            return NO_FILES_MESSAGE

    # ── Tool 2: Project Profiling document analysis result — fully deterministic ──

    async def risk_generate_profiling_result(self) -> str:
        """
        Produce the Project Profiling document analysis result. Reads the Project Profiling workbook attached to THIS
        request and matches its parameter values against the server-side Risk_Modelling.xlsx (strict pairwise
        Category/Sub-category match). The matched risks are added to the results table and the Smart Base file that the
        system publishes after your reply. Takes no arguments: never pass values or tables. Call at most once per
        message, and only when a Project Profiling workbook is attached.
        """
        async with self._locks[rp.ROLE_PROFILING]:
            if rp.ROLE_PROFILING in self._generated:
                return "ALREADY_DONE: the Project Profiling document analysis already ran in this message. Do not call again."
            try:
                files = await self.resolve_scope()
                target = self._pick(files, rp.ROLE_PROFILING)
                if target is None:
                    return (
                        "NO_PROJECT_PROFILING_FILE: no Project Profiling document is attached to this request, so the "
                        f"{sc.PROFILING_RESULT_NAME} was not generated."
                    )

                logger.info(f"[RiskAssessment] Project Profiling analysis for '{target.name}' ({target.file_id})")
                data, stored_name = await self._download_file(target.file_id)
                # Parsing is CPU-bound — keep it off the event loop so a big workbook only delays this request.
                workbook = await asyncio.to_thread(rp.read_profiling_workbook, data, stored_name or target.name)
                if not workbook.parameters:
                    return (
                        f"PROFILING_FILE_EMPTY: no parameter rows (Column C name / Column D value) were found in "
                        f"'{target.name}'. Tell the user the workbook has no parameter values and ask them to check it."
                    )

                analysis = await asyncio.to_thread(rp.analyse_profile, workbook.values)
                matches = analysis.risks
                logger.info(
                    "[RiskAssessment] Project Profiling analysis of '%s': %d parameters, %d distinct values (%d are Risk "
                    "Modelling conditions), %d matched risks (Risk_Modelling.xlsx rows %s)",
                    target.name,
                    len(workbook.parameters),
                    analysis.distinct_values,
                    analysis.condition_values,
                    len(matches),
                    [rule.row for rule in matches],
                )
                for value, condition in analysis.near_misses:
                    logger.warning(
                        "[RiskAssessment] '%s': the value %r looks like the Risk Modelling condition %r but is spelled "
                        "differently, so it was NOT matched — fix the spelling in the template or in Risk_Modelling.xlsx",
                        target.name, value, condition,
                    )
                rows = [
                    rp.ResultRow(
                        category=rule.impact,
                        description=rule.description,
                        evidence="",
                        source=rp.SOURCE_PROFILING,
                        register_category=rr.register_category(rule.impact),
                    )
                    for rule in matches
                ]
                self._record(rp.ROLE_PROFILING, rows)
                if not matches:
                    return (
                        f"NO_RISK_MATCHES: {len(workbook.parameters)} parameter values from '{target.name}' were "
                        "compared with Risk_Modelling.xlsx and no risk applies. Tell the user that no risks were "
                        "identified from the Project Profiling document."
                    )
                summary = (
                    f"PROFILING_RESULT_READY: {len(matches)} risks matched from {len(workbook.parameters)} parameters in "
                    f"'{target.name}'. The system adds them to the results table under your reply and to the Smart Base "
                    "file — do not list or repeat them."
                )
                if workbook.missing_sheets:
                    summary += f" Note: sheet(s) not found: {', '.join(workbook.missing_sheets)}."
                return summary
            except rp.ProfilingWorkbookError as exc:
                logger.warning(f"[RiskAssessment] Project Profiling workbook unreadable: {exc}")
                return (
                    f"PROFILING_FILE_UNREADABLE: {exc}. Tell the user the Project Profiling "
                    "workbook could not be read (it must contain the 'Scope Complexity' and 'Execution Complexity' "
                    "sheets) and ask them to re-upload it."
                )
            except Exception as exc:
                logger.exception(f"[RiskAssessment] risk_generate_profiling_result error: {exc}")
                return (
                    "PROFILING_RESULT_FAILED: an unexpected error occurred while reading the workbook. Tell the user "
                    "and ask them to try again."
                )

    # ── Tool 3: read one attached file in full ────────────────────────────────

    async def risk_read_input_file(
        self,
        filename: Annotated[
            str,
            Field(description=(
                "Optional exact filename of an attached file. Leave empty to read the SOW document of this request. "
                "Never guess a name."
            )),
        ] = "",
    ) -> str:
        """
        Return the FULL content of a file attached to THIS request, in reading order.
        For the SOW this is the whole document (read it end-to-end before identifying risks); a very long SOW is cut at
        a size limit and the result then ends with a DOCUMENT TRUNCATED notice. For a Project Profiling workbook it
        returns the parameter list (Sheet | Parameter | Value).
        """
        logger.info(f"[RiskAssessment] risk_read_input_file filename='{filename}'")
        if not self.conversation_id:
            return NO_FILES_MESSAGE
        try:
            files = [f for f in await self.resolve_scope() if f.role in (rp.ROLE_PROFILING, rp.ROLE_SOW)]
            if not files:
                return NO_FILES_IN_SCOPE

            wanted = (filename or "").strip()
            if wanted:
                target = next((f for f in files if f.name.casefold() == wanted.casefold()), None)
                if target is None:
                    return (
                        f"FILE_NOT_IN_THIS_REQUEST: '{wanted}' is not attached to the current request. "
                        f"Files available: {', '.join(f.name for f in files)}. Never guess file names."
                    )
            else:
                target = self._pick(files, rp.ROLE_SOW) or self._pick(files, rp.ROLE_PROFILING)
            if target is None:  # unreachable while `files` only holds these two roles; keeps the type checker honest
                return NO_FILES_IN_SCOPE

            if target.role == rp.ROLE_PROFILING:
                return await self._render_profiling_parameters(target)

            rows = await self._fetch_docs(target, select="id,filename,page_number,content")
            if not rows:
                return (
                    f"FILE_NOT_READABLE: no indexed content was found for '{target.name}' yet. "
                    "Tell the user the file may still be processing and ask them to retry in a moment."
                )

            parts: list[str] = []
            total = 0
            truncated = False
            cut_page = 0
            last_page = None
            for row in rows:
                text = _clean_doc_text(row.get("content", "") or "")
                if not text:
                    continue
                page = row.get("page_number", "")
                block = f"--- {target.name} | page {page} ---\n{text}" if page != last_page else text
                if total + len(block) + 2 > _READ_CHAR_CAP:
                    truncated = True
                    cut_page = _page_no(row)
                    break
                last_page = page
                parts.append(block)
                total += len(block) + 2

            self._sow_truncation = ""
            if truncated:
                total_pages = max((_page_no(r) for r in rows), default=0)
                where = (
                    f"reading stopped in page {cut_page} of {total_pages}"
                    if cut_page and total_pages
                    else "only the first part was read"
                )
                self._sow_truncation = (
                    f"{where}; '{target.name}' is longer than the {_READ_CHAR_CAP:,}-character reading limit, "
                    "so the rest was not analysed"
                )
                parts.append(
                    f"[DOCUMENT TRUNCATED: {self._sow_truncation}. Tell the user so in your reply, and use "
                    "`risk_input_search` to check specific clauses in the part you did not read.]"
                )
            if target.role == rp.ROLE_SOW and parts:
                self._sow_read = True
            return "\n\n".join(parts)
        except Exception as e:
            logger.exception(f"[RiskAssessment] risk_read_input_file error: {e}")
            return "Error occurred while reading the input file."

    async def _render_profiling_parameters(self, target: InputFile) -> str:
        try:
            data, stored_name = await self._download_file(target.file_id)
            workbook = await asyncio.to_thread(rp.read_profiling_workbook, data, stored_name or target.name)
        except rp.ProfilingWorkbookError as exc:
            return f"PROFILING_FILE_UNREADABLE: {exc}"
        table = rp.render_markdown_table(
            ("Sheet", "Parameter", "Value"), [(p.sheet, p.name, p.value) for p in workbook.parameters]
        )
        return (
            f"FILE: {target.name} (Project Profiling workbook)\n"
            f"SHEETS: {', '.join(workbook.sheets)}\n"
            f"PARAMETERS ({len(workbook.parameters)}; Column C name → Column D value; 'Remarks' rows omitted):\n{table}"
        )

    # ── Tool 4: semantic search over this request's files ─────────────────────

    async def risk_input_search(
        self,
        query: Annotated[
            str,
            Field(description=(
                "Topic to find in the SOW / Project Profiling attached to this request. "
                "Examples: 'KPI SLA penalty', 'payment milestones', 'customer dependencies'."
            )),
        ],
        filename_hint: Annotated[
            str,
            Field(description="Optional exact filename to restrict the search to one attached file.")
        ] = "",
    ) -> str:
        """
        Search inside the files attached to THIS request. Use it for targeted look-ups (e.g. to double-check a clause);
        to analyse the SOW read it completely with risk_read_input_file.
        """
        logger.info(f"[RiskAssessment] risk_input_search query='{query}' hint='{filename_hint}'")
        if not self.conversation_id:
            return NO_FILES_MESSAGE
        try:
            files = [f for f in await self.resolve_scope() if f.role in (rp.ROLE_PROFILING, rp.ROLE_SOW)]
            if not files:
                return NO_FILES_IN_SCOPE
            hint = (filename_hint or "").strip().casefold()
            if hint:
                files = [f for f in files if f.name.casefold() == hint] or files

            results, used_semantic = await self._search(query, top=_INPUT_TOP, filter_expr=self._scope_filter(files))
            if not results:
                return "No matching content found in the attached files for this query."
            logger.info(f"[RiskAssessment] risk_input_search: {len(results)} results (semantic={used_semantic})")
            return _format_results(results, no_results_msg="No matching content found in the attached files.")
        except Exception as e:
            logger.exception(f"[RiskAssessment] risk_input_search error: {e}")
            return "Error occurred during input file search."

    # ── Tool 5: SOW document analysis result — validated ──────────────────────

    async def risk_generate_sow_result(
        self,
        risks_table: Annotated[
            str,
            Field(description=(
                "Markdown table of the risks you identified in the SOW, with EXACTLY these columns: "
                "Risk Category | Risk Description | Impact | SOW Clause / Evidence. Risk Category must be exactly one of "
                "the Risk register categories listed in REQUIRED ACTIONS. At least one data row."
            )),
        ],
    ) -> str:
        """
        Produce the SOW document analysis result from the SOW risks you identified. Read the SOW completely with
        risk_read_input_file first. Every row needs a Risk Category from the Risk register list, a Risk Description, its
        Impact and the SOW Clause / Evidence. Accepted risks are added to the results table and the Smart Base file that
        the system publishes after your reply. Call at most once per message, and only when a SOW is attached; a
        rejected table must be fixed and sent again.
        """
        async with self._locks[rp.ROLE_SOW]:
            if rp.ROLE_SOW in self._generated:
                return "ALREADY_DONE: the SOW document analysis was already accepted in this message. Do not call again."
            try:
                files = await self.resolve_scope()
                target = self._pick(files, rp.ROLE_SOW)
                if target is None:
                    return (
                        f"NO_SOW_FILE: no SOW document is attached to this request, so the {sc.SOW_RESULT_NAME} was "
                        "not generated."
                    )
                if not self._sow_read:
                    return (
                        "SOW_NOT_READ_YET: read the whole SOW with `risk_read_input_file` (no arguments) before "
                        "identifying risks, then call this tool again."
                    )

                try:
                    risks = rp.parse_sow_risks(risks_table)
                except rp.SowTableError as exc:
                    return (
                        f"SOW_TABLE_REJECTED: {exc}. Re-check the SOW and call this tool again with a markdown table "
                        f"with exactly these columns: {' | '.join(rp.SECTION_B_HEADERS)} and at least one data row."
                    )

                # Column D of the Smart Base file only accepts the Risk register's own dropdown values.
                try:
                    allowed = rr.categories()
                    canonical = [rr.canonical_category(risk.category) for risk in risks]
                except rr.RiskRegisterError as exc:
                    logger.error(f"[RiskAssessment] Risk register template unusable: {exc}")
                    return (
                        "SOW_RESULT_FAILED: the Risk register template (Risk.xls) is missing or unreadable on the "
                        "server. Tell the user the Smart Base template is unavailable."
                    )
                invalid = sorted({risk.category or "(empty)" for risk, cat in zip(risks, canonical) if cat is None})
                if invalid:
                    return (
                        f"SOW_TABLE_REJECTED: these Risk Category values are not in the Risk register list: "
                        f"{'; '.join(invalid)}. Call this tool again, using for every risk exactly one of: "
                        f"{'; '.join(allowed)}."
                    )
                incomplete = [i for i, risk in enumerate(risks, start=1) if not risk.impact or not risk.evidence]
                if incomplete:
                    return (
                        f"SOW_TABLE_REJECTED: row(s) {', '.join(map(str, incomplete))} have no Impact or no SOW Clause / "
                        "Evidence. Every risk needs both. Call this tool again with the complete table."
                    )

                rows = [
                    rp.ResultRow(
                        category=cat or "",
                        description=rp.sow_description(risk.description, risk.impact),
                        evidence=risk.evidence,
                        source=rp.SOURCE_SOW,
                        register_category=cat or "",
                    )
                    for risk, cat in zip(risks, canonical)
                ]
                self._record(rp.ROLE_SOW, rows)
                summary = (
                    f"SOW_RESULT_READY: {len(rows)} SOW risks identified in '{target.name}'. The system adds them to the "
                    "results table under your reply and to the Smart Base file — do not list or repeat them."
                )
                if self._sow_truncation:
                    summary += f" Note: {self._sow_truncation}."
                return summary
            except Exception as exc:
                logger.exception(f"[RiskAssessment] risk_generate_sow_result error: {exc}")
                return "SOW_RESULT_FAILED: an unexpected error occurred. Tell the user and offer to retry."

    # ── After the reply: the results table and the Smart Base file ───────────

    async def finalize_reply(self) -> tuple[str, list[str]]:
        """
        Called by the chat service once the model has finished (Agent.additional_properties["finalize_reply"]).
        Returns (markdown appended to the reply, document payloads): one results table — Project Profiling risks first,
        then SOW risks — and one Smart Base file with all of them. Nothing when no analysis produced a risk.
        """
        if self._finalized:
            return "", []
        self._finalized = True
        rows = self._results.get(rp.ROLE_PROFILING, []) + self._results.get(rp.ROLE_SOW, [])
        if not rows:
            return "", []
        table = rp.render_results_table(rows)
        if self._document_generator is None:
            return table, []
        try:
            payload_text = await self._document_generator(
                title=rp.SMART_BASE_TITLE, content=rp.render_register_markdown(rows), format="xls",
            )
        except Exception as exc:
            logger.exception(f"[RiskAssessment] Smart Base file failed: {exc}")
            payload_text = ""
        try:
            payload = json.loads(payload_text)
        except (TypeError, ValueError):
            payload = None
        if not (isinstance(payload, dict) and payload.get("__document_ready__")):
            logger.error(f"[RiskAssessment] Smart Base file not created: {str(payload_text)[:300]}")
            return table + "\n\n_The Smart Base file could not be created — please ask again to retry._", []
        logger.info(
            "[RiskAssessment] published %d risks (%d Project Profiling, %d SOW) and '%s'",
            len(rows), len(self._results.get(rp.ROLE_PROFILING, [])), len(self._results.get(rp.ROLE_SOW, [])),
            payload.get("filename"),
        )
        return table, [payload_text]

    # ── Tool 6: Risk Modelling KB search ──────────────────────────────────────

    async def risk_knowledge_search(
        self,
        query: Annotated[
            str,
            Field(description=(
                "Targeted query built from ONE project condition, used to look up the matching Category / "
                "Sub-category / Risk Description / Impact category in the Risk Modelling knowledge base. "
                "Example: 'fixed price billing commercial risk'."
            ))
        ],
    ) -> str:
        """
        Search the authoritative Risk Modelling knowledge base (Risk_Modelling.xlsx) — for answering questions about
        the knowledge base. It is NOT how the Project Profiling document analysis result is produced (use
        risk_generate_profiling_result for that).
        """
        logger.info(f"[RiskAssessment] risk_knowledge_search query='{query}'")
        try:
            filter_expr = _build_agent_filter(self.agent_id)
            results, used_semantic = await self._search(query, top=_SEMANTIC_TOP, filter_expr=filter_expr)

            if not results:
                return "No matching entry found in the Risk Modelling knowledge base for this query."

            logger.info(
                f"[RiskAssessment] risk_knowledge_search: {len(results)} results (semantic={used_semantic})"
            )

            parts: list[str] = []
            for r in results:
                content   = r.get("content", "") or ""
                page      = r.get("page_number", "")
                raw_score = r.get("reranker_score")
                try:
                    score_str = f"{float(raw_score):.2f}" if raw_score not in (None, "") else "N/A"
                except (ValueError, TypeError):
                    score_str = "N/A"
                parts.append(f"[Risk Modelling KB] Page: {page}, Score: {score_str}\nContent: {content}")

            return "\n\n---\n\n".join(parts)

        except Exception as e:
            logger.exception(f"[RiskAssessment] risk_knowledge_search error: {e}")
            return "Error occurred during Risk Modelling knowledge base search."

    # ── Tool 7: Memory recall ─────────────────────────────────────────────────

    async def _earlier_replies(self) -> str:
        """
        Earlier replies of this chat that produced a report, oldest first — what a follow-up question may refer to.
        Every request stands alone and the model is not shown earlier turns, so this is the only way it sees them.
        """
        from backend.domains.chat.repository import ChatRepository

        async with AsyncSessionLocal() as session:
            messages = await ChatRepository(session).get_all_conversation_messages(UUID(self.conversation_id)) or []
        lines: list[str] = []
        for message in messages:
            meta = message.message_metadata if isinstance(message.message_metadata, dict) else {}
            titles = [
                str(doc["title"]) for doc in meta.get("generated_documents") or [] if isinstance(doc, dict) and doc.get("title")
            ]
            if message.message_role == "assistant" and titles:
                text = " ".join(str(message.message or "").split())[:_RECALL_REPLY_CHARS]
                lines.append(f"- {text} [reports: {', '.join(titles)}]")
        if not lines:
            return ""
        return (
            "EARLIER REPLIES OF THIS CHAT THAT PRODUCED A REPORT (oldest first) — only for answering a follow-up "
            "question, never a reason to skip or repeat work:\n" + "\n".join(lines[-_RECALL_REPLIES:])
        )

    async def risk_recall_memory(
        self,
        query: Annotated[
            str,
            Field(description=(
                "The current question or topic — used to find the most relevant "
                "earlier exchanges in this conversation."
            )),
        ],
    ) -> str:
        """
        Recall earlier results of this conversation — ONLY for follow-up questions about earlier answers (you are not
        shown earlier messages). Never use it to decide which files to analyse.
        """
        logger.info(f"[RiskAssessment] risk_recall_memory query='{query}'")
        if not self.conversation_id:
            return ""
        memory = ""
        try:
            memory = await retrieve_memory(
                conversation_id=self.conversation_id,
                query=query,
                top_k=2,
            )
        except Exception as e:
            logger.warning(f"[RiskAssessment] risk_recall_memory: semantic memory unavailable: {e}")
        if not memory:
            try:
                memory = await self._earlier_replies()
            except Exception as e:
                logger.exception(f"[RiskAssessment] risk_recall_memory error: {e}")
                return ""
        return memory or "No relevant earlier context found for this query."

    # ── Tool list ──────────────────────────────────────────────────────────────

    def get_tools(self) -> list:
        return [
            self.risk_list_input_files,
            self.risk_generate_profiling_result,
            self.risk_read_input_file,
            self.risk_input_search,
            self.risk_generate_sow_result,
            self.risk_knowledge_search,
            self.risk_recall_memory,
        ]
