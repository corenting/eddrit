from typing import cast

import httpx
import pytest

from eddrit import models
from eddrit.exceptions import (
    ContentCannotBeViewedError,
    RateLimitedError,
    SubredditNotFoundError,
)
from eddrit.reddit.client import Backend, RedditClient


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _pagination() -> models.Pagination:
    return models.Pagination(before_post_id=None, after_post_id=None)


class FakeListingBackend:
    """Backend implementing only the posts listing capability."""

    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.calls = 0

    async def get_subreddit_or_user_posts(
        self,
        subreddit_or_username: str,
        pagination: models.Pagination,
        sorting_mode: models.SubredditSortingMode | models.UserSortingMode,
        sorting_period: models.SubredditSortingPeriod,
        is_user: bool,
    ) -> tuple[list[models.Post], models.Pagination]:
        self.calls += 1
        if self.error is not None:
            raise self.error
        return ([], models.Pagination(before_post_id=None, after_post_id=None))


class FakeWikiBackend:
    """Backend implementing only the wiki capability."""

    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.calls = 0

    async def get_wiki_page(self, subreddit: str, page_name: str) -> models.WikiPage:
        self.calls += 1
        if self.error is not None:
            raise self.error
        return models.WikiPage(
            content_html="<p>content</p>", page_name=page_name, subreddit_name=subreddit
        )


def _client(*backends: object) -> RedditClient:
    return RedditClient(
        http_client=None,  # type: ignore[arg-type]
        backends=[cast(Backend, backend) for backend in backends],
    )


@pytest.mark.anyio
async def test_first_backend_serving_the_protocol_wins() -> None:
    first = FakeListingBackend()
    second = FakeListingBackend()

    client = _client(first, second)
    await client.get_subreddit_or_user_posts(
        "python",
        _pagination(),
        models.SubredditSortingMode.HOT,
        models.SubredditSortingPeriod.DAY,
        is_user=False,
    )

    assert first.calls == 1
    assert second.calls == 0


@pytest.mark.anyio
async def test_fallback_to_next_backend_on_transport_error() -> None:
    failing = FakeListingBackend(error=httpx.ConnectError("connection refused"))
    working = FakeListingBackend()

    client = _client(failing, working)
    posts, _ = await client.get_subreddit_or_user_posts(
        "python",
        _pagination(),
        models.SubredditSortingMode.HOT,
        models.SubredditSortingPeriod.DAY,
        is_user=False,
    )

    assert posts == []
    assert failing.calls == 1
    assert working.calls == 1


@pytest.mark.anyio
async def test_fallback_to_next_backend_on_blocked_content() -> None:
    failing = FakeListingBackend(error=ContentCannotBeViewedError(403, "blocked"))
    working = FakeListingBackend()

    client = _client(failing, working)
    await client.get_subreddit_or_user_posts(
        "python",
        _pagination(),
        models.SubredditSortingMode.HOT,
        models.SubredditSortingPeriod.DAY,
        is_user=False,
    )

    assert working.calls == 1


@pytest.mark.anyio
async def test_fallback_to_next_backend_on_rate_limit_or_block() -> None:
    # A backend blocked by Reddit (network-security page or 429) hands
    # over to the next backend, which may reach Reddit another way
    failing_rate_limited = FakeListingBackend(error=RateLimitedError())
    working = FakeListingBackend()

    client = _client(failing_rate_limited, working)
    await client.get_subreddit_or_user_posts(
        "python",
        _pagination(),
        models.SubredditSortingMode.HOT,
        models.SubredditSortingPeriod.DAY,
        is_user=False,
    )

    assert failing_rate_limited.calls == 1
    assert working.calls == 1


@pytest.mark.anyio
async def test_rate_limit_raised_when_no_other_backend_can_serve() -> None:
    # Only one backend implements the wiki capability: the block is
    # raised, there is nowhere to fall back
    failing = FakeWikiBackend(error=RateLimitedError())

    client = _client(failing)
    with pytest.raises(RateLimitedError):
        await client.get_wiki_page("python", "index")


@pytest.mark.anyio
async def test_no_fallback_on_definitive_error() -> None:
    failing = FakeListingBackend(error=SubredditNotFoundError(404))
    working = FakeListingBackend()

    client = _client(failing, working)
    with pytest.raises(SubredditNotFoundError):
        await client.get_subreddit_or_user_posts(
            "python",
            _pagination(),
            models.SubredditSortingMode.HOT,
            models.SubredditSortingPeriod.DAY,
            is_user=False,
        )

    assert failing.calls == 1
    assert working.calls == 0


@pytest.mark.anyio
async def test_error_of_last_backend_is_raised() -> None:
    failing = FakeWikiBackend(error=httpx.ConnectError("connection refused"))

    client = _client(failing)
    with pytest.raises(httpx.ConnectError):
        await client.get_wiki_page("python", "index")

    assert failing.calls == 1


@pytest.mark.anyio
async def test_no_backend_implementing_the_protocol() -> None:
    client = _client(FakeListingBackend())

    with pytest.raises(NotImplementedError):
        await client.get_wiki_page("python", "index")


@pytest.mark.anyio
async def test_all_and_popular_do_not_hit_the_backends() -> None:
    backend = FakeListingBackend()
    client = _client(backend)

    all_information = await client.get_subreddit_information("all")
    popular_information = await client.get_subreddit_information("popular")

    assert all_information.name == "all"
    assert popular_information.name == "popular"
    assert backend.calls == 0
