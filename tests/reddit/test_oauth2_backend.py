from eddrit import models
from eddrit.reddit.oauth2_backend import (
    get_url_and_query_parameters_for_subreddit_or_user,
)


def _pagination() -> models.Pagination:
    return models.Pagination(before_post_id=None, after_post_id=None)


def _get_url(subreddit: str) -> str:
    url, _ = get_url_and_query_parameters_for_subreddit_or_user(
        subreddit,
        models.SubredditSortingMode.HOT,
        _pagination(),
        models.SubredditSortingPeriod.DAY,
        is_user=False,
    )
    return url


def test_multi_subreddit_plus_is_encoded() -> None:
    # A bare + reads as a space on Reddit's side, so multis need %2B
    assert _get_url("games+gaming").endswith("/r/games%2Bgaming/.json")


def test_all_is_fetched_as_the_everything_multi() -> None:
    # Reddit answers bare /r/all with 403 but serves /r/all%2B
    assert _get_url("all").endswith("/r/all%2B/.json")


def test_single_subreddit_unchanged() -> None:
    assert _get_url("python").endswith("/r/python/.json")


def test_popular_unchanged() -> None:
    assert _get_url("popular").endswith("/r/popular/.json")


def test_user_pages_are_not_encoded() -> None:
    url, _ = get_url_and_query_parameters_for_subreddit_or_user(
        "spez",
        models.UserSortingMode.NEW,
        _pagination(),
        models.SubredditSortingPeriod.DAY,
        is_user=True,
    )
    assert url.endswith("/user/spez/.json")
