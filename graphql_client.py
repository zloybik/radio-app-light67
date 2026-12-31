"""GraphQL client with Apollo Persisted Queries (sha256Hash) and auto-pagination.

Standalone import module for a Python music player:
- Supports persisted queries via `operationName` + `sha256Hash` (POST or GET).
- Automatically paginates using `offset` and `limit` without breaking prematurely
  on inaccurate `totalCount`; stops explicitly on an empty page or repeated URIs.
- Supports both nested playlist dumps (`playlistV2 -> content -> items -> itemV2/itemV3 -> data`)
  and flat/legacy test structures (`collection -> items -> trackWrap -> data`).
- Normalizes tracks into dictionaries with keys:
  `title`, `artist`, `album`, `cover_url`, `duration_ms`, `uri`.
- Provides `import_from_bearer_token(...)` ready to plug into an import UI with
  progress and cancellation callbacks.
"""
from __future__ import annotations

import json
import os
import sys
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple, Union

import requests


def _debug_log_path() -> str:
    if getattr(sys, "frozen", False):
        base = os.path.dirname(os.path.abspath(sys.executable))
    else:
        base = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, "graphql_debug.log")


def mask_token(token: Optional[str]) -> str:
    """Return a safe masked representation of a secret token (never logs full value)."""
    t = (token or "").strip()
    if not t:
        return "<empty>"
    if len(t) <= 10:
        return f"*** (len={len(t)})"
    return f"{t[:4]}...{t[-4:]} (len={len(t)})"


def _log_gql_diag(message: str) -> None:
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] [graphql_client] {message}"
    print(line, flush=True)
    try:
        with open(_debug_log_path(), "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------

class GraphQLClientError(Exception):
    """Base exception for all GraphQL client errors."""


class GraphQLCancelledError(GraphQLClientError):
    """Raised when an import operation is cancelled via `cancel_check`."""


class GraphQLAuthError(GraphQLClientError):
    """Raised on HTTP 401/403 (missing, invalid, or expired Bearer token)."""

    def __init__(self, message: str, status_code: int = 401, body: str = "") -> None:
        super().__init__(message)
        self.status_code = status_code
        self.body = body


class GraphQLRateLimitError(GraphQLClientError):
    """Raised when HTTP 429 persists after all retry attempts."""

    def __init__(self, message: str, retry_after: Optional[float] = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class GraphQLTimeoutError(GraphQLClientError):
    """Raised when a request times out after all retry attempts."""


class GraphQLNetworkError(GraphQLClientError):
    """Raised on transport/network failures (DNS, connection reset, etc.)."""


class GraphQLHTTPError(GraphQLClientError):
    """Raised on unexpected non-2xx HTTP status codes."""

    def __init__(self, message: str, status_code: int, body: str = "") -> None:
        super().__init__(message)
        self.status_code = status_code
        self.body = body


class GraphQLResponseError(GraphQLClientError):
    """Raised when the response JSON is invalid or contains GraphQL errors."""

    def __init__(self, message: str, errors: Optional[List[Dict[str, Any]]] = None) -> None:
        super().__init__(message)
        self.errors = errors or []


# ---------------------------------------------------------------------------
# Default response paths (nested playlistV2 + legacy/flat collection)
# ---------------------------------------------------------------------------

DEFAULT_ITEMS_PATHS: Tuple[Tuple[str, ...], ...] = (
    ("data", "me", "library", "tracks", "items"),
    ("data", "playlistV2", "content", "items"),
    ("playlistV2", "content", "items"),
    ("data", "collection", "items"),
    ("collection", "items"),
    ("items",),
)

DEFAULT_TOTAL_COUNT_PATHS: Tuple[Tuple[str, ...], ...] = (
    ("data", "me", "library", "tracks", "totalCount"),
    ("data", "playlistV2", "content", "totalCount"),
    ("playlistV2", "content", "totalCount"),
    ("data", "collection", "totalCount"),
    ("collection", "totalCount"),
    ("totalCount",),
)


# ---------------------------------------------------------------------------
# Parser helpers
# ---------------------------------------------------------------------------

def _as_dict(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> List[Any]:
    return value if isinstance(value, list) else []


def _get_nested(obj: Any, path: Sequence[str], default: Any = None) -> Any:
    """Safely traverse nested dicts by key path."""
    cur = obj
    for key in path:
        if not isinstance(cur, dict):
            return default
        cur = cur.get(key)
        if cur is None:
            return default
    return cur


def _find_first_nested(
    obj: Any,
    paths: Sequence[Sequence[str]],
    expected_type: type,
) -> Any:
    """Return the first value matching `expected_type` across candidate paths."""
    for path in paths:
        val = _get_nested(obj, path)
        if isinstance(val, expected_type):
            return val
    return None


def _safe_int(value: Any, default: int = 0) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _pick_best_cover(sources: Any) -> str:
    """Return the URL of the highest-resolution cover image from `sources`.

    Supports `width`/`height` as well as `maxWidth`/`maxHeight`.
    """
    valid = [
        s for s in _as_list(sources)
        if isinstance(s, dict) and isinstance(s.get("url"), str) and s.get("url", "").strip()
    ]
    if not valid:
        return ""

    def _resolution_score(src: Dict[str, Any]) -> Tuple[int, int]:
        w = _safe_int(src.get("width") if src.get("width") is not None else src.get("maxWidth"), 0)
        h = _safe_int(src.get("height") if src.get("height") is not None else src.get("maxHeight"), 0)
        return (w * h, max(w, h))

    best = max(valid, key=_resolution_score)
    return str(best.get("url") or "").strip()


def _extract_track_candidates(item: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Return ordered candidate track-data dicts from a raw item.

    Priority:
    1. `itemV2 -> data` (primary playlistV2 dump branch)
    2. `itemV3 -> data` (fallback branch)
    3. `trackWrap -> data` (legacy/collection structure)
    4. `track` or the flat `item` itself
    """
    candidates: List[Dict[str, Any]] = []
    for path in (
        ("itemV2", "data"),
        ("itemV3", "data"),
        ("track", "data"),
        ("trackWrap", "data"),
        ("track",),
    ):
        node = _get_nested(item, path)
        if isinstance(node, dict) and node:
            candidates.append(node)

    if not candidates:
        candidates.append(item)
    return candidates


def _extract_title(candidates: Sequence[Dict[str, Any]]) -> str:
    for node in candidates:
        raw = node.get("name")
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
        trait_name = _get_nested(node, ("identityTrait", "name"))
        if isinstance(trait_name, str) and trait_name.strip():
            return trait_name.strip()
    return ""


def _extract_artists(candidates: Sequence[Dict[str, Any]]) -> str:
    for node in candidates:
        names: List[str] = []

        # Primary: artists.items[*].profile.name (or .name)
        for artist in _as_list(_get_nested(node, ("artists", "items"))):
            if not isinstance(artist, dict):
                continue
            name = _get_nested(artist, ("profile", "name")) or artist.get("name")
            if isinstance(name, str) and name.strip():
                names.append(name.strip())

        if names:
            return ", ".join(names)

        # Fallback: contributors.items[*].name (or .profile.name)
        for contrib in _as_list(_get_nested(node, ("contributors", "items"))):
            if not isinstance(contrib, dict):
                continue
            name = contrib.get("name") or _get_nested(contrib, ("profile", "name"))
            if isinstance(name, str) and name.strip():
                names.append(name.strip())

        if names:
            return ", ".join(names)

    return ""


def _extract_album(candidates: Sequence[Dict[str, Any]]) -> str:
    for node in candidates:
        album_name = _get_nested(node, ("albumOfTrack", "name"))
        if isinstance(album_name, str) and album_name.strip():
            return album_name.strip()
        parent_name = _get_nested(node, ("contentHierarchyParent", "identityTrait", "name"))
        if isinstance(parent_name, str) and parent_name.strip():
            return parent_name.strip()
        # Flat fallback
        flat_album = node.get("album")
        if isinstance(flat_album, str) and flat_album.strip():
            return flat_album.strip()
        if isinstance(flat_album, dict):
            nested_name = flat_album.get("name")
            if isinstance(nested_name, str) and nested_name.strip():
                return nested_name.strip()
    return ""


def _extract_cover_url(candidates: Sequence[Dict[str, Any]]) -> str:
    for node in candidates:
        # Primary: albumOfTrack.coverArt.sources
        sources = _get_nested(node, ("albumOfTrack", "coverArt", "sources"))
        cover = _pick_best_cover(sources)
        if cover:
            return cover

        # Fallback: visualIdentityTrait.squareCoverImage.image.data.sources
        v_sources = _get_nested(
            node,
            ("visualIdentityTrait", "squareCoverImage", "image", "data", "sources"),
        )
        cover = _pick_best_cover(v_sources)
        if cover:
            return cover

        # Additional fallback if coverArt.sources is directly on track or parent
        parent_sources = _get_nested(
            node,
            ("contentHierarchyParent", "visualIdentityTrait", "squareCoverImage", "image", "data", "sources"),
        )
        cover = _pick_best_cover(parent_sources)
        if cover:
            return cover

        flat_cover = node.get("cover_url")
        if isinstance(flat_cover, str) and flat_cover.strip():
            return flat_cover.strip()
    return ""


def _extract_duration_ms(candidates: Sequence[Dict[str, Any]]) -> int:
    for node in candidates:
        # Primary: trackDuration.totalMilliseconds
        total_ms = _get_nested(node, ("trackDuration", "totalMilliseconds"))
        if total_ms is not None:
            ms = _safe_int(total_ms, -1)
            if ms >= 0:
                return ms

        # Fallback: duration.seconds * 1000 + nanoSeconds // 1_000_000
        dur = _as_dict(node.get("duration"))
        if dur and (dur.get("seconds") is not None or dur.get("nanoSeconds") is not None):
            seconds = _safe_int(dur.get("seconds"), 0)
            nanos = _safe_int(
                dur.get("nanoSeconds") if dur.get("nanoSeconds") is not None else dur.get("nanos"),
                0,
            )
            ms = seconds * 1000 + nanos // 1_000_000
            if ms >= 0:
                return ms

        # Flat fallback
        flat_ms = node.get("duration_ms")
        if flat_ms is not None:
            ms = _safe_int(flat_ms, -1)
            if ms >= 0:
                return ms
    return 0


def _extract_uri(candidates: Sequence[Dict[str, Any]], item: Dict[str, Any]) -> str:
    for node in candidates:
        uri = node.get("uri")
        if isinstance(uri, str) and uri.strip():
            return uri.strip()
    top_uri = item.get("uri")
    if isinstance(top_uri, str) and top_uri.strip():
        return top_uri.strip()
    return ""


def parse_track_item(item: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Parse a single raw item into a normalized track dict.

    Supports:
    - `itemV2 -> data` (with fallback to `itemV3 -> data`)
    - `trackWrap -> data`
    - flat track dicts

    Returns `None` if the item does not contain valid track data.
    """
    if not isinstance(item, dict):
        return None

    candidates = _extract_track_candidates(item)
    title = _extract_title(candidates)
    uri = _extract_uri(candidates, item)
    if not title and not uri:
        return None

    return {
        "title": title,
        "artist": _extract_artists(candidates),
        "album": _extract_album(candidates),
        "cover_url": _extract_cover_url(candidates),
        "duration_ms": _extract_duration_ms(candidates),
        "uri": uri,
    }


def _extract_items_from_payload(
    payload: Dict[str, Any],
    items_path: Optional[Sequence[str]] = None,
) -> List[Any]:
    if items_path is not None:
        val = _get_nested(payload, items_path)
        return val if isinstance(val, list) else []
    found = _find_first_nested(payload, DEFAULT_ITEMS_PATHS, list)
    return found if isinstance(found, list) else []


def _extract_total_count_from_payload(
    payload: Dict[str, Any],
    total_count_path: Optional[Sequence[str]] = None,
) -> Optional[int]:
    if total_count_path is not None:
        raw = _get_nested(payload, total_count_path)
        if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
            return raw
        return None
    for path in DEFAULT_TOTAL_COUNT_PATHS:
        raw = _get_nested(payload, path)
        if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
            return raw
    return None


def parse_tracks_response(
    response_data: Union[Dict[str, Any], Iterable[Dict[str, Any]]],
    items_path: Optional[Sequence[str]] = None,
) -> List[Dict[str, Any]]:
    """Convert a GraphQL JSON response (or iterable of raw items) into normalized tracks.

    When `items_path` is omitted, automatically detects `playlistV2.content.items`,
    `collection.items`, or top-level `items`.

    Each returned dictionary has the keys:
        `title`, `artist`, `album`, `cover_url`, `duration_ms`, `uri`.
    """
    if isinstance(response_data, dict):
        raw_items: Any = _extract_items_from_payload(response_data, items_path=items_path)
    else:
        raw_items = response_data

    if not isinstance(raw_items, Iterable) or isinstance(raw_items, (str, bytes)):
        return []

    tracks: List[Dict[str, Any]] = []
    for item in raw_items:
        parsed = parse_track_item(item)
        if parsed is not None:
            tracks.append(parsed)
    return tracks


# ---------------------------------------------------------------------------
# GraphQL Persisted Query Client
# ---------------------------------------------------------------------------

class GraphQLPersistedClient:
    """HTTP client for GraphQL endpoints using Persisted Queries (`sha256Hash`)."""

    def __init__(
        self,
        endpoint_url: str,
        bearer_token: str,
        operation_name: str,
        sha256_hash: str,
        *,
        method: str = "POST",
        timeout: float = 15.0,
        max_retries: int = 3,
        backoff_factor: float = 1.0,
        max_retry_wait: float = 30.0,
        persisted_query_version: int = 1,
        extra_headers: Optional[Dict[str, str]] = None,
        session: Optional[requests.Session] = None,
    ) -> None:
        if not endpoint_url or not endpoint_url.strip():
            raise ValueError("endpoint_url must be a non-empty URL.")
        if not bearer_token or not bearer_token.strip():
            raise ValueError("bearer_token must be a non-empty string.")
        if not operation_name or not operation_name.strip():
            raise ValueError("operation_name must be a non-empty string.")
        if not sha256_hash or not sha256_hash.strip():
            raise ValueError("sha256_hash must be a non-empty string.")

        method_upper = method.strip().upper()
        if method_upper not in ("POST", "GET"):
            raise ValueError("method must be 'POST' or 'GET'.")

        self.endpoint_url = endpoint_url.strip()
        self.operation_name = operation_name.strip()
        self.sha256_hash = sha256_hash.strip()
        self.method = method_upper
        self.timeout = float(timeout)
        self.max_retries = max(0, int(max_retries))
        self.backoff_factor = max(0.0, float(backoff_factor))
        self.max_retry_wait = max(0.0, float(max_retry_wait))
        self.persisted_query_version = int(persisted_query_version)

        self._owns_session = session is None
        self._masked_token = mask_token(bearer_token)
        self._session = session or requests.Session()
        self._session.headers.update(
            {
                "Authorization": f"Bearer {bearer_token.strip()}",
                "Accept": "application/json",
                "Content-Type": "application/json",
            }
        )
        if extra_headers:
            for hk, hv in extra_headers.items():
                if isinstance(hk, str) and isinstance(hv, str) and hk.lower() != "authorization":
                    self._session.headers[hk] = hv

    def __enter__(self) -> "GraphQLPersistedClient":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def close(self) -> None:
        """Close the underlying HTTP session if owned by this client."""
        if self._owns_session:
            self._session.close()

    def _build_extensions(self) -> Dict[str, Any]:
        return {
            "persistedQuery": {
                "version": self.persisted_query_version,
                "sha256Hash": self.sha256_hash,
            }
        }

    def _parse_retry_after(self, response: requests.Response, attempt: int) -> float:
        header = response.headers.get("Retry-After")
        if header is not None:
            try:
                delay = max(0.0, float(header))
                return min(delay, self.max_retry_wait)
            except ValueError:
                pass
        return min(self.backoff_factor * (2 ** attempt), self.max_retry_wait)

    def _sleep_cancellable(
        self,
        seconds: float,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> None:
        if seconds <= 0:
            if cancel_check and cancel_check():
                raise GraphQLCancelledError("Import cancelled by user.")
            return
        deadline = time.monotonic() + seconds
        while True:
            if cancel_check and cancel_check():
                raise GraphQLCancelledError("Import cancelled by user.")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(0.2, remaining))

    def execute(
        self,
        variables: Optional[Dict[str, Any]] = None,
        *,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> Dict[str, Any]:
        """Execute a single persisted GraphQL request with retry & error handling."""
        vars_dict = dict(variables or {})
        extensions = self._build_extensions()
        last_retry_after: Optional[float] = None

        for attempt in range(self.max_retries + 1):
            if cancel_check and cancel_check():
                raise GraphQLCancelledError("Import cancelled by user.")

            try:
                if self.method == "POST":
                    payload = {
                        "operationName": self.operation_name,
                        "variables": vars_dict,
                        "extensions": extensions,
                    }
                    response = self._session.post(
                        self.endpoint_url,
                        json=payload,
                        timeout=self.timeout,
                    )
                else:
                    params = {
                        "operationName": self.operation_name,
                        "variables": json.dumps(vars_dict, separators=(",", ":")),
                        "extensions": json.dumps(extensions, separators=(",", ":")),
                    }
                    response = self._session.get(
                        self.endpoint_url,
                        params=params,
                        timeout=self.timeout,
                    )
            except requests.Timeout as exc:
                if attempt < self.max_retries:
                    self._sleep_cancellable(
                        min(self.backoff_factor * (2 ** attempt), self.max_retry_wait),
                        cancel_check=cancel_check,
                    )
                    continue
                raise GraphQLTimeoutError(
                    f"Request to {self.endpoint_url} timed out after {self.timeout}s."
                ) from exc
            except requests.RequestException as exc:
                if attempt < self.max_retries:
                    self._sleep_cancellable(
                        min(self.backoff_factor * (2 ** attempt), self.max_retry_wait),
                        cancel_check=cancel_check,
                    )
                    continue
                raise GraphQLNetworkError(f"Network error during GraphQL request: {exc}") from exc

            status = response.status_code

            if status in (401, 403):
                body_snippet = (response.text or "").strip()[:400]
                hdr_keys = sorted(
                    k for k in self._session.headers.keys() if isinstance(k, str)
                )
                has_client_tok = any(k.lower() == "client-token" for k in hdr_keys)
                _log_gql_diag(
                    f"HTTP {status} on {self.method} {self.endpoint_url} | "
                    f"op={self.operation_name} | sha256={self.sha256_hash} | "
                    f"token={self._masked_token} | has_client_token={has_client_tok} | "
                    f"headers={hdr_keys} | body={body_snippet!r}"
                )
                detail = f" — {body_snippet[:140]}" if body_snippet else ""
                raise GraphQLAuthError(
                    f"Authentication failed (HTTP {status}){detail}",
                    status_code=status,
                    body=body_snippet,
                )

            if status == 429:
                wait_s = self._parse_retry_after(response, attempt)
                last_retry_after = wait_s
                if attempt < self.max_retries:
                    self._sleep_cancellable(wait_s, cancel_check=cancel_check)
                    continue
                raise GraphQLRateLimitError(
                    f"Rate limited by server (HTTP 429) after {self.max_retries + 1} attempts.",
                    retry_after=last_retry_after,
                )

            if 500 <= status < 600:
                if attempt < self.max_retries:
                    self._sleep_cancellable(
                        min(self.backoff_factor * (2 ** attempt), self.max_retry_wait),
                        cancel_check=cancel_check,
                    )
                    continue
                raise GraphQLHTTPError(
                    f"Server error (HTTP {status}) from {self.endpoint_url}.",
                    status_code=status,
                    body=response.text[:500],
                )

            if status < 200 or status >= 300:
                raise GraphQLHTTPError(
                    f"Unexpected HTTP status {status} from {self.endpoint_url}.",
                    status_code=status,
                    body=response.text[:500],
                )

            try:
                body = response.json()
            except ValueError as exc:
                raise GraphQLResponseError(
                    f"Invalid JSON response from {self.endpoint_url}: {exc}"
                ) from exc

            if not isinstance(body, dict):
                raise GraphQLResponseError("GraphQL response root must be a JSON object.")

            errors = body.get("errors")
            if errors and not body.get("data"):
                first_msg = (
                    errors[0].get("message", "Unknown GraphQL error")
                    if isinstance(errors, list) and isinstance(errors[0], dict)
                    else str(errors)
                )
                raise GraphQLResponseError(
                    f"GraphQL error: {first_msg}",
                    errors=errors if isinstance(errors, list) else [],
                )

            return body

        raise GraphQLRateLimitError("Request failed after exhausting retries.", retry_after=last_retry_after)

    def fetch_page(
        self,
        offset: int = 0,
        limit: int = 50,
        extra_variables: Optional[Dict[str, Any]] = None,
        *,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> Dict[str, Any]:
        """Fetch a single paginated page using `offset` and `limit`."""
        if offset < 0:
            raise ValueError("offset must be >= 0.")
        if limit <= 0:
            raise ValueError("limit must be > 0.")

        variables: Dict[str, Any] = dict(extra_variables or {})
        variables["offset"] = offset
        variables["limit"] = limit
        return self.execute(variables, cancel_check=cancel_check)

    def fetch_all_raw(
        self,
        *,
        limit: int = 50,
        start_offset: int = 0,
        max_items: Optional[int] = None,
        extra_variables: Optional[Dict[str, Any]] = None,
        items_path: Optional[Sequence[str]] = None,
        total_count_path: Optional[Sequence[str]] = None,
        on_progress: Optional[Callable[[int, Optional[int]], None]] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
        page_delay: float = 0.0,
    ) -> List[Dict[str, Any]]:
        """Automatically paginate through all pages and return raw item dicts.

        Does NOT stop early when `totalCount` is inaccurate or smaller than the
        actual dataset. Instead, stops cleanly when:
        - `cancel_check()` returns True (raises `GraphQLCancelledError`),
        - an empty `items` page is returned,
        - a page contains only URIs that have already been seen (prevents infinite loops), or
        - `max_items` (if specified) is reached.
        """
        if limit <= 0:
            raise ValueError("limit must be > 0.")
        if start_offset < 0:
            raise ValueError("start_offset must be >= 0.")

        all_items: List[Dict[str, Any]] = []
        seen_uris: Set[str] = set()
        offset = start_offset
        total_count: Optional[int] = None

        while True:
            if cancel_check and cancel_check():
                raise GraphQLCancelledError("Import cancelled by user.")

            page_limit = limit
            if max_items is not None:
                remaining = max_items - len(all_items)
                if remaining <= 0:
                    break
                page_limit = min(limit, remaining)

            payload = self.fetch_page(
                offset=offset,
                limit=page_limit,
                extra_variables=extra_variables,
                cancel_check=cancel_check,
            )

            if total_count is None:
                total_count = _extract_total_count_from_payload(
                    payload,
                    total_count_path=total_count_path,
                )

            items = _extract_items_from_payload(payload, items_path=items_path)
            if not items:
                break

            page_new_items: List[Dict[str, Any]] = []
            page_had_uris = False
            page_new_uris = 0

            for raw_item in items:
                if not isinstance(raw_item, dict):
                    continue
                uri = _extract_uri(_extract_track_candidates(raw_item), raw_item)
                if uri:
                    page_had_uris = True
                    if uri in seen_uris:
                        continue
                    seen_uris.add(uri)
                    page_new_uris += 1
                page_new_items.append(raw_item)

            # Stop explicitly if the server repeated only previously seen URIs
            if page_had_uris and page_new_uris == 0:
                break

            if not page_new_items:
                break

            all_items.extend(page_new_items)
            offset += len(items)

            if on_progress is not None:
                reported_total = (
                    max(total_count, len(all_items))
                    if total_count is not None
                    else None
                )
                on_progress(len(all_items), reported_total)

            if max_items is not None and len(all_items) >= max_items:
                all_items = all_items[:max_items]
                break

            if page_delay > 0:
                self._sleep_cancellable(page_delay, cancel_check=cancel_check)

        return all_items

    def fetch_all_tracks(
        self,
        *,
        limit: int = 50,
        start_offset: int = 0,
        max_items: Optional[int] = None,
        extra_variables: Optional[Dict[str, Any]] = None,
        items_path: Optional[Sequence[str]] = None,
        total_count_path: Optional[Sequence[str]] = None,
        on_progress: Optional[Callable[[int, Optional[int]], None]] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
        page_delay: float = 0.0,
    ) -> List[Dict[str, Any]]:
        """Fetch all pages and return normalized track dictionaries."""
        raw_items = self.fetch_all_raw(
            limit=limit,
            start_offset=start_offset,
            max_items=max_items,
            extra_variables=extra_variables,
            items_path=items_path,
            total_count_path=total_count_path,
            on_progress=on_progress,
            cancel_check=cancel_check,
            page_delay=page_delay,
        )
        return parse_tracks_response(raw_items)


# ---------------------------------------------------------------------------
# UI Import Adapter
# ---------------------------------------------------------------------------

def import_from_bearer_token(
    endpoint_url: str,
    bearer_token: str,
    operation_name: str,
    sha256_hash: str,
    *,
    extra_variables: Optional[Dict[str, Any]] = None,
    limit: int = 50,
    method: str = "POST",
    timeout: float = 15.0,
    max_retries: int = 3,
    page_delay: float = 0.0,
    extra_headers: Optional[Dict[str, str]] = None,
    on_progress: Optional[Callable[[int, Optional[int]], None]] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
    session: Optional[requests.Session] = None,
) -> List[Dict[str, Any]]:
    """High-level adapter for plugging persisted GraphQL import into the player UI.

    Args:
        endpoint_url: GraphQL API endpoint URL.
        bearer_token: OAuth / Bearer access token.
        operation_name: Persisted query `operationName`.
        sha256_hash: Persisted query `sha256Hash`.
        extra_variables: Optional GraphQL variables (e.g. `{"uri": "..."}`) merged
            with `offset` and `limit`.
        limit: Page size per request.
        method: HTTP method (`"POST"` or `"GET"`).
        timeout: Per-request timeout in seconds.
        max_retries: Retry attempts for 429 / 5xx / transient network errors.
        page_delay: Optional delay in seconds between paginated requests.
        extra_headers: Optional additional HTTP headers.
        on_progress: Optional callback `(fetched_count, total_count_or_none)`.
        cancel_check: Optional callable returning `True` to abort import cleanly
            (raises `GraphQLCancelledError`).
        session: Optional preconfigured `requests.Session` (useful for testing/DI).

    Returns:
        List of normalized track dicts with keys:
        `title`, `artist`, `album`, `cover_url`, `duration_ms`, `uri`.
    """
    with GraphQLPersistedClient(
        endpoint_url=endpoint_url,
        bearer_token=bearer_token,
        operation_name=operation_name,
        sha256_hash=sha256_hash,
        method=method,
        timeout=timeout,
        max_retries=max_retries,
        extra_headers=extra_headers,
        session=session,
    ) as client:
        return client.fetch_all_tracks(
            limit=limit,
            extra_variables=extra_variables,
            on_progress=on_progress,
            cancel_check=cancel_check,
            page_delay=page_delay,
        )
