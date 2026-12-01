"""
Hardened HTTP Client for RoleRadar ATS Ingestion.
Provides reliable HTTP request handling with retry policies, timeouts, and error abstraction.
"""

from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import logging
import random
import threading
import time
from typing import Any, Dict, Optional, Tuple
import urllib.parse

import requests
from requests.adapters import HTTPAdapter
from urllib3.util import Retry

logger = logging.getLogger("ingestion.http_client")

DEFAULT_USER_AGENT = "RoleRadar/1.0 (+https://github.com/imabhi25/RoleRadar)"
DEFAULT_TIMEOUT: Tuple[float, float] = (10.0, 30.0)  # (connect_timeout, read_timeout)
RETRY_STATUSES = [429, 500, 502, 503, 504]
MAX_RETRIES = 3
BACKOFF_FACTOR = 1.0


class IngestionFetchError(Exception):
    """Raised when an external ATS fetch fails due to network, HTTP, or parsing errors."""
    pass


class RateLimited(IngestionFetchError):
    def __init__(self, url, response_type, until):
        self.until = until
        super().__init__(f"HTTP 429 from {url} ({response_type}), cool down until {until.isoformat()}")


def retry_after_seconds(value, now):
    if not value:
        return 0
    try:
        if value.strip().isascii() and value.strip().isdigit():
            return int(value)
        return max(0, (parsedate_to_datetime(value) - now).total_seconds())
    except (ValueError, TypeError, OverflowError):
        return 0


class HostBudget:
    """Space request starts to the same host, including retries and page transitions."""

    def __init__(self, interval=1.0, clock=time.monotonic, sleep=time.sleep):
        self.interval = interval
        self.clock = clock
        self.sleep = sleep
        self.next_start = {}
        self.blocks = {}
        self.lock = threading.Lock()

    def delay(self, host, seconds):
        with self.lock:
            self.next_start[host] = max(self.next_start.get(host, 0), self.clock() + seconds)

    def block(self, host, seconds, error):
        with self.lock:
            self.blocks[host] = (self.clock() + seconds, error)

    def acquire(self, host):
        while True:
            with self.lock:
                now = self.clock()
                if host in self.blocks:
                    deadline, error = self.blocks[host]
                    if now < deadline:
                        raise error
                    del self.blocks[host]
                wait = self.next_start.get(host, 0) - now
                if wait <= 0:
                    self.next_start[host] = now + self.interval
                    return
            self.sleep(wait)


HOST_BUDGET = HostBudget()


def sanitize_url_for_logging(url: str) -> str:
    """
    Redacts sensitive parameters (tokens, keys, secrets) from URLs for safe logging.
    """
    try:
        parsed = urllib.parse.urlsplit(url)
        if not parsed.query:
            return url
        params = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
        sanitized_params = []
        for key, val in params:
            lower_key = key.lower()
            if any(term in lower_key for term in ["key", "token", "secret", "auth", "pwd", "password"]):
                sanitized_params.append((key, "[REDACTED]"))
            else:
                sanitized_params.append((key, val))
        new_query = urllib.parse.urlencode(sanitized_params, safe="[]")
        return urllib.parse.urlunsplit(
            (parsed.scheme, parsed.netloc, parsed.path, new_query, parsed.fragment)
        )
    except Exception:
        return "[INVALID_URL]"


class HardenedHttpClient:
    """
    Robust HTTP client with connection pooling, retries with backoff, and error handling.
    """

    def __init__(
        self,
        user_agent: str = DEFAULT_USER_AGENT,
        timeout: Tuple[float, float] = DEFAULT_TIMEOUT,
        session: Optional[requests.Session] = None,
        budget: HostBudget = HOST_BUDGET,
    ) -> None:
        self.timeout = timeout
        self.budget = budget
        self._managed_session = session is None
        self._paced_origins = set()
        self.user_agent = user_agent

        if session is not None:
            self.session = session
        else:
            self.session = requests.Session()
            retry_kwargs = {
                "total": MAX_RETRIES,
                "backoff_factor": BACKOFF_FACTOR,
                "status_forcelist": RETRY_STATUSES,
                "respect_retry_after_header": True,
                "raise_on_status": False,
            }
            if hasattr(Retry, "DEFAULT_ALLOWED_METHODS"):
                retry_kwargs["allowed_methods"] = frozenset(["GET", "HEAD"])
            else:
                retry_kwargs["method_whitelist"] = frozenset(["GET", "HEAD"])
            retry_strategy = Retry(**retry_kwargs)
            adapter = HTTPAdapter(max_retries=retry_strategy)
            self.session.mount("https://", adapter)
            self.session.mount("http://", adapter)

        self.session.headers.update({"User-Agent": self.user_agent})

    def get(
        self,
        url: str,
        params: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
        timeout: Optional[Tuple[float, float]] = None,
    ) -> requests.Response:
        """
        Executes a GET request with configured retries, timeouts, and error wrapping.

        Raises:
            IngestionFetchError: If the request fails or returns an unrecoverable HTTP status.
        """
        if (urllib.parse.urlsplit(url).hostname or "").endswith(".myworkdayjobs.com"):
            return self._paced_request("GET", url, 3, timeout, params=params, headers=headers)
        effective_timeout = timeout or self.timeout
        safe_url = sanitize_url_for_logging(url)

        try:
            logger.info("Fetching URL: %s", safe_url)
            response = self.session.get(
                url,
                params=params,
                headers=headers,
                timeout=effective_timeout,
            )
        except requests.exceptions.RequestException as err:
            logger.error("Network error while requesting %s: %s", safe_url, err)
            raise IngestionFetchError(f"Network error fetching {safe_url}: {err}") from err

        if response.status_code != 200:
            logger.error(
                "HTTP %d error returned from %s", response.status_code, safe_url
            )
            preview = response.text[:200].replace("\n", " ").strip() if response.text else "No content"
            raise IngestionFetchError(
                f"HTTP {response.status_code} error from {safe_url}: {preview}"
            )

        return response

    def get_json(
        self,
        url: str,
        params: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
        timeout: Optional[Tuple[float, float]] = None,
    ) -> Any:
        """
        Executes a GET request and parses the JSON response body.

        Raises:
            IngestionFetchError: If HTTP fails or response is not valid JSON.
        """
        response = self.get(url, params=params, headers=headers, timeout=timeout)
        safe_url = sanitize_url_for_logging(url)
        try:
            return response.json()
        except ValueError as err:
            logger.error("Failed to parse JSON response from %s: %s", safe_url, err)
            raise IngestionFetchError(
                f"Invalid JSON returned from {safe_url}: {err}"
            ) from err

    def post_json(
        self,
        url: str,
        body: Any,
        headers: Optional[Dict[str, str]] = None,
        timeout: Optional[Tuple[float, float]] = None,
        attempts: int = 3,
    ) -> Any:
        """
        POSTs a JSON body and parses the JSON response. Used only for read-only search
        endpoints (e.g. Workday CXS). Retries transient failures (429/5xx/network) since
        the session-level retry policy is limited to GET/HEAD.

        Raises:
            IngestionFetchError: on network failure, non-200 status, or invalid JSON.
        """
        response = self._paced_request("POST", url, attempts, timeout, json=body,
                                       headers={"Accept": "application/json", **(headers or {})})
        try:
            return response.json()
        except ValueError as err:
            raise IngestionFetchError(f"Invalid JSON returned from {sanitize_url_for_logging(url)}") from err

    def _paced_request(self, method, url, attempts, timeout, **kwargs):
        parsed = urllib.parse.urlsplit(url)
        origin = f"{parsed.scheme}://{parsed.netloc}/"
        if self._managed_session and origin not in self._paced_origins:
            # Account for every request ourselves, including Workday detail GETs.
            self.session.mount(origin, HTTPAdapter(max_retries=0))
            self._paced_origins.add(origin)
        host = parsed.hostname
        safe_url = sanitize_url_for_logging(url)
        attempts = max(1, attempts)
        for attempt in range(attempts):
            self.budget.acquire(host)
            delay = BACKOFF_FACTOR * (2 ** attempt) + random.uniform(0, BACKOFF_FACTOR)
            try:
                response = self.session.request(method, url, timeout=timeout or self.timeout, **kwargs)
            except requests.RequestException as exc:
                error = IngestionFetchError(f"{method} {safe_url}: {type(exc).__name__}")
            else:
                if response.status_code == 200:
                    return response
                now = datetime.now(timezone.utc)
                wait = retry_after_seconds(response.headers.get("Retry-After"), now)
                delay = max(wait, delay)
                content_type = response.headers.get("Content-Type", "unknown").split(";")[0]
                is_html = "html" in content_type.lower() or response.text.lstrip().lower().startswith(("<!doctype html", "<html"))
                error = IngestionFetchError(f"HTTP {response.status_code} from {safe_url} ({content_type})")
                if response.status_code == 429:
                    logger.warning("%s attempt %d/%d, Retry-After=%s", error, attempt + 1, attempts, wait)
                    if is_html or wait > 60 or attempt + 1 == attempts:
                        maximum = datetime.max.replace(tzinfo=timezone.utc)
                        seconds = min(max(12 * 3600, wait), (maximum - now).days * 86400)
                        until = now + timedelta(seconds=seconds)
                        limited = RateLimited(safe_url, content_type, until)
                        self.budget.block(host, seconds, limited)
                        raise limited
                elif response.status_code not in RETRY_STATUSES or wait > 60:
                    raise error
            if attempt + 1 < attempts:
                self.budget.delay(host, delay)
        raise error

    def close(self) -> None:
        """Closes the underlying requests session."""
        self.session.close()

    def __enter__(self) -> "HardenedHttpClient":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()
