import re
from unittest.mock import AsyncMock

import pytest
from starlette.requests import Request
from starlette.testclient import TestClient

from eddrit import models
from eddrit.routes.common.context import get_comment_sorting_mode
from eddrit.routes.pages.subreddit_user_and_wiki import subreddit_or_user_post
from eddrit.routes.xhr.comments import comments as xhr_comments


def _make_request(
    path: str,
    query: str = "",
    cookies: dict[str, str] | None = None,
    reddit_client: object | None = None,
) -> Request:
    headers: list[tuple[bytes, bytes]] = []
    if cookies:
        cookie_header = "; ".join(f"{k}={v}" for k, v in cookies.items())
        headers.append((b"cookie", cookie_header.encode()))

    scope = {
        "type": "http",
        "method": "GET",
        "scheme": "http",
        "server": ("testserver", 80),
        "path": path,
        "raw_path": path.encode(),
        "query_string": query.encode(),
        "headers": headers,
        "path_params": {"name": "python", "post_id": "abc123", "post_title": "hello"},
        "state": {"reddit_client": reddit_client},
    }
    return Request(scope)


def test_settings_page_shows_default_comment_sort(test_client: TestClient) -> None:
    response = test_client.get("/settings")

    assert response.status_code == 200
    assert 'name="default_comment_sort"' in response.text
    assert 'value="confidence">Best</option>' in response.text
    assert 'value="top">Top</option>' in response.text
    assert 'value="new">New</option>' in response.text
    assert 'value="controversial">Controversial</option>' in response.text
    assert 'value="old">Old</option>' in response.text


def test_settings_submit_saves_default_comment_sort_cookie(
    test_client: TestClient,
) -> None:
    response = test_client.post(
        "/settings",
        data={"default_comment_sort": "new"},
    )

    assert response.status_code == 200
    assert response.cookies.get("default_comment_sort") == "new"
    assert re.search(r'<option\s+selected\s+value="new">New</option>', response.text)


@pytest.mark.parametrize(
    ("cookies", "query", "expected"),
    [
        ({}, "", models.CommentSortingMode.BEST),
        ({"default_comment_sort": "new"}, "", models.CommentSortingMode.NEW),
        ({"default_comment_sort": "top"}, "", models.CommentSortingMode.TOP),
        (
            {"default_comment_sort": "controversial"},
            "",
            models.CommentSortingMode.CONTROVERSIAL,
        ),
        ({"default_comment_sort": "old"}, "", models.CommentSortingMode.OLD),
        ({"default_comment_sort": "invalid"}, "", models.CommentSortingMode.BEST),
        ({"default_comment_sort": "new"}, "sort=top", models.CommentSortingMode.TOP),
        ({"default_comment_sort": "new"}, "sort=best", models.CommentSortingMode.BEST),
        (
            {"default_comment_sort": "new"},
            "sort=unknown",
            models.CommentSortingMode.NEW,
        ),
    ],
)
def test_get_comment_sorting_mode(
    cookies: dict[str, str], query: str, expected: models.CommentSortingMode
) -> None:
    request = _make_request(
        "/r/python/comments/abc123/hello", query=query, cookies=cookies
    )
    assert get_comment_sorting_mode(request) == expected


@pytest.mark.anyio
async def test_post_route_passes_default_comment_sort_from_cookie() -> None:
    fake_client = AsyncMock()
    fake_client.get_subreddit_information.return_value = models.Subreddit(
        title="Python",
        name="python",
        show_thumbnails=True,
        public_description=None,
        over18=False,
        icon_url=None,
        wiki_enabled=False,
    )
    fake_client.get_post.return_value = models.PostWithComments(
        id="abc123",
        score=10,
        human_score="10",
        title="Hello",
        author=models.User(name="alice", flair=None),
        subreddit="python",
        domain="self.python",
        human_date="just now",
        thumbnail_url="",
        thumbnail_is_icon=False,
        flair=None,
        content=models.PostContent(text="<p>body</p>"),
        url="/r/python/comments/abc123/hello",
        is_sticky=False,
        comments_count=0,
        comments_url_path="/r/python/comments/abc123/hello",
        spoiler=False,
        over18=False,
        comments=[],
    )

    request = _make_request(
        "/r/python/comments/abc123/hello",
        cookies={"default_comment_sort": "new"},
        reddit_client=fake_client,
    )
    # Render needs Starlette router for url_for in templates; inspect call args by catching template or attaching app
    from eddrit.app import app

    request.scope["app"] = app
    request.scope["router"] = app.router

    response = await subreddit_or_user_post(request)

    assert response.status_code == 200
    fake_client.get_post.assert_awaited_once_with(
        "python",
        "abc123",
        False,
        comment_sort=models.CommentSortingMode.NEW,
    )


@pytest.mark.anyio
async def test_xhr_comments_passes_default_comment_sort_from_cookie() -> None:
    fake_client = AsyncMock()
    fake_client.get_comments.return_value = []

    request = _make_request(
        "/xhr/comments/xhr",
        query="subreddit=python&post_id=abc123&comment_id=c1&depth=1",
        cookies={"default_comment_sort": "old"},
        reddit_client=fake_client,
    )
    from eddrit.app import app

    request.scope["app"] = app
    request.scope["router"] = app.router

    response = await xhr_comments(request)

    assert response.status_code == 200
    fake_client.get_comments.assert_awaited_once_with(
        "python",
        "abc123",
        "c1",
        comment_sort=models.CommentSortingMode.OLD,
    )
