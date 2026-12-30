"""
GraphQL backend for the JSON API paths Reddit blocks for logged-out
clients (post pages with comments, comment trees and wiki pages).

Uses Reddit's GraphQL API (gql-fed.reddit.com), which the official
Android app uses and which answers the app-only OAuth token, and
reshapes each response into the shape of the JSON API response it
replaces, so the parsers work unchanged.

Persisted query IDs come from the Android app; Reddit rejects raw query
text. Ported from redlib (src/backends/gql.rs).
"""

import asyncio
import datetime
import html
import json
import re
from collections.abc import Iterable
from dataclasses import asdict
from typing import Any

import httpx
from loguru import logger

from eddrit import models
from eddrit.constants import REDDIT_GQL_API_URL
from eddrit.exceptions import ContentCannotBeViewedError, WikiPageNotFoundError
from eddrit.reddit import parser

POST_COMMENTS_HASH = "314f29c2494fd78c7844ef2c6b09acb4bef5b37ab50b4ddc01691d6d5c8433f8"
POSTS_BY_IDS_HASH = "0e471495bcba33554b6c540b3cf1cae23dd5432a8b741dddc7fd6717dc2520a7"
SUBREDDIT_WIKI_HASH = "32f9314683f033a76812f772bbba771958760286c5cd28c558071a3ff4eb231f"

# Reddit returns at most 200 comments per request, filled breadth-first
COMMENT_COUNT = 200
MAX_DEPTH = 10

MORE_QUERY = "gql"

# Schemes allowed as link targets and image sources in rendered
# richtext: no javascript:
LINK_SCHEMES = [
    "http",
    "https",
    "ftp",
    "mailto",
    "git",
    "steam",
    "irc",
    "ircs",
    "news",
    "mumble",
    "ssh",
    "ts3server",
]


class GraphQLBackend:
    """
    Reddit GraphQL API backend.

    Implements the post-with-comments, comments-tree and wiki
    capabilities, which Reddit blocks for logged-out clients on the
    JSON API.
    """

    def __init__(self, http_client: httpx.AsyncClient) -> None:
        self._http_client = http_client

    async def get_post(
        self, subreddit_or_username: str, post_id: str, is_user: bool
    ) -> models.PostWithComments:
        """
        Get a post with its comments in a subreddit or an user page.
        """
        res = await get_post_and_comments(
            self._http_client, subreddit_or_username, post_id, is_user=is_user
        )

        post_children = res[0]["data"]["children"]
        if not post_children:
            raise ContentCannotBeViewedError(404, "Post not found")
        post = parser.parse_post(post_children[0]["data"])

        return models.PostWithComments(
            # pyrefly: ignore[bad-argument-type]
            **asdict(post),
            comments=parser.parse_comments_tree(res[1]["data"]),
        )

    async def get_comments(
        self, subreddit: str, post_id: str, comment_id: str
    ) -> Iterable[models.PostComment | models.PostCommentShowMore]:
        """
        Get the comments tree below a comment (comment permalink).
        """
        res = await get_comment_tree(self._http_client, subreddit, post_id, comment_id)

        return parser.parse_comments_tree(res["data"])

    async def get_wiki_page(self, subreddit: str, page_name: str) -> models.WikiPage:
        """
        Get a wiki page of a subreddit.
        """
        json_content = await get_wiki_page_content(
            self._http_client, subreddit, page_name
        )
        if "reason" in json_content:
            raise WikiPageNotFoundError(status_code=404)

        content = parser.clean_content(json_content["data"]["content_html"])

        return models.WikiPage(
            content_html=content, page_name=page_name, subreddit_name=subreddit
        )


async def get_post_and_comments(
    http_client: httpx.AsyncClient, subreddit: str, post_id: str, is_user: bool = False
) -> list:
    """
    Get a post and its comments, as the JSON API does for a post page.

    Returns the [post_listing, comments_listing] pair the JSON API answers.
    """
    post, (comments, info) = await asyncio.gather(
        _posts_by_ids(http_client, [f"t3_{post_id}"]),
        _comments(http_client, subreddit, post_id, is_user=is_user),
    )
    # PostsByIds drops posts their author deleted; PostComments still has the title
    if not post["data"]["children"]:
        deleted = _deleted_post(info, subreddit, post_id, is_user=is_user)
        if deleted is not None:
            post = _listing([deleted])
    return [post, _listing(comments)]


async def get_comment_tree(
    http_client: httpx.AsyncClient,
    subreddit: str,
    post_id: str,
    comment_id: str,
    is_user: bool = False,
) -> dict:
    """
    Get the comment tree starting at the given comment, as the JSON API
    does for a comment permalink.

    Returns the comments listing of the JSON API response.
    """
    (_, info) = await _comments(
        http_client, subreddit, post_id, comment_id=comment_id, is_user=is_user
    )
    return _listing(_comment_forest(info, post_id, subreddit, is_user))


async def get_wiki_page_content(
    http_client: httpx.AsyncClient, subreddit: str, page_name: str
) -> dict:
    """
    Get a wiki page, as the JSON API does.

    Returns the {"data": {"content_html": ...}} object the JSON API
    answers, or {"reason": <status>} if the page is not available.
    """
    variables = {
        "subredditName": subreddit,
        "pageName": page_name,
        "includePage": True,
        "includePageContent": True,
        "includeMediaFragment": True,
        "includeIsRevisable": False,
        "includeRevisionsCount": False,
        "includePageTitle": False,
    }
    response = await _query(
        http_client, "SubredditWiki", SUBREDDIT_WIKI_HASH, variables
    )
    return _wiki_json(response.get("data", {}).get("subredditInfoByName"), subreddit)


def _wiki_json(node: Any, subreddit: str) -> dict:
    """
    The JSON API's wiki/<page>.json; a missing page or disabled wiki is
    only a reason, as there.
    """
    if not isinstance(node, dict) or node.get("__typename") != "Subreddit":
        raise RuntimeError(f"r/{subreddit} is unavailable")

    page = (node.get("wiki") or {}).get("page") or {}
    if page.get("status") != "VALID":
        return {"reason": page.get("status")}

    content = page.get("content") or {}
    richtext = _parse_richtext(content.get("richtext"))
    return {
        "kind": "wikipage",
        "data": {
            "content_html": f'<div class="md wiki">{_wiki_toc(_render(richtext.get("document"), content.get("richtextMedia")))}</div>',
        },
    }


async def _query(
    http_client: httpx.AsyncClient,
    operation: str,
    operation_hash: str,
    variables: dict,
) -> dict:
    """Run a persisted query. Fields that time out upstream come back null
    with an error next to the data; one retry usually fills them in."""
    body = {
        "operationName": operation,
        "variables": variables,
        "extensions": {"persistedQuery": {"version": 1, "sha256Hash": operation_hash}},
    }
    headers = {
        "X-APOLLO-OPERATION-NAME": operation,
        "X-APOLLO-OPERATION-ID": operation_hash,
        # A duplicate Content-Type fails every query, so let httpx set it
        "Accept": "multipart/mixed;deferSpec=20220824, application/graphql-response+json, application/json",
    }

    response: dict = {}
    for _ in range(2):
        res = await http_client.post(REDDIT_GQL_API_URL, json=body, headers=headers)
        response = res.json()
        if response.get("data") is None:
            raise RuntimeError(
                f"{operation} returned {res.status_code}: {response.get('errors')}"
            )
        if response.get("errors") is None:
            return response
        logger.debug(
            f"{operation} returned partial data, retrying: {response['errors']}"
        )
    return response


async def _posts_by_ids(http_client: httpx.AsyncClient, ids: list[str]) -> dict:
    variables = {
        "ids": ids,
        "includePostContentPostHint": True,
        "includePostContentThumbnailEnabled": True,
    }
    response = await _query(http_client, "PostsByIds", POSTS_BY_IDS_HASH, variables)
    posts = response.get("data", {}).get("postsInfoByIds")
    if not isinstance(posts, list):
        raise RuntimeError("PostsByIds returned no posts")  # noqa: TRY004
    return _listing(
        [post for post in (_post(node) for node in posts) if post is not None]
    )


async def _comments(
    http_client: httpx.AsyncClient,
    subreddit: str,
    post_id: str,
    comment_id: str | None = None,
    sort: str = "confidence",
    is_user: bool = False,
) -> tuple[list, dict]:
    """
    Get the comments of a post, nested, and the post as PostComments sees it.
    """
    variables = {
        "id": f"t3_{post_id}",
        "sortType": sort.upper(),
        "count": COMMENT_COUNT,
        "maxDepth": MAX_DEPTH,
        "includeConsistencyToken": False,
        "includePremiumAvatarTreatment": False,
    }
    if comment_id:
        # pyrefly: ignore[bad-assignment]
        variables["focusedCommentContext"] = {
            "commentId": f"t1_{comment_id}",
            "isFocusedThreadOnly": True,
        }

    response = await _query(http_client, "PostComments", POST_COMMENTS_HASH, variables)
    info = response.get("data", {}).get("postInfoById")
    if not isinstance(info, dict):
        raise RuntimeError(  # noqa: TRY004
            f"No post info in PostComments response: {response.get('errors')}"
        )
    return _comment_forest(info, post_id, subreddit, is_user), info


def _comment_forest(
    info: dict, post_id: str, subreddit: str, is_user: bool = False
) -> list:
    """The nested comments of a PostComments response."""
    trees = (info.get("commentForest") or {}).get("trees")
    if not isinstance(trees, list):
        raise RuntimeError("No comments in PostComments response")  # noqa: TRY004
    return _nest(_items(trees, post_id, subreddit, is_user))


def _listing(children: list) -> dict:
    return {"kind": "Listing", "data": {"children": children}}


def _deleted_post(
    info: dict, subreddit: str, post_id: str, is_user: bool = False
) -> dict | None:
    """A JSON API post for a DeletedSubredditPost, which has no author,
    body, score or date."""
    if info.get("__typename") != "DeletedSubredditPost":
        return None
    fullname = info.get("id") or ""
    return {
        "kind": "t3",
        "data": {
            "id": fullname.removeprefix("t3_"),
            "name": fullname,
            "title": info.get("title"),
            "author": "[deleted]",
            "subreddit": subreddit,
            "permalink": f"/{'user' if is_user else 'r'}/{subreddit}/comments/{post_id}/",
            "domain": f"self.{subreddit}",
            "url": f"/{'user' if is_user else 'r'}/{subreddit}/comments/{post_id}/",
            "is_self": True,
            "selftext": "[deleted]",
            "selftext_html": '<div class="md"><p>[deleted]</p></div>',
            "num_comments": info.get("commentCount", 0),
            "score": 0,
            "created_utc": 0,
            "stickied": False,
            "spoiler": False,
            "over_18": info.get("isNsfw") is True,
            "locked": info.get("isLocked") is True,
            "thumbnail": "self",
            "link_flair_text_color": None,
            "link_flair_background_color": None,
            "author_flair_text_color": None,
            "author_flair_background_color": None,
        },
    }


# --- Comments ---


def _items(
    trees: list, post_id: str, subreddit: str, is_user: bool = False
) -> list[tuple[int, dict]]:
    """Convert the comment forest entries to JSON API items, with their depth."""
    items = []
    for i, tree in enumerate(trees):
        if not isinstance(tree, dict):
            continue
        node = tree.get("node") or {}
        if node.get("__typename") == "DeletedComment":
            # Deleted comments have no ID, but their first reply names them
            # as its parent
            tree = dict(tree)
            tree["node"] = dict(node)
            reply = trees[i + 1] if i + 1 < len(trees) else None
            tree_depth = tree.get("depth")
            reply_depth = reply.get("depth") if isinstance(reply, dict) else None
            if (
                isinstance(reply, dict)
                and reply_depth is not None
                and tree_depth is not None
                and reply_depth == tree_depth + 1
            ):
                tree["node"]["id"] = reply.get("parentId")
        item = _comment_item(tree, post_id, subreddit, is_user)
        if item is not None:
            items.append(item)
    return items


def _comment_item(
    tree: dict, post_id: str, subreddit: str, is_user: bool = False
) -> tuple[int, dict] | None:
    """Convert one entry of the comment forest to an item of the JSON API,
    with its depth."""
    depth = tree.get("depth")
    if depth is None:
        return None
    post_fullname = f"t3_{post_id}"
    parent = tree.get("parentId") or post_fullname

    more = tree.get("more")
    if more is not None:
        return (
            depth,
            {
                "kind": "more",
                "data": {
                    "id": "",
                    "count": more.get("count", 0),
                    "parent_id": parent,
                    "cursor": more.get("cursor"),
                    "more_query": MORE_QUERY,
                },
            },
        )

    node = tree.get("node") or {}
    fullname = node.get("id") or ""
    author = _author_name(node.get("authorInfo")) or "[unknown]"
    content = node.get("content") or {}

    # The JSON API's representation of deleted and removed comments
    if node.get("__typename") == "DeletedComment":
        author, body, body_html = "[deleted]", "[deleted]", "<p>[deleted]</p>"
    elif node.get("isAdminTakedown") is True:
        body, body_html = "[ Removed by Reddit ]", ""
    elif node.get("isRemoved") is True:
        author, body, body_html = "[deleted]", "[removed]", ""
    else:
        richtext = _parse_richtext(content.get("richtext"))
        body = content.get("markdown") or ""
        body_html = _render(richtext.get("document"), content.get("richtextMedia"))

    comment_id = fullname.removeprefix("t1_")
    flair = node.get("authorFlair") or {}
    flair_type, flair_richtext = _flair_parts(flair)

    return (
        depth,
        {
            "kind": "t1",
            "data": {
                "id": comment_id,
                "name": fullname,
                "author": author,
                "body": body,
                "body_html": f'<div class="md">{body_html}</div>',
                "created_utc": _timestamp(node.get("createdAt")) or 0,
                "edited": _timestamp(node.get("editedAt")) or False,
                "score": node.get("score") or 0,
                "score_hidden": node.get("isScoreHidden") is True,
                "stickied": node.get("isStickied") is True,
                "distinguished": _lowercase(node.get("distinguishedAs")),
                "is_submitter": node.get("isSubmitter") is True,
                "author_flair_type": flair_type,
                "author_flair_richtext": flair_richtext,
                "author_flair_text": flair.get("text"),
                "author_flair_background_color": (flair.get("template") or {}).get(
                    "backgroundColor"
                ),
                "author_flair_text_color": _lowercase(flair.get("textColor")),
                "all_awardings": _awards(node),
                "subreddit": subreddit,
                "permalink": node.get("permalink")
                or f"/{'user' if is_user else 'r'}/{subreddit}/comments/{post_id}/x/{comment_id}",
                "parent_id": parent,
                "replies": "",
            },
        },
    )


def _nest(items: list[tuple[int, dict]]) -> list[dict]:
    """Build the reply tree from items in depth-first order. Goes by depth
    rather than parent IDs, as deleted comments have no ID."""
    top: list[dict] = []
    open_stack: list[tuple[int, dict]] = []
    for depth, item in items:
        while open_stack and open_stack[-1][0] >= depth:
            _close_nesting(open_stack, top)
        open_stack.append((depth, item))
    while open_stack:
        _close_nesting(open_stack, top)
    return top


def _close_nesting(open_stack: list, top: list) -> None:
    """Attach the innermost open item to its parent, or to the top level."""
    _, item = open_stack.pop()
    if not open_stack:
        top.append(item)
        return
    parent = open_stack[-1][1]
    replies = parent["data"]["replies"]
    if not isinstance(replies, dict):
        parent["data"]["replies"] = _listing([])
    parent["data"]["replies"]["data"]["children"].append(item)


# --- Posts ---


def _post(node: Any) -> dict | None:
    """Convert a GraphQL post into a post of the JSON API."""
    if not isinstance(node, dict):
        return None
    if isinstance(node.get("postInfo"), dict):
        node = node["postInfo"]
    if node.get("__typename") not in ("SubredditPost", "ProfilePost"):
        return None
    fullname = node.get("id")
    if not fullname:
        return None
    content = node.get("content") or {}
    richtext = _parse_richtext(content.get("richtext"))
    flair_type, flair_richtext = _flair_parts(node.get("flair"))
    author_flair_type, author_flair_richtext = _flair_parts(node.get("authorFlair"))
    thumbnail = (
        None if node.get("isThumbnailEnabled") is False else node.get("thumbnail")
    )
    # PostsByIds calls it postTitle, the feeds title
    title = (
        node.get("title")
        if isinstance(node.get("title"), str)
        else node.get("postTitle")
    )
    subreddit_info = node.get("subreddit") or {}
    profile_info = node.get("profile") or {}

    data: dict[str, Any] = {
        "id": fullname.removeprefix("t3_"),
        "name": fullname,
        "title": title,
        "author": _author_name(node.get("authorInfo")) or "[deleted]",
        "author_flair_type": author_flair_type,
        "author_flair_richtext": author_flair_richtext,
        "author_flair_text": (node.get("authorFlair") or {}).get("text"),
        "author_flair_background_color": (
            (node.get("authorFlair") or {}).get("template") or {}
        ).get("backgroundColor"),
        "author_flair_text_color": _lowercase(
            (node.get("authorFlair") or {}).get("textColor")
        ),
        # Posts on a user's profile have a profile instead of a subreddit
        "subreddit": subreddit_info.get("name") or profile_info.get("name"),
        "subreddit_name_prefixed": subreddit_info.get("prefixedName")
        or (profile_info.get("redditorInfo") or {}).get("prefixedName"),
        "permalink": node.get("permalink"),
        "url": node.get("url"),
        "domain": node.get("domain"),
        "is_self": node.get("isSelfPost") is True,
        "selftext": content.get("markdown") or "",
        "selftext_html": f'<div class="md">{_render(richtext.get("document"), content.get("richtextMedia"))}</div>'
        if isinstance(content, dict)
        else "",
        "score": node.get("score") or 0,
        "upvote_ratio": node.get("upvoteRatio"),
        "num_comments": node.get("commentCount") or 0,
        "created_utc": _timestamp(node.get("createdAt")) or 0,
        "edited": _timestamp(node.get("editedAt")) or False,
        "over_18": node.get("isNsfw") is True,
        "spoiler": node.get("isSpoiler") is True,
        "stickied": node.get("isStickied") is True,
        "locked": node.get("isLocked") is True,
        "archived": node.get("isArchived") is True,
        "hide_score": node.get("isScoreHidden") is True,
        "distinguished": _lowercase(node.get("distinguishedAs")),
        "removed_by_category": _lowercase(node.get("removedByCategory")),
        "link_flair_type": flair_type,
        "link_flair_richtext": flair_richtext,
        "link_flair_text": (node.get("flair") or {}).get("text"),
        "link_flair_background_color": (
            (node.get("flair") or {}).get("template") or {}
        ).get("backgroundColor"),
        "link_flair_text_color": _lowercase((node.get("flair") or {}).get("textColor")),
        "thumbnail": (thumbnail or {}).get("url") or "",
        "thumbnail_width": ((thumbnail or {}).get("dimensions") or {}).get("width"),
        "thumbnail_height": ((thumbnail or {}).get("dimensions") or {}).get("height"),
        # Search results only name the type of their media
        "post_hint": _post_hint(node),
        "all_awardings": _awards(node),
        "is_original_content": False,
        # Only ads have a call to action or a disclaimer
        "is_created_from_ads_ui": isinstance(node.get("callToAction"), str)
        or isinstance(node.get("adSupplementaryTextRichtext"), str),
    }
    if node.get("isSelfPost") is not True:
        data["url_overridden_by_dest"] = node.get("url")

    media = node.get("media") or {}
    still = (media.get("still") or {}).get("source")
    if isinstance(still, dict):
        data["preview"] = {
            "images": [
                {
                    "source": {
                        "url": still.get("url"),
                        "width": (still.get("dimensions") or {}).get("width"),
                        "height": (still.get("dimensions") or {}).get("height"),
                    }
                }
            ]
        }

    animated = media.get("animated")
    if isinstance(animated, dict):
        variants = {}
        mp4 = animated.get("mp4_source")
        if mp4:
            variants["mp4"] = {
                "source": {
                    "url": mp4.get("url"),
                    "width": (mp4.get("dimensions") or {}).get("width"),
                    "height": (mp4.get("dimensions") or {}).get("height"),
                }
            }
        gif = animated.get("gif_source")
        if gif:
            variants["gif"] = {
                "source": {
                    "url": gif.get("url"),
                    "width": (gif.get("dimensions") or {}).get("width"),
                    "height": (gif.get("dimensions") or {}).get("height"),
                }
            }

        if variants:
            # animated should always occur with still -> preview.images[0] should always already exist
            #   but to be sure: create if path does not exist
            image = data.setdefault("preview", {}).setdefault("images", [{}])[0]
            image["variants"] = variants

    streaming = media.get("streaming")
    if isinstance(streaming, dict):
        # Reddit's copies of external videos give an MP4 as hlsUrl too,
        # which must not be played as HLS
        hls_url = streaming.get("hlsUrl")
        if not (isinstance(hls_url, str) and ".m3u8" in hls_url):
            hls_url = None
        dimensions = streaming.get("dimensions") or {}
        data["secure_media"] = {
            "reddit_video": {
                "dash_url": f"{(node.get('url') or '').rstrip('/')}/DASHPlaylist.mpd",
                "fallback_url": _video_fallback_url(node, streaming),
                "hls_url": hls_url,
                "is_gif": streaming.get("isGif") is True,
                "width": dimensions.get("width"),
                "height": dimensions.get("height"),
            }
        }

    gallery_items = (node.get("gallery") or {}).get("items")
    if isinstance(gallery_items, list):
        data["is_gallery"] = True
        data["gallery_data"] = {
            "items": [
                {
                    "media_id": (item.get("media") or {}).get("id"),
                    "caption": item.get("caption"),
                    "outbound_url": item.get("outboundUrl"),
                }
                for item in gallery_items
            ]
        }
        data["media_metadata"] = {
            (item.get("media") or {}).get("id", ""): {
                "m": (item.get("media") or {}).get("mimetype"),
                "s": {
                    "u": (item.get("media") or {}).get("url"),
                    "gif": (item.get("media") or {}).get("url")
                    if (item.get("media") or {}).get("mimetype") == "image/gif"
                    else None,
                    "x": (item.get("media") or {}).get("width"),
                    "y": (item.get("media") or {}).get("height"),
                },
            }
            for item in gallery_items
        }

    parent = _post((node.get("crosspostRoot") or {}).get("post"))
    if parent is not None:
        data["crosspost_parent_list"] = [parent["data"]]

    return {"kind": "t3", "data": data}


def _post_hint(node: dict) -> str | None:
    hint = node.get("postHint")
    if not hint:
        media_hint = (node.get("media") or {}).get("typeHint")
        hint = media_hint if media_hint == "IMAGE" else None
    if not isinstance(hint, str):
        return None
    return hint.lower().replace("_", ":")


def _video_fallback_url(node: dict, streaming: dict) -> str:
    """The MP4 to play without HLS. The muxed MP4 or the download has
    sound, unlike the JSON API's fallback_url, and also exists for
    external videos. Without them, v.redd.it's video-only rendition
    that fits the video is used."""
    media = node.get("media") or {}
    # GraphQL sends present-but-null keys (e.g. muxedMp4s: null for a
    # removed video), so or-{} everywhere, not get defaults
    packaged = media.get("packagedMedia") or {}
    muxed = packaged.get("muxedMp4s") or {}
    recommended = muxed.get("recommended") or {}
    url = recommended.get("url") or (media.get("download") or {}).get("url")
    if url:
        return url
    dimensions = streaming.get("dimensions") or {}
    size = min(dimensions.get("width") or 0, dimensions.get("height") or 0)
    rendition = next((r for r in [1080, 720, 480, 360, 240] if r <= size), 240)
    return f"{(node.get('url') or '').rstrip('/')}/CMAF_{rendition}.mp4?source=fallback"


# --- Shared helpers ---


def _author_name(info: Any) -> str | None:
    """Some feeds, like popular, only send displayName."""
    if not isinstance(info, dict):
        return None
    return info.get("name") or info.get("displayName")


def _lowercase(value: Any) -> str | None:
    return value.lower() if isinstance(value, str) else None


def _awards(node: dict) -> list:
    return [
        {
            "name": (a.get("award") or {}).get("name"),
            "count": a.get("total"),
            "resized_icons": [
                {"url": (a.get("award") or {}).get("static_icon_16", {}).get("url")}
            ],
        }
        for a in node.get("awardings") or []
    ]


def _flair_parts(flair: Any) -> tuple[str, list | None]:
    """The JSON API's *_flair_type and *_flair_richtext of a flair."""
    flair = flair if isinstance(flair, dict) else {}
    richtext = _parse_richtext(flair.get("richtext"))
    if isinstance(richtext, list) and richtext:
        return "richtext", richtext
    if flair.get("text"):
        return "text", None
    return "", None


def _parse_richtext(value: Any) -> dict:
    """The richtext field is a JSON string."""
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, dict) else {}
        except json.JSONDecodeError:
            return {}
    return value if isinstance(value, dict) else {}


def _timestamp(value: Any) -> float | None:
    """A GraphQL ISO8601 timestamp as JSON API epoch seconds."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.UTC)
    return parsed.timestamp()


def _is_safe_link(url: Any) -> bool:
    """Whether the url may be a link target or image source: a relative
    URL or one of LINK_SCHEMES, so no javascript:."""
    if not isinstance(url, str):
        return False
    url = url.strip()
    if any(ord(char) < 32 or ord(char) == 127 for char in url):
        return False
    # The scheme ends at the first :, unless the path, query or fragment
    # starts before it
    if ":" in url:
        scheme, _ = url.split(":", 1)
        if not any(char in scheme for char in "/?#"):
            return scheme.lower() in LINK_SCHEMES
    return True


def _url_attr(value: Any) -> str:
    """Escaped URL attribute value. Empty for javascript: and other unsafe URLs."""
    if not _is_safe_link(value):
        return ""
    return html.escape(value.strip(), quote=True)


# --- Richtext (RTJSON) rendering, as the HTML of the JSON API's
# body_html / selftext_html ---


def _render(nodes: Any, media: Any) -> str:
    if not isinstance(nodes, list):
        return ""
    return "".join(_element(node, media) for node in nodes)


def _element(node: Any, media: Any) -> str:
    if not isinstance(node, dict):
        return ""
    kind = node.get("e")
    children = node.get("c")

    def rendered_children() -> str:
        return _render(children, media)

    if kind == "par":
        # A paragraph of only images is a figure, like the JSON API's
        if (
            isinstance(children, list)
            and children
            and all(
                child.get("e") in ("img", "gif")
                for child in children
                if isinstance(child, dict)
            )
        ):
            return rendered_children()
        return _pipe_table(node, media) or f"<p>{rendered_children()}</p>"
    if kind == "text":
        return _formatted(node)
    if kind == "br":
        return "<br>"
    if kind == "hr":
        return "<hr>"
    if kind == "h":
        level = min(max(node.get("l") or 1, 1), 6)
        # Markdown's closing hashes (## Title ##) stay in the richtext
        return f"<h{level}>{rendered_children().rstrip('#').rstrip()}</h{level}>"
    if kind == "blockquote":
        return f"<blockquote>{rendered_children()}</blockquote>"
    if kind == "list":
        tag = "ol" if node.get("o") is True else "ul"
        return f"<{tag}>{rendered_children()}</{tag}>"
    if kind == "li":
        # Richtext puts every item in a paragraph, Reddit's HTML only
        # items of loose lists
        if (
            isinstance(children, list)
            and len(children) == 1
            and isinstance(children[0], dict)
            and children[0].get("e") == "par"
        ):
            return f"<li>{_render(children[0].get('c'), media)}</li>"
        return f"<li>{rendered_children()}</li>"
    if kind == "code":
        lines = [
            line.get("t") or "" for line in children or [] if isinstance(line, dict)
        ]
        return (
            f"<pre><code>{html.escape(chr(10).join(lines), quote=False)}</code></pre>"
        )
    if kind == "spoilertext":
        return f'<span class="md-spoiler-text">{rendered_children()}</span>'
    if kind == "link":
        title = node.get("a")
        title_attr = (
            f' title="{html.escape(title, quote=True)}"'
            if isinstance(title, str)
            else ""
        )
        return (
            f'<a href="{_url_attr(node.get("u"))}"{title_attr}>{_formatted(node)}</a>'
        )
    if kind in ("r/", "u/", "p/", "c/"):
        name = html.escape(node.get("t") or "", quote=True)
        slash = "/" if node.get("l") is True else ""
        return f'<a href="/{kind}{name}">{slash}{kind}{name}</a>'
    if kind in ("img", "gif"):
        if not isinstance(media, list):
            return ""
        item = next(
            (m for m in media if isinstance(m, dict) and m.get("id") == node.get("id")),
            None,
        )
        if item is None:
            return ""
        src = _url_attr(item.get("url"))
        caption = node.get("c")
        caption_html = (
            f"<figcaption>{html.escape(caption, quote=True)}</figcaption>"
            if isinstance(caption, str)
            else ""
        )
        return f'<figure><a href="{src}"><img src="{src}" loading="lazy"></a>{caption_html}</figure>'
    if kind == "table":
        return _table(node, media)
    # Unknown elements: keep their content
    if isinstance(children, list):
        return rendered_children()
    text = node.get("t")
    return html.escape(text, quote=True) if isinstance(text, str) else ""


# RTJSON format bits and their tags
_FORMATS = [
    (1, "strong"),
    (2, "em"),
    (4, "u"),
    (8, "del"),
    (16, "sub"),
    (32, "sup"),
    (64, "code"),
    (128, 'span class="md-spoiler-text"'),
]


def _formatted(node: dict) -> str:
    """Text with format ranges ([bits, start, length] in characters) as HTML."""
    text = list(node.get("t") or "")
    bits = [0] * len(text)
    for rng in node.get("f") or []:
        if not isinstance(rng, list) or len(rng) < 3:
            continue
        fmt, start, length = rng[0], rng[1], rng[2]
        for i in range(start, min(start + length, len(bits))):
            bits[i] |= fmt

    out = ""
    start = 0
    while start < len(text):
        end = start
        while end < len(text) and bits[end] == bits[start]:
            end += 1
        tags = [tag for bit, tag in _FORMATS if bits[start] & bit]
        for tag in tags:
            out += f"<{tag}>"
        out += html.escape("".join(text[start:end]), quote=True)
        for tag in reversed(tags):
            out += f"</{tag.split(' ')[0]}>"
        start = end
    return out


_TABLE_RULE = re.compile(r"^\|?(\s*:?-+:?\s*\|)+(\s*:?-+:?\s*)?$")


def _pipe_table(node: dict, media: Any) -> str | None:
    """A markdown table richtext left as a paragraph of | lines (it does
    so in quotes), rendered as the table Reddit's HTML has."""
    children = node.get("c")
    if not isinstance(children, list):
        return None
    lines: list[list] = []
    current: list = []
    for child in children:
        if isinstance(child, dict) and child.get("e") == "br":
            lines.append(current)
            current = []
        else:
            current.append(child)
    lines.append(current)

    def text_of(line: list) -> str:
        return "".join(
            child.get("t") or "" for child in line if isinstance(child, dict)
        ).strip()

    if (
        len(lines) < 2
        or "|" not in text_of(lines[0])
        or not _TABLE_RULE.match(text_of(lines[1]))
    ):
        return None

    def cells(line: list) -> list[str]:
        rendered = _render(line, media).strip()
        rendered = rendered.removeprefix("|").removesuffix("|")
        return [cell.strip() for cell in rendered.split("|")]

    aligns = [
        ' align="center"'
        if rule.strip().startswith(":") and rule.strip().endswith(":")
        else ' align="right"'
        if rule.strip().endswith(":")
        else ' align="left"'
        if rule.strip().startswith(":")
        else ""
        for rule in text_of(lines[1]).strip("|").split("|")
    ]

    def row(cells: list[str], tag: str) -> str:
        cells_html = "".join(
            f"<{tag}{aligns[i] if i < len(aligns) else ''}>{cell}</{tag}>"
            for i, cell in enumerate(cells)
        )
        return f"<tr>{cells_html}</tr>"

    head = cells(lines[0])
    body = ""
    for line in lines[2:]:
        if not text_of(line):
            continue
        row_cells = cells(line)
        # Rows richtext joined into one line come as a | b | | c | d
        while len(row_cells) > len(head) and row_cells[len(head)] == "":
            first, rest = row_cells[: len(head)], row_cells[len(head) + 1 :]
            body += row(first, "td")
            row_cells = rest
        body += row(row_cells, "td")
    return f"<table><thead>{row(head, 'th')}</thead><tbody>{body}</tbody></table>"


def _table(node: dict, media: Any) -> str:
    def align(header: Any) -> str:
        if not isinstance(header, dict) or not isinstance(header.get("a"), str):
            return ""
        return {
            "L": ' align="left"',
            "C": ' align="center"',
            "R": ' align="right"',
        }.get(header["a"], "")

    headers = node.get("h") or []
    out = "<table><thead><tr>"
    for header in headers:
        out += f"<th{align(header)}>{_render(header.get('c'), media)}</th>"
    out += "</tr></thead><tbody>"
    for row in node.get("c") or []:
        if not isinstance(row, list):
            continue
        out += "<tr>"
        for i, cell in enumerate(row):
            out += f"<td{align(headers[i]) if i < len(headers) else ''}>{_render(cell.get('c') if isinstance(cell, dict) else None, media)}</td>"
        out += "</tr>"
    return out + "</tbody></table>"


# --- Wiki ---


_HEADING_RE = re.compile(r"(?s)<h([1-6])>(.*?)</h[1-6]>")
_TAG_RE = re.compile(r"<[^>]*>")


def _wiki_toc(html_str: str) -> str:
    """Give the headings the ids Reddit's wiki gives them and put its table
    of contents in front, nested like Reddit nests it."""
    seen: dict[str, int] = {}
    # The open lists of the table of contents, with the heading level each started at
    lists: list[tuple[int, str]] = [(0, "")]
    previous = 0

    def close_toc_list() -> None:
        if not lists:
            return
        _, list_html = lists.pop()
        if lists:
            level, parent = lists[-1]
            lists[-1] = (
                level,
                parent + f'<li class="toc_child"><ul>{list_html}</ul></li>',
            )

    def replace_heading(match: re.Match) -> str:
        nonlocal previous
        text = html.unescape(_TAG_RE.sub("", match.group(2)))
        if not text:
            return match.group(0)
        wiki_id = "wiki_"
        for byte in text.replace(" ", "_").lower().encode():
            char = chr(byte)
            if char.isascii() and (char.isalnum() or char in "_.-"):
                wiki_id += char
            else:
                wiki_id += f".{byte:02X}"
        seen[wiki_id] = seen.get(wiki_id, 0) + 1
        if seen[wiki_id] > 1:
            wiki_id += str(seen[wiki_id])

        level = int(match.group(1) or 1)
        if previous != 0 and level > previous:
            lists.append((level, ""))
        else:
            while len(lists) > 1 and lists[-1][0] > level:
                close_toc_list()
        previous = level
        if lists:
            level_in_list, list_html = lists[-1]
            lists[-1] = (
                level_in_list,
                list_html
                + f'<li class="{wiki_id}"><a href="#{wiki_id}">{html.escape(text, quote=True)}</a></li>',
            )
        return f'<h{level} id="{wiki_id}">{match.group(2)}</h{level}>'

    body = _HEADING_RE.sub(replace_heading, html_str)
    if previous == 0:
        return html_str
    while len(lists) > 1:
        close_toc_list()
    return f'<div class="toc"><ul>{lists[0][1]}</ul></div>{body}'
