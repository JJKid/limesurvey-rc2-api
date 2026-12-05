"""Compatibility boundary for constructing and resuming Citric sessions."""

from __future__ import annotations

import requests
from citric import Client
from core.config import LS_REMOTE_CONNECT_TIMEOUT_SECONDS, LS_REMOTE_READ_TIMEOUT_SECONDS

DEFAULT_REMOTE_TIMEOUT = (
    LS_REMOTE_CONNECT_TIMEOUT_SECONDS,
    LS_REMOTE_READ_TIMEOUT_SECONDS,
)


class TimeoutHttpSession(requests.Session):
    """Apply a default timeout and disable redirects for every RC2 request."""

    def request(self, method, url, **kwargs):
        if kwargs.get("timeout") is None:
            kwargs["timeout"] = DEFAULT_REMOTE_TIMEOUT
        kwargs.setdefault("allow_redirects", False)
        return super().request(method, url, **kwargs)


def create_citric_client(url: str, username: str, password: str) -> Client:
    """Create a supported Citric client and open a new remote session."""
    return Client(
        url,
        username,
        password,
        transport=TimeoutHttpSession(),
        timeout=None,
    )


def close_citric_transport(client: Client) -> None:
    """Close this client's HTTP pools without releasing its shared RC2 key."""
    client.session._transport.close()  # type: ignore[attr-defined]


def resume_citric_client(url: str, remote_session_key: str) -> Client:
    """Resume a LimeSurvey session without retaining user credentials.

    Citric 3 initializes its transport and lock without authenticating. Its
    private fields below attach the existing key and clear deferred login.
    """
    client = create_citric_client(url, "", "")
    setattr(client.session, "_Session__key", remote_session_key)
    setattr(client.session, "_Session__credentials", None)
    return client
