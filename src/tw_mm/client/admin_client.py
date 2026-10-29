from __future__ import annotations

from typing import Any

from tw_mm.client.http_client import _AuthenticatedServerClient


class AdminServerClient(_AuthenticatedServerClient):
    """Authenticated client for controller-only TerminalWorld-MM routes."""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:8000",
        timeout: float = 30.0,
        *,
        token: str,
    ) -> None:
        super().__init__(base_url, token, timeout)

    def state(self) -> dict[str, Any]:
        return self._request("GET", "/admin/state")

    def evaluation_status(self) -> dict[str, Any]:
        return self._request("GET", "/admin/evaluation")

    def evaluate(self) -> dict[str, Any]:
        return self._request("POST", "/admin/evaluate")

    def result(self) -> dict[str, Any]:
        return self._request("GET", "/admin/result")
