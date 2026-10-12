"""Create privacy-preserving identifiers for LimeSurvey accounts."""

import hashlib
import json
from typing import Any
from urllib.parse import urlsplit, urlunsplit


def account_cache_id(api: Any) -> str:
    """Hash URL and username so Redis keys remain account-scoped and non-secret."""
    identity = json.dumps(
        {
            "url": str(getattr(api, "url", "")).strip(),
            "username": str(getattr(api, "username", "")).strip(),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


def server_concurrency_id(api: Any) -> str:
    """Share capacity across accounts at the same normalized RC2 endpoint.

    Preserve installation paths and routing queries: one host can serve several
    installations. DNS aliases must use one configured endpoint to share a cap.
    Account/session/cache identities deliberately remain unchanged.
    """
    parts = urlsplit(str(api.url).strip())
    host = (parts.hostname or "").lower()
    if ":" in host:
        host = f"[{host}]"
    scheme = parts.scheme.lower()
    port = parts.port
    if port and (scheme, port) not in {("http", 80), ("https", 443)}:
        host += f":{port}"
    endpoint = urlunsplit((scheme, host, parts.path.rstrip("/"), parts.query, ""))
    return hashlib.sha256(endpoint.encode("utf-8")).hexdigest()
