"""
Backwards-compatible facade over the Reddit backends.

The real implementations live in the backend classes
(oauth2_backend.py and graphql.py); the functions below only delegate to
them. Routes are migrated to the client directly in a following change,
after which this module disappears.
"""

from collections.abc import Iterable
from dataclasses import asdict

import httpx

from eddrit import models
from eddrit.exceptions import ContentCannotBeViewedError, WikiPageNotFoundError
from eddrit.reddit import graphql, parser
from eddrit.reddit.oauth2_backend import OAuth2MobileBackend


async def get_frontpage_information() -> models.Subreddit:
    return models.Subreddit(
        title="Popular",
        show_thumbnails=True,
        public_description=None,
        name="popular",
        over18=False,
        icon_url=None,
        wiki_enabled=False,
    )


async def search_posts(
    http_client: httpx.AsyncClient, input_text: str
) -> list[models.Post]:
    return await OAuth2MobileBackend(http_client).search_posts(input_text)


async def search_subreddits(
    http_client: httpx.AsyncClient, input_text: str
) -> list[models.Subreddit]:
    return await OAuth2MobileBackend(http_client).search_subreddits(input_text)


async def get_subreddit_information(
    http_client: httpx.AsyncClient, subreddit_name: str
) -> models.Subreddit:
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
        return await get_frontpage_information()

    return await OAuth2MobileBackend(http_client).get_subreddit_information(
        subreddit_name
    )


async def get_subreddit_or_user_posts(
    http_client: httpx.AsyncClient,
    subreddit_or_username: str,
    pagination: models.Pagination,
    sorting_mode: models.SubredditSortingMode | models.UserSortingMode,
    sorting_period: models.SubredditSortingPeriod,
    is_user: bool,
) -> tuple[list[models.Post | models.PostComment], models.Pagination]:
    """
    Get posts for a subreddit (or an user if is_user is set).

    Will include post comments if it's an user.
    """
    return await OAuth2MobileBackend(http_client).get_subreddit_or_user_posts(
        subreddit_or_username, pagination, sorting_mode, sorting_period, is_user
    )


async def get_subreddit_or_user_rss_feed(
    http_client: httpx.AsyncClient,
    subreddit_or_username: str,
    pagination: models.Pagination,
    sorting_mode: models.SubredditSortingMode | models.UserSortingMode,
    sorting_period: models.SubredditSortingPeriod,
    is_user: bool,
    eddrit_instance_scheme_and_netloc: str,
) -> str:
    """
    Get the RSS feed for a subreddit or an user page.

    Returns the RSS feed as text.
    """
    return await OAuth2MobileBackend(http_client).get_subreddit_or_user_rss_feed(
        subreddit_or_username,
        pagination,
        sorting_mode,
        sorting_period,
        is_user,
        eddrit_instance_scheme_and_netloc,
    )


async def get_post(
    http_client: httpx.AsyncClient,
    subreddit_or_username: str,
    post_id: str,
    is_user: bool,
) -> models.PostWithComments:
    """
    Get a post in a subreddit or an user page
    """
    # Reddit blocks anonymous JSON for comment pages, so fetch through
    # the GraphQL API
    res = await graphql.get_post_and_comments(
        http_client, subreddit_or_username, post_id, is_user=is_user
    )

    post_children = res[0]["data"]["children"]
    if not post_children:
        raise ContentCannotBeViewedError(404, "Post not found")
    post = parser.parse_post(post_children[0]["data"])

    return models.PostWithComments(
        **asdict(post), comments=parser.parse_comments_tree(res[1]["data"])
    )


async def get_post_rss(
    http_client: httpx.AsyncClient,
    subreddit_or_username: str,
    post_id: str,
    eddrit_instance_scheme_and_netloc: str,
    is_user: bool,
) -> str:
    return await OAuth2MobileBackend(http_client).get_post_rss(
        subreddit_or_username, post_id, eddrit_instance_scheme_and_netloc, is_user
    )


async def get_wiki_page(
    http_client: httpx.AsyncClient, subreddit: str, page_name: str
) -> models.WikiPage:
    # Reddit blocks anonymous JSON for wiki pages, so fetch through
    # the GraphQL API
    json_content = await graphql.get_wiki_page_content(
        http_client, subreddit, page_name
    )
    if "reason" in json_content:
        raise WikiPageNotFoundError(status_code=404)

    content = parser.clean_content(json_content["data"]["content_html"])

    return models.WikiPage(
        content_html=content, page_name=page_name, subreddit_name=subreddit
    )


async def get_comments(
    http_client: httpx.AsyncClient, subreddit: str, post_id: str, comment_id: str
) -> Iterable[models.PostComment | models.PostCommentShowMore]:
    # Reddit blocks anonymous JSON for comment pages, so fetch through
    # the GraphQL API
    res = await graphql.get_comment_tree(http_client, subreddit, post_id, comment_id)

    return parser.parse_comments_tree(res["data"])


async def get_user_information(
    http_client: httpx.AsyncClient, name: str
) -> models.User:
    return await OAuth2MobileBackend(http_client).get_user_information(name)
