"""
Project Risk Assessment Agent — which files does THIS message analyse?
----------------------------------------------------------------------
Pure helpers (no Azure, no database, no LLM) so the rules can be unit-tested.

Every message is an independent request. The agent analyses the files attached to THAT message, every time the user
asks — even when the same files were analysed in an earlier message. The chat window keeps a file attached to the
composer until the user removes it (and shows the conversation's files again after a reload), so "attached to the
message" is exactly what the user sees: leave the file there and ask again → it is analysed again; remove it → it is
not part of the next request. Nothing said or produced earlier in the chat decides what is analysed.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional, Sequence
from uuid import UUID

NO_FILES_MESSAGE = "Kindly upload Project profiling report & SOW to generate the risk"

# How the two reports are called when talking to the user. They used to be "Section A" and "Section B"; since each is
# now a separate document, the chat names the document each one comes from and never says "Section A" / "Section B".
PROFILING_RESULT_NAME = "Project Profiling document analysis result"   # formerly Section A
SOW_RESULT_NAME = "SOW document analysis result"                       # formerly Section B

_SOW_NOT_ATTACHED = (
    f"No SOW document was attached to this message, so the {SOW_RESULT_NAME} was not generated."
)
_PROFILING_NOT_ATTACHED = (
    f"No Project Profiling document was attached to this message, so the {PROFILING_RESULT_NAME} was not generated."
)
_NEVER_KINDLY_UPLOAD = (
    f'Files ARE attached to this message, so never reply to it with "{NO_FILES_MESSAGE}".'
)


@dataclass(frozen=True)
class InputFile:
    file_id: str
    name: str
    role: str  # profiling.ROLE_PROFILING | ROLE_SOW | ROLE_OTHER


def normalize_id(value: Any) -> Optional[str]:
    """Canonical lower-case UUID string, or None when `value` is not a UUID."""
    try:
        return str(UUID(str(value))).lower()
    except (TypeError, ValueError, AttributeError):
        return None


def _category_rule(sow_categories: Sequence[str]) -> str:
    if not sow_categories:
        return ""
    return (
        "\nEvery Risk Category in the SOW table MUST be exactly one of these Risk register categories (no other value, "
        f"never --None--): {'; '.join(sow_categories)}."
    )


def required_actions_text(has_profiling: bool, has_sow: bool, sow_categories: Sequence[str] = ()) -> str:
    """
    The single source of truth for what the agent must do in a request, given the files attached to it.
    sow_categories: the categories the Risk register template accepts in column D (risk_register.categories()).
    """
    categories = _category_rule(sow_categories) if has_sow else ""
    if has_profiling and has_sow:
        return (
            f"1. Call `risk_generate_profiling_result` exactly once — it creates the {PROFILING_RESULT_NAME}.\n"
            "2. Call `risk_read_input_file` (no arguments) to read the SOW, identify its risks, then call "
            f"`risk_generate_sow_result` exactly once — it creates the {SOW_RESULT_NAME}.\n"
            "Both reports MUST be generated in this message, even if these files were analysed before in this chat.\n"
            f"{_NEVER_KINDLY_UPLOAD}{categories}"
        )
    if has_profiling:
        return (
            f"1. Call `risk_generate_profiling_result` exactly once — it creates the {PROFILING_RESULT_NAME} "
            "(also when this workbook was analysed before in this chat).\n"
            "2. Do NOT read a SOW and do NOT call `risk_generate_sow_result` — no SOW is attached to this message.\n"
            f'3. In your reply state: "{_SOW_NOT_ATTACHED}"\n'
            f"{_NEVER_KINDLY_UPLOAD}"
        )
    if has_sow:
        return (
            "1. Call `risk_read_input_file` (no arguments) to read the SOW, identify its risks, then call "
            f"`risk_generate_sow_result` exactly once — it creates the {SOW_RESULT_NAME} "
            "(also when this SOW was analysed before in this chat).\n"
            "2. Do NOT call `risk_generate_profiling_result` — no Project Profiling workbook is attached to this message.\n"
            f'3. In your reply state: "{_PROFILING_NOT_ATTACHED}"\n'
            f"{_NEVER_KINDLY_UPLOAD}{categories}"
        )
    return (
        "No Project Profiling workbook and no SOW are attached to this message. If the user asks for a risk assessment, "
        f"reply with EXACTLY: {NO_FILES_MESSAGE}\n"
        "Do not call any generator tool and do not generate any file."
    )
