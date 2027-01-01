"""
Capability protocols shared between the Reddit client and its backends.

No backend implements every Reddit call, so each API capability has its
own protocol. A backend declares what it supports by implementing the
protocols; the client (see client.py) picks, for each call, the backends
implementing the needed protocol, in order.
"""

from collections.abc import Iterable
from typing import Protocol, runtime_checkable

from eddrit import models


@runtime_checkable
class SubredditInfoProtocol(Protocol):
    """Get information about a subreddit (including multi subreddits)."""

    async def get_subreddit_information(
        self, subreddit_name: str
    ) -> models.Subreddit: ...


@runtime_checkable
class UserInfoProtocol(Protocol):
    """Get information about a user."""

    async def get_user_information(self, name: str) -> models.User: ...


@runtime_checkable
class PostsListingProtocol(Protocol):
    """Get the posts of a subreddit or a user page."""

    async def get_subreddit_or_user_posts(
        self,
        subreddit_or_username: str,
        pagination: models.Pagination,
        sorting_mode: models.SubredditSortingMode | models.UserSortingMode,
        sorting_period: models.SubredditSortingPeriod,
        is_user: bool,
    ) -> tuple[list[models.Post | models.PostComment], models.Pagination]: ...


@runtime_checkable
class SearchProtocol(Protocol):
    """Search posts and subreddits."""

    async def search_posts(self, input_text: str) -> list[models.Post]: ...

    async def search_subreddits(self, input_text: str) -> list[models.Subreddit]: ...


@runtime_checkable
class RssFeedProtocol(Protocol):
    """Get the RSS feed of a subreddit, a user page or a post."""

    async def get_subreddit_or_user_rss_feed(
        self,
        subreddit_or_username: str,
        pagination: models.Pagination,
        sorting_mode: models.SubredditSortingMode | models.UserSortingMode,
        sorting_period: models.SubredditSortingPeriod,
        is_user: bool,
        eddrit_instance_scheme_and_netloc: str,
    ) -> str: ...

    async def get_post_rss(
        self,
        subreddit_or_username: str,
        post_id: str,
        eddrit_instance_scheme_and_netloc: str,
        is_user: bool,
    ) -> str: ...


@runtime_checkable
class PostWithCommentsProtocol(Protocol):
    """Get a post with its comments tree."""

    async def get_post(
        self,
        subreddit_or_username: str,
        post_id: str,
        is_user: bool,
        comment_sort: models.CommentSortingMode = models.CommentSortingMode.BEST,
    ) -> models.PostWithComments: ...


@runtime_checkable
class CommentsTreeProtocol(Protocol):
    """Get the comments tree below a comment (comment permalink)."""

    async def get_comments(
        self,
        subreddit: str,
        post_id: str,
        comment_id: str,
        comment_sort: models.CommentSortingMode = models.CommentSortingMode.BEST,
    ) -> Iterable[models.PostComment | models.PostCommentShowMore]: ...


@runtime_checkable
class WikiProtocol(Protocol):
    """Get a wiki page of a subreddit."""

    async def get_wiki_page(
        self, subreddit: str, page_name: str
    ) -> models.WikiPage: ...
