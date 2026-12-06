import random
import time
from json import JSONDecodeError
from typing import cast

import httpx
import valkey
from curl_cffi.const import CurlHttpVersion
from curl_cffi.requests.impersonate import BrowserTypeLiteral
from httpx_curl_cffi import AsyncCurlTransport, CurlTransport
from loguru import logger

from eddrit.config import PROXY, VALKEY_URL
from eddrit.constants import REDDIT_GQL_API_URL_HOST
from eddrit.exceptions import (
    ContentCannotBeViewedError,
    RateLimitedError,
    SubredditNotFoundError,
    UserBlockedError,
    UserNotFoundError,
    UserSuspendedError,
    WikiPageNotFoundError,
)

# Reddit blocks the TLS/HTTP2 fingerprints of Chrome, Edge, Firefox and
# Opera clients, but serves Safari ones (probes from redlib, November
# 2026). Only Safari profiles are kept, and the profile is rotated when
# Reddit serves its network-security block page.
IMPERSONATE_PROFILES: tuple[BrowserTypeLiteral, ...] = (
    "safari260",
    "safari2601",
    "safari184",
    "safari180",
)

# Minimum delay between two rotations, so a path Reddit blocks for
# every browser does not rotate the profile on each request (redlib
# leaves a blocked fingerprint out for 6 hours).
_ROTATION_COOLDOWN_SECONDS = 600

# The current profile and the last rotation time are shared between all
# workers via valkey, so the cooldown is global and all workers rotate
# (and catch up on rotations done by other workers) together.
_valkey_key_version = "1"
_valkey_connection_pool = valkey.ConnectionPool.from_url(url=VALKEY_URL)
_valkey_rotation_lock_key = f"impersonate_rotation_lock_v{_valkey_key_version}"
_valkey_profile_key = f"impersonate_profile_v{_valkey_key_version}"
_valkey_last_rotation_key = f"impersonate_last_rotation_v{_valkey_key_version}"


def _pick_profile(exclude: str | None = None) -> BrowserTypeLiteral:
    profiles = [
        profile for profile in IMPERSONATE_PROFILES if profile != exclude
    ] or IMPERSONATE_PROFILES
    # random.choice's Sequence[str] overload wins over the literals one
    return cast(BrowserTypeLiteral, random.choice(profiles))  # noqa: S311


def _get_shared_profile() -> BrowserTypeLiteral:
    """Get the impersonation profile shared between workers from valkey."""
    valkey_client = valkey.Valkey(connection_pool=_valkey_connection_pool)
    profile: bytes | None = valkey_client.get(_valkey_profile_key)  # type: ignore
    if profile is not None:
        return cast(BrowserTypeLiteral, profile.decode())
    # First worker to run: pick a profile and share it with the others
    profile_name = _pick_profile()
    valkey_client.set(_valkey_profile_key, profile_name)
    return profile_name


class _SwappableAsyncTransport(httpx.AsyncBaseTransport):
    """
    Async transport whose underlying curl-cffi transport can be swapped.

    Needed as the impersonation profile is fixed at curl transport
    creation, so rotating the profile means replacing the transport.

    Requests to the Reddit GraphQL host are routed to a dedicated
    HTTP/1.1 transport, as Reddit answers that host with 403 over
    HTTP/2. All requests go through the configured proxy, if any: it
    must be set on the transports themselves, as httpx ignores its
    proxy argument when a custom transport is given.
    """

    def __init__(self, profile: BrowserTypeLiteral, proxy: str | None) -> None:
        self.profile = profile
        self._proxy = proxy
        self._transport = self._build_transport(profile)
        self._gql_transport = self._build_transport(profile, gql=True)

    def _build_transport(
        self, profile: BrowserTypeLiteral, gql: bool = False
    ) -> AsyncCurlTransport:
        return AsyncCurlTransport(
            impersonate=profile,
            default_headers=True,
            http_version=CurlHttpVersion.V1_1 if gql else None,
            proxy=self._proxy,
        )

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == REDDIT_GQL_API_URL_HOST:
            return await self._gql_transport.handle_async_request(request)
        return await self._transport.handle_async_request(request)

    def swap(self, profile: BrowserTypeLiteral) -> None:
        """Swap the underlying transports to impersonate another profile."""
        logger.info(f"Swapping curl-cffi impersonation profile to {profile}")
        self.profile = profile
        self._transport = self._build_transport(profile)
        self._gql_transport = self._build_transport(profile, gql=True)

    async def aclose(self) -> None:
        await self._transport.aclose()
        await self._gql_transport.aclose()


_async_transport: _SwappableAsyncTransport | None = None


def get_httpx_transport() -> httpx.BaseTransport:
    """
    Get an HTTPX transport with fingerprint impersonation, going through
    the configured proxy if any.
    """
    return CurlTransport(
        impersonate=_get_shared_profile(), default_headers=True, proxy=PROXY
    )


def get_httpx_async_transport() -> httpx.AsyncBaseTransport:
    """
    Get the shared HTTPX async transport with fingerprint impersonation,
    going through the configured proxy if any.
    """
    global _async_transport
    if _async_transport is None:
        _async_transport = _SwappableAsyncTransport(_get_shared_profile(), PROXY)
    return _async_transport


def rotate_impersonate_profile() -> bool:
    """
    Rotate the impersonation profile on a Reddit network-security block.

    The current profile and last rotation time are shared between all
    workers via valkey. If another worker already rotated, this worker
    only catches up by swapping its local transport. The next OAuth
    login will use the new profile too, as it reads the shared one.

    Returns True if the local transport now uses a new profile.
    """
    valkey_client = valkey.Valkey(connection_pool=_valkey_connection_pool)
    with valkey_client.lock(_valkey_rotation_lock_key, timeout=20, blocking_timeout=5):
        shared_profile = _get_shared_profile()
        local_profile = (
            _async_transport.profile if _async_transport is not None else shared_profile
        )

        if shared_profile != local_profile:
            # Another worker rotated after we last checked: catch up on it
            # without touching the shared rotation time.
            new_profile = shared_profile
        else:
            now = time.time()
            last_rotation_raw: bytes | None = valkey_client.get(  # type: ignore
                _valkey_last_rotation_key
            )
            last_rotation = float(last_rotation_raw or 0)
            if now - last_rotation < _ROTATION_COOLDOWN_SECONDS:
                return False
            new_profile = _pick_profile(exclude=shared_profile)
            valkey_client.set(_valkey_profile_key, new_profile)
            valkey_client.set(_valkey_last_rotation_key, now)

    logger.info(f"Rotating curl-cffi impersonation profile to {new_profile}")
    if _async_transport is not None and _async_transport.profile != new_profile:
        _async_transport.swap(new_profile)
    return True


async def raise_if_content_is_not_available(api_res: httpx.Response) -> None:
    """Response hook: raise if Reddit content is unavailable (banned, private etc.)."""
    await api_res.aread()

    request_path = str(api_res.request.url.path)
    is_user_path = "/user/" in request_path
    is_subreddit_path = "/r/" in request_path
    has_json = not request_path.endswith(".rss") and api_res.request.method != "HEAD"

    # Rate-limit: HTML 403 blocked page (applies to all requests)
    if api_res.status_code == 403 and "blocked by network security" in api_res.text:
        # Rotate the browser fingerprint, like redlib does when Reddit
        # serves this page to the current one.
        rotate_impersonate_profile()
        raise RateLimitedError()

    # Parse JSON body when applicable (not a list)
    json_dict_body: dict = {}
    if has_json:
        try:
            parsed = api_res.json()
        except JSONDecodeError:
            logger.exception(
                "Cannot parse JSON from response with status code {api_status_code}"
                " and content {api_content}",
                api_status_code=api_res.status_code,
                api_content=api_res.text,
            )
            raise
        if isinstance(parsed, dict):
            json_dict_body = parsed

    # User-specific checks
    if is_user_path and api_res.status_code == 404:
        raise UserNotFoundError(api_res.status_code)
    if is_user_path and json_dict_body.get("data", {}).get("is_suspended", False):
        raise UserSuspendedError(api_res.status_code)
    if is_user_path and json_dict_body.get("data", {}).get("is_blocked", False):
        raise UserBlockedError(api_res.status_code)

    # Wiki page not found
    if api_res.status_code == 404 and json_dict_body.get("reason") == "PAGE_NOT_FOUND":
        raise WikiPageNotFoundError(status_code=api_res.status_code)

    # Banned subreddit
    if api_res.status_code == 404 and json_dict_body.get("reason") == "banned":
        raise ContentCannotBeViewedError(api_res.status_code, "banned")

    # Quarantined/private/gated
    if api_res.status_code == 403 and (reason := json_dict_body.get("reason")):
        raise ContentCannotBeViewedError(api_res.status_code, reason)

    # Subreddit-specific not-found checks
    if (
        is_subreddit_path
        and api_res.status_code == 302
        and "search" in api_res.headers.get("location", "")
    ):
        raise SubredditNotFoundError(status_code=404)

    if (
        is_subreddit_path
        and len(api_res.history) > 0
        and api_res.history[0].status_code != 200
    ):
        raise SubredditNotFoundError(status_code=api_res.status_code)

    if is_subreddit_path and json_dict_body.get("error") == 404:
        raise SubredditNotFoundError(status_code=api_res.status_code)
