"""
The Reddit client used by the application: dispatches each call to the
first backend implementing the needed capability protocol, falling back
to the next one on error.

Backends are ordered: the OAuth2 mobile backend is tried first, and the
GraphQL backend follows for the calls it serves. Post pages with
comments, comment trees and wiki pages are GraphQL-only: Reddit blocks
those JSON paths for the anonymous app token whatever the client, so
the OAuth2 backend does not implement them (as redlib found, see the
default endpoint orders in its backends/mod.rs). All backends share the
same httpx client, so they share the OAuth identity headers, cookies
and transport.
"""

import typing
from collections.abc import Callable, Coroutine, Iterable

import httpx
from loguru import logger

from eddrit import models
from eddrit.exceptions import ContentCannotBeViewedError, RateLimitedError
from eddrit.reddit.backend_protocols import (
    CommentsTreeProtocol,
    PostsListingProtocol,
    PostWithCommentsProtocol,
    RssFeedProtocol,
    SearchProtocol,
    SubredditInfoProtocol,
    UserInfoProtocol,
    WikiProtocol,
)
from eddrit.reddit.graphql_backend import GraphQLBackend
from eddrit.reddit.oauth2_backend import OAuth2MobileBackend

Backend = OAuth2MobileBackend | GraphQLBackend

# Errors meaning the backend cannot serve the call, and the next backend
# should be tried: transport failures, undecodable responses, Reddit
# blocking the path for this backend, and rate-limits and network-security
# blocks, as the next backend may reach Reddit on another endpoint with
# its own limits. Definitive answers (not found, banned, suspended...)
# are real answers: they are raised as-is, without fallback.
_FALLBACK_EXCEPTIONS: tuple[type[Exception], ...] = (
    httpx.HTTPError,
    ContentCannotBeViewedError,
    RateLimitedError,
)


class RedditClient:
    """
    Reddit client dispatching calls to its backends, with fallback.

    For each call, the backends implementing the needed protocol are
    tried in order: the first one wins, and the next ones only serve
    the call if the previous ones errored.
    """

    def __init__(
        self,
        http_client: httpx.AsyncClient,
        backends: typing.Sequence[Backend] | None = None,
    ) -> None:
        if backends is None:
            backends = [
                OAuth2MobileBackend(http_client),
                GraphQLBackend(http_client),
            ]
        self._backends = list(backends)

    async def _dispatch[BackendProtocol, Result](
        self,
        protocol: type[BackendProtocol],
        call: Callable[[BackendProtocol], Coroutine[typing.Any, typing.Any, Result]],
    ) -> Result:
        """
        Run the call on the backends implementing the protocol, in order,
        falling back to the next ones on fallback-eligible errors.

        The call is a callable taking a backend implementing the
        protocol, so it is fully typed: the compiler checks it only
        uses what the protocol provides.
        """
        candidates = [
            backend for backend in self._backends if isinstance(backend, protocol)
        ]
        if not candidates:
            raise NotImplementedError(f"No backend implements {protocol.__name__}")

        # All candidates but the last one fall back to the next on
        # error; the last one is awaited directly so its error is raised.
        for index, backend in enumerate(candidates[:-1]):
            try:
                return await call(backend)  # type: ignore[call-issue]
            except _FALLBACK_EXCEPTIONS as exc:
                next_backend = candidates[index + 1]
                logger.warning(
                    f"{backend.__class__.__name__} raised {exc!r} while serving "
                    f"a call of {protocol.__name__}, trying "
                    f"{next_backend.__class__.__name__}"
                )
        return await call(typing.cast(BackendProtocol, candidates[-1]))

    async def get_frontpage_information(self) -> models.Subreddit:
        return models.Subreddit(
            title="Popular",
            show_thumbnails=True,
            public_description=None,
            name="popular",
            over18=False,
            icon_url=None,
            wiki_enabled=False,
        )

    async def get_subreddit_information(self, subreddit_name: str) -> models.Subreddit:
        """
        Get information about a subreddit
        """
        if subreddit_name == "all":
            return models.Subreddit(
                title=subreddit_name,
                name=subreddit_name,
                show_thumbnails=True,
                public_description=None,
                over18=False,
                icon_url=None,
                wiki_enabled=False,
            )
        elif subreddit_name == "popular":
            return await self.get_frontpage_information()

        return await self._dispatch(
            SubredditInfoProtocol,
            lambda backend: backend.get_subreddit_information(subreddit_name),
        )

    async def get_user_information(self, name: str) -> models.User:
        return await self._dispatch(
            UserInfoProtocol, lambda backend: backend.get_user_information(name)
        )

    async def get_subreddit_or_user_posts(
        self,
        subreddit_or_username: str,
        pagination: models.Pagination,
        sorting_mode: models.SubredditSortingMode | models.UserSortingMode,
        sorting_period: models.SubredditSortingPeriod,
        is_user: bool,
    ) -> tuple[list[models.Post | models.PostComment], models.Pagination]:
        return await self._dispatch(
            PostsListingProtocol,
            lambda backend: backend.get_subreddit_or_user_posts(
                subreddit_or_username,
                pagination,
                sorting_mode,
                sorting_period,
                is_user,
            ),
        )

    async def search_posts(self, input_text: str) -> list[models.Post]:
        return await self._dispatch(
            SearchProtocol, lambda backend: backend.search_posts(input_text)
        )

    async def search_subreddits(self, input_text: str) -> list[models.Subreddit]:
        return await self._dispatch(
            SearchProtocol, lambda backend: backend.search_subreddits(input_text)
        )

    async def get_subreddit_or_user_rss_feed(
        self,
        subreddit_or_username: str,
        pagination: models.Pagination,
        sorting_mode: models.SubredditSortingMode | models.UserSortingMode,
        sorting_period: models.SubredditSortingPeriod,
        is_user: bool,
        eddrit_instance_scheme_and_netloc: str,
    ) -> str:
        return await self._dispatch(
            RssFeedProtocol,
            lambda backend: backend.get_subreddit_or_user_rss_feed(
                subreddit_or_username,
                pagination,
                sorting_mode,
                sorting_period,
                is_user,
                eddrit_instance_scheme_and_netloc,
            ),
        )

    async def get_post_rss(
        self,
        subreddit_or_username: str,
        post_id: str,
        eddrit_instance_scheme_and_netloc: str,
        is_user: bool,
    ) -> str:
        return await self._dispatch(
            RssFeedProtocol,
            lambda backend: backend.get_post_rss(
                subreddit_or_username,
                post_id,
                eddrit_instance_scheme_and_netloc,
                is_user,
            ),
        )

    async def get_post(
        self,
        subreddit_or_username: str,
        post_id: str,
        is_user: bool,
        comment_sort: models.CommentSortingMode = models.CommentSortingMode.BEST,
    ) -> models.PostWithComments:
        return await self._dispatch(
            PostWithCommentsProtocol,
            lambda backend: backend.get_post(
                subreddit_or_username, post_id, is_user, comment_sort
            ),
        )

    async def get_comments(
        self,
        subreddit: str,
        post_id: str,
        comment_id: str,
        comment_sort: models.CommentSortingMode = models.CommentSortingMode.BEST,
    ) -> Iterable[models.PostComment | models.PostCommentShowMore]:
        return await self._dispatch(
            CommentsTreeProtocol,
            lambda backend: backend.get_comments(
                subreddit, post_id, comment_id, comment_sort
            ),
        )

    async def get_wiki_page(self, subreddit: str, page_name: str) -> models.WikiPage:
        return await self._dispatch(
            WikiProtocol,
            lambda backend: backend.get_wiki_page(subreddit, page_name),
        )
