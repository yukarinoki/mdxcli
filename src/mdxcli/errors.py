"""Exceptions and exit codes (SPEC.md §3.4)."""

from __future__ import annotations

from typing import Any

OK = 0
ERROR = 1
USAGE = 2
AUTH = 3
NOT_FOUND = 4
API_ERROR = 5
TIMEOUT = 6
SAFETY_REFUSED = 10
NEEDS_HUMAN = 11


class MdxError(Exception):
    """Base error. Carries a machine-readable code and an exit code."""

    code = "ERROR"
    exit_code = ERROR

    def __init__(self, message: str, details: dict[str, Any] | None = None):
        super().__init__(message)
        self.message = message
        self.details = details or {}

    def to_dict(self) -> dict[str, Any]:
        return {"error": {"code": self.code, "message": self.message, "details": self.details}}


class UsageError(MdxError):
    code = "USAGE"
    exit_code = USAGE


class AuthError(MdxError):
    code = "AUTH"
    exit_code = AUTH


class NotFoundError(MdxError):
    code = "NOT_FOUND"
    exit_code = NOT_FOUND


class ApiError(MdxError):
    code = "API_ERROR"
    exit_code = API_ERROR


class WaitTimeout(MdxError):
    code = "TIMEOUT"
    exit_code = TIMEOUT


class SafetyRefused(MdxError):
    code = "SAFETY_REFUSED"
    exit_code = SAFETY_REFUSED


class NeedsHuman(MdxError):
    code = "NEEDS_HUMAN"
    exit_code = NEEDS_HUMAN
