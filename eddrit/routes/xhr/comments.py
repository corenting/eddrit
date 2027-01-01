from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from starlette.routing import Route

from eddrit.routes.common.context import (
    get_comment_sorting_mode,
    get_templates_common_context,
)
from eddrit.templates import templates


async def comments(request: Request) -> Response:
    """
    Return the comments tree as HTML starting at the given comment for the given post.
    """
    # Check parameters
    post_id = request.query_params.get("post_id")
    subreddit_name = request.query_params.get("subreddit")
    comment_id = request.query_params.get("comment_id")
    depth = request.query_params.get(
        "depth", "0"
    )  # for the alternating background color
    if not comment_id or not subreddit_name or not post_id:
        return PlainTextResponse(None, status_code=400)

    comment_sort = get_comment_sorting_mode(request)
    comments = await request.state.reddit_client.get_comments(
        subreddit_name, post_id, comment_id, comment_sort=comment_sort
    )

    return templates.TemplateResponse(
        "comments_xhr.html",
        {
            "subreddit_name": subreddit_name,
            "request": request,
            "comments": comments,
            "post_id": post_id,
            "depth": int(depth),
            **get_templates_common_context(request),
        },
    )


routes = [
    Route("/xhr", endpoint=comments),
]
