import json
from pathlib import Path

import pytest

from eddrit.reddit import graphql_backend as graphql

FIXTURES_DIR = Path(__file__).parent.parent / "fixtures" / "gql"


def load_fixture(name: str) -> dict:
    return json.loads((FIXTURES_DIR / name).read_text())


def test_render() -> None:
    doc = [
        {
            "e": "par",
            "c": [
                {"e": "text", "t": "a <b> ünï bold", "f": [[1, 10, 4], [3, 12, 2]]},
                {"e": "link", "t": "x", "u": "javascript:alert(1)", "a": 't"'},
                {"e": "link", "t": "y", "u": "java\tscript:alert(1)"},
                {"e": "link", "t": "z", "u": "data:text/html,x"},
                {"e": "r/", "t": "rust", "l": True},
                {"e": "spoilertext", "c": [{"e": "text", "t": "s"}]},
            ],
        },
        {
            "e": "par",
            "c": [{"e": "gif", "id": "giphy|g"}, {"e": "img", "id": "missing"}],
        },
        {"e": "code", "c": [{"e": "raw", "t": "<x>"}, {"e": "raw", "t": "y"}]},
        {
            "e": "list",
            "o": True,
            "c": [{"e": "li", "c": [{"e": "par", "c": [{"e": "text", "t": "i"}]}]}],
        },
        {
            "e": "table",
            "h": [{"a": "R", "c": [{"e": "text", "t": "H"}]}, {"c": []}],
            "c": [[{"c": [{"e": "text", "t": "1"}]}, {"c": []}]],
        },
        {"e": "future", "c": [{"e": "text", "t": "kept"}]},
    ]
    media = [{"id": "giphy|g", "url": "https://external-preview.redd.it/g.gif?s=1&a=2"}]
    assert graphql._render(doc, media) == (
        "<p>a &lt;b&gt; ünï <strong>bo</strong><strong><em>ld</em></strong>"
        '<a href="" title="t&quot;">x</a><a href="">y</a><a href="">z</a>'
        '<a href="/r/rust">/r/rust</a><span class="md-spoiler-text">s</span></p>'
        '<figure><a href="https://external-preview.redd.it/g.gif?s=1&amp;a=2">'
        '<img src="https://external-preview.redd.it/g.gif?s=1&amp;a=2" loading="lazy">'
        "</a></figure>"
        "<pre><code>&lt;x&gt;\ny</code></pre>"
        "<ol><li>i</li></ol>"
        '<table><thead><tr><th align="right">H</th><th></th></tr></thead>'
        '<tbody><tr><td align="right">1</td><td></td></tr></tbody></table>'
        "kept"
    )


def test_formatted() -> None:
    # strong on chars 0-4, em on chars 3-6: overlapping ranges
    node = {"e": "text", "t": "hello world", "f": [[1, 0, 5], [2, 3, 4]]}
    assert graphql._formatted(node) == (
        "<strong>hel</strong><strong><em>lo</em></strong><em> w</em>orld"
    )


def test_author_name() -> None:
    assert graphql._author_name({"name": "a", "displayName": "b"}) == "a"
    assert graphql._author_name({"displayName": "b"}) == "b"
    assert graphql._author_name(None) is None


def test_tree() -> None:
    def comment(cid: str, depth: int, parent: str | None) -> dict:
        return {
            "depth": depth,
            "parentId": parent,
            "node": {
                "__typename": "Comment",
                "id": cid,
                "authorInfo": {"name": "a"},
                "content": {"markdown": "", "richtext": ""},
            },
        }

    trees = [
        comment("t1_a", 0, None),
        # Deleted comments have no ID; their replies nest by depth
        {"depth": 1, "parentId": "t1_a", "node": {"__typename": "DeletedComment"}},
        comment("t1_c", 2, "t1_x"),
        {"depth": 1, "parentId": "t1_a", "more": {"count": 5, "cursor": "c1"}},
        comment("t1_d", 0, None),
        {"depth": 0, "parentId": None, "more": {"count": 90, "cursor": "c2"}},
    ]
    comments = graphql._nest(graphql._items(trees, "p", "sub"))
    assert len(comments) == 3

    a = comments[0]["data"]
    assert a["parent_id"] == "t3_p"
    replies = a["replies"]["data"]["children"]
    assert len(replies) == 2
    assert replies[0]["data"]["author"] == "[deleted]"
    assert replies[0]["data"]["id"] == "x"
    assert replies[0]["data"]["replies"]["data"]["children"][0]["data"]["id"] == "c"
    # Fields needed by the eddrit parser
    assert replies[0]["data"]["subreddit"] == "sub"
    assert replies[0]["data"]["is_submitter"] is False
    assert replies[0]["data"]["permalink"] == "/r/sub/comments/p/x/x"

    assert comments[1]["data"]["replies"] == ""
    assert comments[2]["kind"] == "more"
    assert comments[2]["data"]["parent_id"] == "t3_p"
    assert comments[2]["data"]["count"] == 90
    assert comments[2]["data"]["cursor"] == "c2"
    assert comments[2]["data"]["more_query"] == graphql.MORE_QUERY


def test_deleted_post() -> None:
    info = {
        "__typename": "DeletedSubredditPost",
        "commentCount": 1819,
        "id": "t3_1xlfmka",
        "isLocked": False,
        "isNsfw": False,
        "title": 'What exactly is "ranch sauce"?',
    }
    post = graphql._deleted_post(info, "IWantToAskAnAmerican", "1xlfmka")
    assert post is not None
    data = post["data"]
    assert data["id"] == "1xlfmka"
    assert data["title"] == 'What exactly is "ranch sauce"?'
    assert data["author"] == "[deleted]"
    assert data["num_comments"] == 1819
    assert data["permalink"] == "/r/IWantToAskAnAmerican/comments/1xlfmka/"

    assert (
        graphql._deleted_post({"__typename": "SubredditPost", "id": "t3_x"}, "a", "x")
        is None
    )


def test_post_comments_fixture() -> None:
    response = load_fixture("post_comments.json")
    tree = graphql._comment_forest(
        response["data"]["postInfoById"], "1xe5jpg", "AskReddit"
    )
    assert len(tree) == 2
    first = tree[0]["data"]
    assert first["author"] == "aubreynewmanoc"
    assert "Red Bull Stratos" in first["body"]
    assert first["subreddit"] == "AskReddit"
    assert first["body_html"].startswith('<div class="md">')
    assert first["replies"]["data"]["children"]

    more = tree[1]
    assert more["kind"] == "more"
    assert more["data"]["count"] == 478
    assert more["data"]["parent_id"] == "t3_1xe5jpg"


def test_posts_by_ids_fixture_parses_with_eddrit_parser() -> None:
    from eddrit.reddit import parser

    response = load_fixture("posts_by_ids.json")
    posts = response["data"]["postsInfoByIds"]
    post = graphql._post(posts[0])
    assert post is not None

    # The reshaped post must be parseable by the regular eddrit parser
    parsed = parser.parse_post(post["data"])
    assert parsed.id
    assert parsed.title
    assert parsed.comments_count >= 0
    assert parsed.content is not None


def test_wiki_toc() -> None:
    html_in = "<h1>Hello World</h1><p>x</p><h2>Sub §</h2><h2>Sub</h2><h2>Sub</h2>"
    out = graphql._wiki_toc(html_in)
    assert '<h1 id="wiki_hello_world">Hello World</h1>' in out
    assert '<h2 id="wiki_sub_.C2.A7">Sub §</h2>' in out
    # Duplicate headings get a suffix
    assert '<h2 id="wiki_sub">Sub</h2>' in out
    assert '<h2 id="wiki_sub2">Sub</h2>' in out
    assert out.startswith('<div class="toc"><ul>')
    assert (
        '<li class="wiki_hello_world"><a href="#wiki_hello_world">Hello World</a></li>'
        in out
    )


def test_wiki_json() -> None:
    # Missing or disabled wiki page: only a reason, like the JSON API
    node = {"__typename": "Subreddit", "wiki": {"page": {"status": "PAGE_NOT_FOUND"}}}
    assert graphql._wiki_json(node, "sub") == {"reason": "PAGE_NOT_FOUND"}

    # Valid page: rendered content html
    node = {
        "__typename": "Subreddit",
        "wiki": {
            "page": {
                "status": "VALID",
                "content": {
                    "richtext": json.dumps(
                        {"document": [{"e": "par", "c": [{"e": "text", "t": "Hi"}]}]}
                    ),
                    "richtextMedia": [],
                },
            }
        },
    }
    result = graphql._wiki_json(node, "sub")
    assert result["data"]["content_html"] == ('<div class="md wiki"><p>Hi</p></div>')

    # Unavailable subreddit
    with pytest.raises(RuntimeError, match="unavailable"):
        graphql._wiki_json({"__typename": "GildedThing"}, "sub")


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2026-12-06T15:00:00+00:00", 1796569200.0),
        ("2026-12-06T15:00:00Z", 1796569200.0),
        (None, None),
        ("not a date", None),
    ],
)
def test_timestamp(value: object, expected: float | None) -> None:
    result = graphql._timestamp(value)
    if expected is None:
        assert result is None
    else:
        assert result == pytest.approx(expected, abs=5)


def test_is_safe_link() -> None:
    assert graphql._is_safe_link("https://x.com/a")
    assert graphql._is_safe_link("/relative/path")
    assert not graphql._is_safe_link("javascript:alert(1)")
    assert not graphql._is_safe_link("data:text/html,x")
    assert not graphql._is_safe_link(None)
    assert graphql._url_attr("javascript:alert(1)") == ""
    assert graphql._url_attr("https://x.com/a?b=1&c=2") == "https://x.com/a?b=1&amp;c=2"


def test_video_fallback_url_with_null_keys() -> None:
    # Reddit sends present-but-null keys for some videos (e.g. a
    # removed one): the fallback must not crash on them
    node = {
        "media": {"packagedMedia": {"muxedMp4s": None}, "download": None},
        "url": "https://v.redd.it/abc",
    }

    assert graphql._video_fallback_url(node, {"dimensions": None}).endswith(
        "/CMAF_240.mp4?source=fallback"
    )


def test_video_fallback_url_prefers_the_muxed_mp4() -> None:
    node = {
        "media": {
            "packagedMedia": {"muxedMp4s": {"recommended": {"url": "https://x/m.mp4"}}},
        },
        "url": "https://v.redd.it/abc",
    }

    assert graphql._video_fallback_url(node, {}) == "https://x/m.mp4"

def test_crosspost() -> None:
    from eddrit.reddit import parser

    response = load_fixture("post_crosspost.json")
    posts = response["data"]["postsInfoByIds"]
    post = graphql._post(posts[0])
    assert post is not None
    data = post["data"]
    assert data is not None

    # post must have `crosspost_parent_list` with corresponding crosspost data
    assert "crosspost_parent_list" in data and len(data["crosspost_parent_list"]) > 0
    crosspost = data["crosspost_parent_list"][0]
    assert crosspost is not None
    # Note: graphql id has leading `t3_`, but converted post does NOT
    assert crosspost["id"] == "1ywnj5j"
    # post and containing crosspost have different ids
    assert crosspost["id"] != data["id"]

    # The reshaped post must be parseable by the regular eddrit parser
    parsed = parser.parse_post(data)
    assert parsed.id

def test_gif() -> None:
    from eddrit.reddit import parser

    response = load_fixture("post_gif.json")
    posts = response["data"]["postsInfoByIds"]
    post = graphql._post(posts[0])
    assert post is not None
    data = post["data"]
    assert data is not None

    # graphql has mp4 & gif in `media.animated`
    # we put these in preview.images[0].variants
    images: list | None = data.get("preview", {}).get("images")
    assert images is not None and len(images) > 0
    image:dict = images[0]
    # source is from `still`
    assert image.get("source") is not None
    variants: dict | None = image.get("variants")
    assert variants is not None

    mp4 = variants.get("mp4")
    assert mp4 is not None
    source = mp4.get("source")
    assert source is not None
    assert "format=mp4" in source["url"]

    gif = variants.get("gif")
    assert gif is not None
    source = gif.get("source")
    assert source is not None

    # The reshaped post must be parseable by the regular eddrit parser
    parsed = parser.parse_post(data)
    assert parsed.id
