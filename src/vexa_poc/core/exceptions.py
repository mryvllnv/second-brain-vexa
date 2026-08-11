"""Exceptions raised by this package's Vexa API client."""


class VexaAPIError(Exception):
    """A request to the self-hosted Vexa API failed -- either a non-2xx HTTP response or a
    lower-level network error (connection refused, timeout, etc.). Callers that want to
    distinguish "Vexa answered with an error" from "couldn't reach Vexa at all" can check
    status_code (None for the latter)."""

    def __init__(self, message: str, *, status_code: int | None = None, response_body: str | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.response_body = response_body

    def __repr__(self) -> str:  # pragma: no cover -- cosmetic
        return f"VexaAPIError({str(self)!r}, status_code={self.status_code!r})"
