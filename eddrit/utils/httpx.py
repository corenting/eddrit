import random
import time
from json import JSONDecodeError

import httpx
from httpx_curl_cffi import AsyncCurlTransport, CurlTransport
from loguru import logger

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
IMPERSONATE_PROFILES = [
    "safari260",
    "safari2601",
    "safari184",
    "safari180",
]

# Minimum delay between two rotations, so a path Reddit blocks for
# every browser does not rotate the profile on each request (redlib
# leaves a blocked fingerprint out for 6 hours).
_ROTATION_COOLDOWN_SECONDS = 600


class _Impersonation:
    """Current curl-cffi impersonation profile, rotatable on Reddit block."""

    def __init__(self) -> None:
        self.profile_index = random.randrange(  # noqa: S311
            len(IMPERSONATE_PROFILES)
        )
        self.last_rotation: float | None = None

    @property
    def profile(self) -> str:
        return IMPERSONATE_PROFILES[self.profile_index]

    def rotate(self) -> bool:
        """
        Switch to another profile, unless on rotation cooldown.

        Returns True if the profile was rotated.
        """
        now = time.monotonic()
        if (
            self.last_rotation is not None
            and now - self.last_rotation < _ROTATION_COOLDOWN_SECONDS
        ):
            return False
        self.last_rotation = now
        offset = random.randint(  # noqa: S311
            1, len(IMPERSONATE_PROFILES) - 1
        )
        self.profile_index = (self.profile_index + offset) % len(
            IMPERSONATE_PROFILES
        )
        logger.info(f"Rotated curl-cffi impersonation profile to {self.profile}")
        return True


class _SwappableAsyncTransport(httpx.AsyncBaseTransport):
    """
    Async transport whose underlying curl-cffi transport can be swapped.

    Needed as the impersonation profile is fixed at curl transport
    creation, so rotating the profile means replacing the transport.
    """

    def __init__(self, profile: str) -> None:
        self._transport = AsyncCurlTransport(impersonate=profile, default_headers=True)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return await self._transport.handle_async_request(request)

    def swap(self, transport: httpx.AsyncBaseTransport) -> None:
        self._transport = transport

    async def aclose(self) -> None:
        await self._transport.aclose()


_impersonation = _Impersonation()
_async_transport: _SwappableAsyncTransport | None = None


def get_httpx_transport() -> httpx.BaseTransport:
    """Get an HTTPX transport with fingerprint impersonation."""
    return CurlTransport(impersonate=_impersonation.profile, default_headers=True)


def get_httpx_async_transport() -> httpx.AsyncBaseTransport:
    """Get the shared HTTPX async transport with fingerprint impersonation."""
    global _async_transport
    if _async_transport is None:
        _async_transport = _SwappableAsyncTransport(_impersonation.profile)
    return _async_transport


def rotate_impersonate_profile() -> bool:
    """
    Rotate the impersonation profile on a Reddit network-security block.

    The next OAuth login will use the new profile, and the shared async
    transport of the app is swapped to use it immediately.

    Returns True if the profile was rotated.
    """
    if not _impersonation.rotate():
        return False
    if _async_transport is not None:
        _async_transport.swap(
            AsyncCurlTransport(
                impersonate=_impersonation.profile, default_headers=True
            )
        )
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
