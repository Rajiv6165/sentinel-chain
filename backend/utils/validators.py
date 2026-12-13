import re
import uuid
from typing import Optional

MAX_PROJECT_NAME_LENGTH = 60
PLAIN_TEXT_PROJECT_REGEX = re.compile(r"^[a-zA-Z0-9 _.\-/@()+]+$")
VISITOR_ID_REGEX = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")


def is_valid_uuid4(val: Optional[str]) -> bool:
    """Validates that a string is strictly a lowercase/canonical RFC 4122 UUID version 4."""
    if not val or not isinstance(val, str):
        return False
    cleaned = val.strip()
    try:
        parsed = uuid.UUID(cleaned)
        return parsed.version == 4 and str(parsed) == cleaned.lower()
    except (ValueError, AttributeError):
        return False


def normalize_visitor_id(val: Optional[str]) -> Optional[str]:
    """
    Validates and normalizes the X-Visitor-Id header.
    Returns None if missing or invalid so callers never match null/empty rows.
    """
    if not val or not isinstance(val, str):
        return None
    cleaned = val.strip()
    if not cleaned or len(cleaned) > 64:
        return None
    if not VISITOR_ID_REGEX.match(cleaned):
        return None
    return cleaned


def validate_project_name(name: Optional[str]) -> Optional[str]:
    """
    Validates that a project name is plain text only and at most 60 characters.
    Returns trimmed name, None if empty, or raises ValueError on invalid input.
    """
    if name is None:
        return None
    if not isinstance(name, str):
        raise ValueError("Project name must be a string.")
    cleaned = name.strip()
    if not cleaned:
        return None
    if len(cleaned) > MAX_PROJECT_NAME_LENGTH:
        raise ValueError(f"Project name must be {MAX_PROJECT_NAME_LENGTH} characters or fewer.")
    if "<" in cleaned or ">" in cleaned or not PLAIN_TEXT_PROJECT_REGEX.match(cleaned):
        raise ValueError("Project name must contain plain text characters only (letters, numbers, spaces, and - _ . / @ ( ) +).")
    return cleaned
