import contextlib
import typing

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.middleware import Middleware
from starlette.responses import RedirectResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from eddrit import config
from eddrit.reddit.client import RedditClient
from eddrit.routes.common import exception_handlers
from eddrit.routes.pages import (
    index,
    meta,
    over18,
    root_files,
    search,
    settings,
    subreddit_user_and_wiki,
)
from eddrit.routes.xhr import routes
from eddrit.utils.httpx import (
    get_httpx_async_transport,
    raise_if_content_is_not_available,
)
from eddrit.utils.middlewares import (
    CookiesRefreshMiddleware,
    CurrentHostMiddleware,
    NoReferrerMiddleware,
)
from eddrit.utils.oauth import (
    oauth_after_request,
    oauth_before_request,
)

middlewares = [
    Middleware(NoReferrerMiddleware),
    Middleware(CurrentHostMiddleware),
    Middleware(
        CookiesRefreshMiddleware,
        cookies_to_refresh=[
            "default_comment_sort",
            "layout",
            "nsfw_popular_all",
            "nsfw_thumbnails",
            "over18",
            "thumbnails",
        ],
    ),
]

exceptions_handlers = {
    HTTPException: exception_handlers.http_exception,
    500: exception_handlers.http_exception,  # 500 are handled separately by starlette
}


class State(typing.TypedDict):
    """App state"""

    reddit_client: RedditClient


@contextlib.asynccontextmanager
async def lifespan(app: Starlette) -> typing.AsyncIterator[State]:
    """Init the app lifespan: httpx client, Reddit client etc.."""
    async with httpx.AsyncClient(
        http2=True,
        # The proxy is applied by the transport itself: httpx ignores
        # its proxy argument when a custom transport is given.
        transport=get_httpx_async_transport(),
        event_hooks={
            "request": [oauth_before_request],
            "response": [oauth_after_request, raise_if_content_is_not_available],
        },
    ) as client:
        # All backends share this httpx client, so they share the OAuth
        # identity headers, cookies and transport.
        yield {"reddit_client": RedditClient(client)}


def favicon_route(request):
    return RedirectResponse("static/favicon.ico")


static_files = StaticFiles(directory="static")
app = Starlette(
    lifespan=lifespan,
    debug=config.DEBUG,
    routes=[
        Route("/favicon.ico", endpoint=favicon_route),
        # static_with_key alow the frontend to include a key
        # in the path to allow cache-bursting if
        # there is any cache in front of eddrit
        Mount("/static_with_key/{key:str}", app=static_files, name="static_with_key"),
        Mount(
            "/static", app=static_files, name="static"
        ),  # normal static path for existing links
        Mount("/meta", routes=meta.routes, name="meta"),
        Mount("/r", routes=subreddit_user_and_wiki.routes, name="subreddit"),
        Mount("/user", routes=subreddit_user_and_wiki.routes, name="user"),
        Mount("/xhr", routes=routes, name="api"),
        Mount(
            "/",
            routes=[
                *search.routes,
                *root_files.routes,
                *over18.routes,
                *settings.routes,
                *index.routes,
            ],
            name="root",
        ),
    ],
    middleware=middlewares,
    exception_handlers=exceptions_handlers,  # type: ignore
)

if __name__ == "__main__":
    uvicorn.run(
        "app:app", host="0.0.0.0", port=8000, reload=True, log_level=config.LOG_LEVEL
    )
