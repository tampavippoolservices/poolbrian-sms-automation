from __future__ import annotations

from requests import Session
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


def resilient_session(*, retry_rate_limits: bool = True) -> Session:
    retry = Retry(
        total=3,
        connect=3,
        read=3,
        backoff_factor=0.5,
        status_forcelist=(408, 425, 429, 500, 502, 503, 504)
        if retry_rate_limits
        else (408, 425, 500, 502, 503, 504),
        allowed_methods=frozenset({"GET", "HEAD", "OPTIONS"}),
        respect_retry_after_header=retry_rate_limits,
    )
    adapter = HTTPAdapter(max_retries=retry, pool_connections=10, pool_maxsize=20)
    session = Session()
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session
