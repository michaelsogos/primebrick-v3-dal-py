"""
errors.py — the typed error vocabulary of the read/composition plane.

Mirror of the reference `errors/errors.ts` classes the list surface throws:
the class NAME (`js_name`) and the stable `code` are wire contract — the
testee serializes `<js_name>: <message>` and the golden compares bytes.
"""

from __future__ import annotations


class ValidationError(Exception):
    """Wire-envelope guard failure — 400. Code VALIDATION."""
    js_name = "ValidationError"
    code = "VALIDATION"


class PageSizeExceededError(ValidationError):
    """page_size beyond the hard ceiling — extends ValidationError but
    narrows the wire code to ERR13."""
    js_name = "PageSizeExceededError"
    code = "ERR13"


class PageOutOfRangeError(Exception):
    """Requested page beyond the last — probed against the real total.
    Code PAGE_OUT_OF_RANGE. Carries {page, last_page, total} detail."""
    js_name = "PageOutOfRangeError"
    code = "PAGE_OUT_OF_RANGE"

    def __init__(self, message: str, detail: object = None):
        super().__init__(message)
        self.detail = detail


class NotFoundError(Exception):
    js_name = "NotFoundError"
    code = "NOT_FOUND"


class Error(Exception):
    """The plain JS `Error` — construction-time contract violations the
    reference throws untyped (`throw new Error(...)`): the merge machinery's
    validation spine is exactly this. The class name IS the wire name."""
    js_name = "Error"
