from __future__ import annotations

import os
from dataclasses import dataclass
from urllib.parse import urlsplit


def validate_proxy_url(value: str | None, *, variable: str) -> str | None:
    if value is None or not value.strip():
        return None

    normalized = value.strip()
    parsed = urlsplit(normalized)
    if parsed.scheme not in {"http", "https"}:
        raise ValueError(f"{variable} must use an http or https URL")
    if not parsed.hostname:
        raise ValueError(f"{variable} must include a hostname")
    if parsed.port is None:
        raise ValueError(f"{variable} must include an explicit port")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError(
            f"{variable} must not embed credentials; proxy values may reach "
            "controller debug logs"
        )
    if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        raise ValueError(
            f"{variable} must be an origin URL without a path, query, or fragment"
        )
    return normalized.rstrip("/")


@dataclass(frozen=True)
class ProxySettings:
    """Controller-only proxy settings with separate build and verifier scopes."""

    build_proxy: str | None = None
    verifier_proxy: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "build_proxy",
            validate_proxy_url(
                self.build_proxy,
                variable="TW_MM_BUILD_PROXY",
            ),
        )
        object.__setattr__(
            self,
            "verifier_proxy",
            validate_proxy_url(
                self.verifier_proxy,
                variable="TW_MM_VERIFIER_PROXY",
            ),
        )

    @classmethod
    def from_env(cls) -> "ProxySettings":
        return cls(
            build_proxy=os.environ.get("TW_MM_BUILD_PROXY"),
            verifier_proxy=os.environ.get("TW_MM_VERIFIER_PROXY"),
        )

    def build_arguments(self) -> dict[str, str]:
        if self.build_proxy is None:
            return {}
        return {
            "HTTP_PROXY": self.build_proxy,
            "HTTPS_PROXY": self.build_proxy,
        }

    def verifier_environment(self) -> dict[str, str]:
        if self.verifier_proxy is None:
            return {}
        return {
            "HTTP_PROXY": self.verifier_proxy,
            "HTTPS_PROXY": self.verifier_proxy,
            "http_proxy": self.verifier_proxy,
            "https_proxy": self.verifier_proxy,
        }
