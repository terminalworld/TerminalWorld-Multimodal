from __future__ import annotations

import hmac
from typing import Annotated

from fastapi import Header


class AuthenticationError(RuntimeError):
    def __init__(self, role: str) -> None:
        self.role = role
        super().__init__(f"Invalid {role} token")


class TokenAuthorizer:
    def __init__(self, *, agent_token: str, admin_token: str) -> None:
        if len(agent_token) < 16 or len(admin_token) < 16:
            raise ValueError(
                "Agent and admin tokens must contain at least 16 characters"
            )
        if hmac.compare_digest(agent_token, admin_token):
            raise ValueError("Agent and admin tokens must be different")
        self._agent_token = agent_token
        self._admin_token = admin_token

    @staticmethod
    def _authorized(authorization: str | None, token: str) -> bool:
        supplied = authorization or ""
        expected = f"Bearer {token}"
        return hmac.compare_digest(supplied, expected)

    def require_agent(
        self,
        authorization: Annotated[str | None, Header()] = None,
    ) -> None:
        if not self._authorized(authorization, self._agent_token):
            raise AuthenticationError("agent")

    def require_admin(
        self,
        authorization: Annotated[str | None, Header()] = None,
    ) -> None:
        if not self._authorized(authorization, self._admin_token):
            raise AuthenticationError("admin")
