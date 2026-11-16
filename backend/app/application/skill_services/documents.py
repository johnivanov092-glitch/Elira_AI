"""Application adapter to the mutable document-create skill; no domain implementation."""
import sys
from typing import Any
from app.core.skill_modules import load_skill_module

# What sealed code takes from the skill: an older live copy answers with a plain error.
_implementation = load_skill_module('document-create', 'qa.py', requires=(
    'DOCUMENT_QA_ATTEMPT_LIMIT', '_page_count', 'clear_document_qa_failures', 'document_page_preview',
    'document_preview', 'document_qa_attempts', 'infer_expected_page_count',
    'normalize_expected_page_count', 'record_document_qa_failure', 'validate_document',
))


def __getattr__(name: str) -> Any:
    """Expose the installed module dynamically; its API is validated by integration tests."""
    return getattr(_implementation, name)


sys.modules[__name__] = _implementation
