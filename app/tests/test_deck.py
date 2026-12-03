"""Tests for the prefetch deck: next-post selection and the /api/deck payload."""
import json
import re
from urllib.parse import parse_qs, urlparse

import flask

from conftest import entry


# --- _pick_next_entry ---------------------------------------------------------

def test_next_entry_never_repeats_current(app_module):
    cache = app_module.urls_cache
    current = cache[0].link
    for _ in range(50):
        nxt = app_module._pick_next_entry(cache, current, set(), [], "", 0)
        assert nxt.link != current


def test_next_entry_prefers_unseen(app_module):
    cache = app_module.urls_cache
    current = cache[0].link
    # Everything but the last entry has been seen already.
    seen = {app_module._hash_url(e.link) for e in cache[:-1]}
    for _ in range(20):
        nxt = app_module._pick_next_entry(cache, current, seen, [], "", 0)
        assert nxt.link == cache[-1].link


def test_next_entry_falls_back_when_everything_seen(app_module):
    cache = app_module.urls_cache
    current = cache[0].link
    seen = {app_module._hash_url(e.link) for e in cache}
    nxt = app_module._pick_next_entry(cache, current, seen, [], "", 0)
    assert nxt is not None and nxt.link != current


def test_next_entry_empty_cache_returns_none(app_module):
    assert app_module._pick_next_entry([], "https://x.example", set(), [], "", 0) is None


def test_next_entry_single_post_loops_back_to_itself(app_module):
    # A one-post pool (e.g. a search with a single match) must still yield a
    # next entry, so the Next button never disappears mid-browse.
    only = app_module.urls_cache[:1]
    nxt = app_module._pick_next_entry(only, only[0].link, set(), [], "", 0)
    assert nxt is not None and nxt.link == only[0].link


def test_next_entry_recent_mode_walks_in_order(app_module):
    cache = app_module.urls_cache
    assert app_module._pick_next_entry(cache, cache[1].link, set(), [], "", 6).link == cache[2].link
    # Last entry has nothing after it.
    assert app_module._pick_next_entry(cache, cache[-1].link, set(), [], "", 6) is None


def test_cat_filter_restricts_pool(app_module):
    filtered = app_module._apply_cat_filters(app_module.urls_cache, "art", set())
    links = {e.link for e in filtered}
    assert links == {"https://c.example/3", "https://d.example/4"}
    for _ in range(20):
        nxt = app_module._pick_next_entry(filtered, "https://c.example/3", set(), [], "art", 0)
        assert nxt.link == "https://d.example/4"


def test_excluded_cats_are_dropped(app_module):
    filtered = app_module._apply_cat_filters(app_module.urls_cache, "", {"tech"})
    links = {e.link for e in filtered}
    assert "https://a.example/1" not in links
    assert "https://c.example/3" in links


# --- /api/deck ----------------------------------------------------------------

def test_deck_returns_requested_count_of_distinct_posts(client):
    res = client.get("/api/deck?count=4&url=https://a.example/1")
    assert res.status_code == 200
    posts = res.get_json()["posts"]
    assert len(posts) == 4
    links = [p["url"] for p in posts]
    assert len(set(links)) == 4
    assert "https://a.example/1" not in links


def test_deck_stops_at_available_posts(client):
    # Comics mode has two entries, so a deck of five can only ever yield two.
    res = client.get("/api/deck?comic&count=5&url=https://comic.example/1")
    posts = res.get_json()["posts"]
    assert len(posts) == 1
    assert posts[0]["url"] == "https://comic.example/2"


def test_deck_respects_category_filter(client):
    res = client.get("/api/deck?cat=art&count=3&url=https://c.example/3")
    posts = res.get_json()["posts"]
    assert [p["url"] for p in posts] == ["https://d.example/4"]


def test_deck_chains_next_links(client):
    res = client.get("/api/deck?count=3&url=https://a.example/1")
    posts = res.get_json()["posts"]
    # A post's no-JS next link must land on exactly the page the deck would push.
    for i, post in enumerate(posts[:-1]):
        assert post["next_link"] == posts[i + 1]["page_url"]
    # The last queued post has nothing behind it yet.
    assert posts[-1]["next_link"] is None


def test_deck_empty_cache_returns_404(client, app_module):
    app_module.urls_cache = []
    res = client.get("/api/deck?count=3")
    assert res.status_code == 404
    assert "error" in res.get_json()


def test_deck_rejects_non_iframe_modes(client, app_module):
    app_module.urls_gh_cache = [app_module.urls_cache[0]]
    res = client.get("/api/deck?gh&count=3")
    assert res.status_code == 400


def test_deck_count_is_clamped(client, app_module):
    res = client.get("/api/deck?count=999&url=https://a.example/1")
    assert len(res.get_json()["posts"]) <= app_module.DECK_MAX


def test_deck_bad_count_falls_back_to_default(client):
    res = client.get("/api/deck?count=abc&url=https://a.example/1")
    assert res.status_code == 200
    assert len(res.get_json()["posts"]) == 3


def test_deck_fills_batch_after_seen_pool_is_exhausted(client, app_module):
    seen = ",".join(app_module._hash_url(e.link) for e in app_module.urls_cache)
    client.set_cookie("seen", seen, domain="localhost")
    res = client.get("/api/deck?count=4&url=https://a.example/1")
    links = [p["url"] for p in res.get_json()["posts"]]
    assert len(links) == 4
    assert len(set(links)) == 4


def test_deck_excludes_posts_already_queued_by_client(client):
    res = client.get(
        "/api/deck",
        query_string=[
            ("count", "4"),
            ("url", "https://c.example/3"),
            ("exclude", "https://a.example/1"),
            ("exclude", "https://b.example/2"),
        ],
    )
    posts = res.get_json()["posts"]
    links = [p["url"] for p in posts]
    assert set(links) == {"https://d.example/4", "https://e.example/5"}
    assert all("exclude=" not in post["page_url"] for post in posts)


# --- deck payload -------------------------------------------------------------

def test_deck_slots_carry_the_posts_own_url(client):
    res = client.get("/api/deck?count=1&url=https://a.example/1")
    post = res.get_json()["posts"][0]
    slots = post["slots"]
    assert set(slots) >= {
        "reactions", "post-cats", "url-display-phone",
        "share-dropdown", "mobile-more-dropdown", "flag-dropdown", "flag-btn-label",
    }
    # The like form must post the post's own URL, not the one we came from.
    assert f'value="{post["url"]}"' in slots["reactions"]
    assert "https://a.example/1" not in slots["reactions"]
    assert post["domain"] in slots["url-display-phone"]


def test_deck_marks_flagged_posts(client, app_module):
    app_module.flagged_content_dict = {"https://b.example/2": 5}
    res = client.get("/api/deck?count=4&url=https://a.example/1")
    posts = {p["url"]: p for p in res.get_json()["posts"]}
    assert posts["https://b.example/2"]["flagged"] is True
    for url, post in posts.items():
        if url != "https://b.example/2":
            assert post["flagged"] is False


def test_deck_reports_reaction_counts(client, app_module):
    app_module.likes_dict = {"https://b.example/2": {"👍": 3}}
    res = client.get("/api/deck?count=4&url=https://a.example/1")
    posts = {p["url"]: p for p in res.get_json()["posts"]}
    assert ">3<" in posts["https://b.example/2"]["slots"]["reactions"]


def test_post_cats_slot_is_empty_string_without_categories(client):
    # .post-cats:empty hides the container, so stray whitespace would leave a
    # visible gap in the header for uncategorized posts.
    res = client.get("/api/deck?count=4&url=https://a.example/1")
    posts = {p["url"]: p for p in res.get_json()["posts"]}
    assert posts["https://e.example/5"]["slots"]["post-cats"] == ""


def test_deck_similar_hidden_without_embedding(client):
    res = client.get("/api/deck?count=1&url=https://a.example/1")
    assert res.get_json()["posts"][0]["similar_href"] == ""


def test_deck_page_url_round_trips_mode(client):
    res = client.get("/api/deck?comic&count=1&url=https://comic.example/1")
    post = res.get_json()["posts"][0]
    assert "comic" in post["page_url"]
    assert "url=" in post["page_url"]
    assert "count=" not in post["page_url"]


def test_deck_round_trips_reserved_characters_in_filter_values(
    client, app_module
):
    app_module.embeddings_cache = {
        entry.link: [1.0] for entry in app_module.urls_cache
    }
    res = client.get(
        "/api/deck",
        query_string={
            "foo": "x&comic",
            "count": "1",
            "url": "https://a.example/1",
        },
    )
    post = res.get_json()["posts"][0]
    assert parse_qs(urlparse(post["page_url"]).query)["foo"] == ["x&comic"]
    assert parse_qs(urlparse(post["similar_href"]).query)["foo"] == ["x&comic"]


# --- index page ---------------------------------------------------------------

def test_index_ships_deck_for_iframe_modes(client):
    res = client.get("/?url=https://a.example/1", follow_redirects=True)
    body = res.get_data(as_text=True)
    assert 'name="sw-deck-url"' in body
    assert "deck-like.js" in body
    assert "deck.js" in body
    assert 'class="deck-panel"' in body


def test_index_omits_deck_for_code_mode(client, app_module):
    app_module.urls_gh_cache = [app_module.urls_cache[0]]
    res = client.get("/?gh&url=https://a.example/1", follow_redirects=True)
    body = res.get_data(as_text=True)
    assert 'name="sw-deck-url"' not in body
    assert "deck.js" not in body


def test_index_keeps_next_anchor_for_no_js(client):
    res = client.get("/?url=https://a.example/1", follow_redirects=True)
    body = res.get_data(as_text=True)
    assert "next-button" in body
    assert 'href="/?url=' in body or "href=\"/?" in body


def test_index_no_longer_prerenders(client):
    res = client.get("/?url=https://a.example/1", follow_redirects=True)
    body = res.get_data(as_text=True)
    assert "speculationrules" not in body


def test_index_redirects_when_requested_url_is_not_in_the_pool(client):
    # A post that has aged out of the feed (or a domain we refuse to embed)
    # still gets a page, but rendering it under the requested ?url would leave
    # the address bar, the share links and the history entry naming a post the
    # reader is not looking at.
    res = client.get("/?url=https://gone.example/9")
    assert res.status_code == 302
    landed = parse_qs(urlparse(res.headers["Location"]).query)["url"][0]
    assert landed != "https://gone.example/9"

    page = client.get(res.headers["Location"]).get_data(as_text=True)
    assert 'data-source-url="%s"' % landed in page


def test_index_and_its_redirect_are_never_stored(client):
    # The next link is drawn per request and the page depends on cookies it
    # does not Vary on, so a cached copy replays one reader's post to the next.
    res = client.get("/?url=https://a.example/1")
    assert res.headers.get("Cache-Control") == "no-store"

    redirected = client.get("/")
    assert redirected.status_code == 302
    assert redirected.headers.get("Cache-Control") == "no-store"

    # Same for the JSON the deck advances on: it is built from the caller's
    # seen cookie and exclude list.
    deck = client.get("/api/deck?count=1&url=https://a.example/1")
    assert deck.headers.get("Cache-Control") == "no-store"


def test_index_marks_seen_client_side(client, app_module):
    # _set_seen_cookie suppresses Set-Cookie on speculative requests, so a
    # navigation served from a speculative load would never record the view
    # and the post could be picked again. The page must mark itself seen.
    res = client.get("/?url=https://a.example/1", follow_redirects=True)
    body = res.get_data(as_text=True)
    assert "seen-cookie.js" in body
    expected = app_module._hash_url("https://a.example/1")
    assert 'name="sw-seen-hash" content="%s"' % expected in body


def test_index_marks_seen_client_side_without_deck(client, app_module):
    # Videos/Code navigate instead of using the deck, so deck.js never marks
    # their views; the seen-cookie script is the only client-side marker.
    app_module.urls_gh_cache = [app_module.urls_cache[0]]
    res = client.get("/?gh&url=https://a.example/1", follow_redirects=True)
    body = res.get_data(as_text=True)
    assert "seen-cookie.js" in body
    assert 'name="sw-seen-hash"' in body


def test_http_feed_link_keeps_one_identity_in_index_and_deck(
    client, app_module
):
    app_module.urls_cache = [
        entry("http://legacy.example/1", "Legacy"),
        entry("https://next.example/2", "Next"),
    ]
    page = client.get(
        "/", query_string={"url": "https://legacy.example/1"}
    ).get_data(as_text=True)
    assert 'data-url="https://legacy.example/1"' in page
    assert 'data-source-url="http://legacy.example/1"' in page
    assert 'name="url" value="http://legacy.example/1"' in page

    deck = client.get(
        "/api/deck",
        query_string={
            "count": "1",
            "url": "http://legacy.example/1",
        },
    ).get_json()["posts"]
    assert [post["url"] for post in deck] == ["https://next.example/2"]
    assert deck[0]["source_url"] == "https://next.example/2"


def test_recent_mode_matches_https_display_url_to_http_source(
    client, app_module
):
    app_module.urls_cache = [
        entry("http://legacy.example/1", "Newest", minutes_old=0),
        entry("https://next.example/2", "Older", minutes_old=1),
    ]
    res = client.get(
        "/api/deck",
        query_string={
            "recent": "",
            "count": "1",
            "url": "https://legacy.example/1",
        },
    )
    assert [p["url"] for p in res.get_json()["posts"]] == [
        "https://next.example/2"
    ]


def test_deck_json_is_serializable(client):
    res = client.get("/api/deck?count=2&url=https://a.example/1")
    json.loads(res.get_data(as_text=True))


# --- search -------------------------------------------------------------------

# index() filters the pool by ?search before picking a post, so the deck has to
# apply the same filter or Next walks out of the result set.

def _searchable(app_module):
    """Three posts about rust, two about baking."""
    app_module.urls_cache = [
        entry("https://r.example/1", "Rust ownership", ["tech"]),
        entry("https://r.example/2", "Rust lifetimes", ["tech"]),
        entry("https://r.example/3", "Learning Rust", ["tech"]),
        entry("https://k.example/1", "Sourdough baking", ["food"]),
        entry("https://k.example/2", "Baking bread", ["food"]),
    ]
    return app_module.urls_cache


def test_deck_respects_search_filter(client, app_module):
    _searchable(app_module)
    res = client.get("/api/deck?search=rust&count=4&url=https://r.example/1")
    assert res.status_code == 200
    links = [p["url"] for p in res.get_json()["posts"]]
    assert links, "deck queued nothing for a search with two more matches"
    assert set(links) == {"https://r.example/2", "https://r.example/3"}


def test_deck_search_excludes_non_matching_posts(client, app_module):
    _searchable(app_module)
    res = client.get("/api/deck?search=baking&count=5&url=https://k.example/1")
    links = [p["url"] for p in res.get_json()["posts"]]
    assert links == ["https://k.example/2"]


def test_deck_search_with_no_other_match_queues_nothing(client, app_module):
    _searchable(app_module)
    # "sourdough" matches only the post already on screen.
    res = client.get("/api/deck?search=sourdough&count=3&url=https://k.example/1")
    assert res.status_code == 200
    assert res.get_json()["posts"] == []


def test_index_search_single_match_keeps_next_button(client, app_module):
    _searchable(app_module)
    # "sourdough" matches only the post on screen; Next must still render and
    # loop back to the same post instead of vanishing.
    res = client.get(
        "/?search=sourdough&url=https://k.example/1", follow_redirects=True
    )
    body = res.get_data(as_text=True)
    assert "next-button" in body
    assert "url=https%3A%2F%2Fk.example%2F1" in body


def test_deck_search_with_zero_matches_returns_404(client, app_module):
    _searchable(app_module)
    res = client.get("/api/deck?search=nothingmatchesthis&count=3")
    assert res.status_code == 404


def test_deck_search_combines_with_category(client, app_module):
    _searchable(app_module)
    # Category narrows to food; the search term only matches tech posts.
    res = client.get("/api/deck?search=rust&cat=food&count=3")
    assert res.status_code == 404


def test_deck_page_url_round_trips_search(client, app_module):
    _searchable(app_module)
    res = client.get("/api/deck?search=rust&count=1&url=https://r.example/1")
    post = res.get_json()["posts"][0]
    # Following the deck's own link must land back in the same result set.
    assert "search=rust" in post["page_url"]


# --- weighted pick -------------------------------------------------------------

# Outside the liked slot a pick is category -> domain -> post, so neither a
# prolific blog nor a crowded category takes more than its share of Next clicks.

def _force_roll(monkeypatch, app_module, value):
    """Pin random.random(), which decides the liked slot and the same-category stay.

    random.choice and random.choices draw from the generator directly, so the
    picks themselves stay random.
    """
    monkeypatch.setattr(app_module.random, "random", lambda: value)


LIKED_ROLL = 0.0   # takes the liked slot
STAY_ROLL = 0.5    # skips the liked slot, stays in the current category
LEAVE_ROLL = 0.99  # skips the liked slot, leaves the current category


def _share(app_module, cache, link, post_cats=(), cat="", draws=2000):
    hits = sum(
        app_module._pick_next_entry(
            cache, "https://cur.example/0", set(), list(post_cats), cat, 0
        ).link == link
        for _ in range(draws)
    )
    return hits / draws


def _one_big_domain():
    """Twenty posts on one blog (with and without www), one post on another."""
    big = [
        entry(f"https://{'www.' if i % 2 else ''}big.example/{i}", cats=["tech"])
        for i in range(20)
    ]
    return big + [entry("https://small.example/1", cats=["tech"])]


def test_pick_weights_domains_equally_within_a_chosen_category(app_module):
    share = _share(app_module, _one_big_domain(), "https://small.example/1", cat="tech")
    assert 0.4 < share < 0.6, f"single-post domain got {share:.0%} of picks"


def test_pick_weights_domains_equally_when_browsing_all(app_module):
    share = _share(
        app_module, _one_big_domain(), "https://small.example/1", post_cats=["tech"]
    )
    assert 0.4 < share < 0.6, f"single-post domain got {share:.0%} of picks"


def test_pick_weights_categories_by_sqrt_of_size(app_module):
    cache = [entry(f"https://life{i}.example/1", cats=["life"]) for i in range(16)]
    cache.append(entry("https://sports.example/1", cats=["sports"]))
    # sqrt(1) / (sqrt(16) + sqrt(1)) = 20%. Per-post would be 6%, per-category 50%.
    share = _share(app_module, cache, "https://sports.example/1")
    assert 0.15 < share < 0.25, f"one-post category got {share:.0%} of picks"


def _life_and_sports():
    life = [entry(f"https://life{i}.example/1", cats=["life"]) for i in range(16)]
    sports = [entry(f"https://sports{i}.example/1", cats=["sports"]) for i in range(4)]
    return life, sports


def test_pick_leaving_a_category_never_lands_back_in_it(app_module, monkeypatch):
    life, sports = _life_and_sports()
    _force_roll(monkeypatch, app_module, LEAVE_ROLL)
    for _ in range(200):
        nxt = app_module._pick_next_entry(
            life + sports, life[0].link, set(), ["life"], "", 0
        )
        assert nxt.categories == ["sports"]


def test_pick_staying_in_a_category_stays(app_module, monkeypatch):
    life, sports = _life_and_sports()
    _force_roll(monkeypatch, app_module, STAY_ROLL)
    for _ in range(200):
        nxt = app_module._pick_next_entry(
            life + sports, life[0].link, set(), ["life"], "", 0
        )
        assert nxt.categories == ["life"] and nxt.link != life[0].link


def test_pick_leaving_falls_back_when_every_other_category_is_seen(
    app_module, monkeypatch
):
    life, sports = _life_and_sports()
    seen = {app_module._hash_url(e.link) for e in sports}
    _force_roll(monkeypatch, app_module, LEAVE_ROLL)
    for _ in range(50):
        nxt = app_module._pick_next_entry(
            life + sports, life[0].link, seen, ["life"], "", 0
        )
        assert nxt.categories == ["life"] and nxt.link != life[0].link


def test_pick_recycles_without_repeating_current_when_all_seen(
    app_module, monkeypatch
):
    life, sports = _life_and_sports()
    cache = life + sports
    seen = {app_module._hash_url(e.link) for e in cache}
    for roll in (LIKED_ROLL, STAY_ROLL, LEAVE_ROLL):
        _force_roll(monkeypatch, app_module, roll)
        for _ in range(50):
            nxt = app_module._pick_next_entry(
                cache, life[0].link, seen, ["life"], "", 0
            )
            assert nxt is not None and nxt.link != life[0].link


def test_pick_reaches_untagged_posts(app_module, monkeypatch):
    cache = app_module.urls_cache
    _force_roll(monkeypatch, app_module, LEAVE_ROLL)
    links = {
        app_module._pick_next_entry(cache, cache[0].link, set(), ["tech"], "", 0).link
        for _ in range(300)
    }
    assert "https://e.example/5" in links


# --- liked slot -----------------------------------------------------------------

# In blogs mode 9% of picks come from the liked posts among the candidates,
# weighted by sqrt(reactions). Drawing from the candidates is what keeps the
# slot inside the active search, category and mode.

A, B, C = "https://a.example/1", "https://b.example/2", "https://c.example/3"


def _next_links(app_module, seen=frozenset(), mode=0, draws=200):
    cache = app_module.urls_cache
    return [
        app_module._pick_next_entry(cache, A, set(seen), [], "", mode).link
        for _ in range(draws)
    ]


def test_liked_slot_fires_below_nine_percent(app_module, monkeypatch):
    app_module.likes_dict = {B: {"👍": 3}}
    _force_roll(monkeypatch, app_module, 0.089)
    assert set(_next_links(app_module)) == {B}


def test_liked_slot_does_not_fire_above_nine_percent(app_module, monkeypatch):
    app_module.likes_dict = {B: {"👍": 3}}
    _force_roll(monkeypatch, app_module, 0.091)
    assert set(_next_links(app_module)) - {B}, "every pick came from the liked slot"


def test_liked_slot_weights_by_sqrt_of_reactions(app_module, monkeypatch):
    app_module.likes_dict = {B: {"👍": 1}, C: {"👍": 60, "🔥": 40}}
    _force_roll(monkeypatch, app_module, LIKED_ROLL)
    links = _next_links(app_module, draws=2200)
    assert set(links) == {B, C}
    ratio = links.count(C) / links.count(B)
    # sqrt(100) / sqrt(1) = 10. Unweighted would be 1, linear would be 100.
    assert 6 < ratio < 16, f"100-like post drawn {ratio:.1f}x as often as 1-like post"


def test_liked_slot_skips_seen_posts(app_module, monkeypatch):
    app_module.likes_dict = {B: {"👍": 3}}
    _force_roll(monkeypatch, app_module, LIKED_ROLL)
    links = _next_links(app_module, seen={app_module._hash_url(B)})
    assert B not in links


def test_liked_slot_ignores_posts_whose_reactions_dropped_to_zero(
    app_module, monkeypatch
):
    app_module.likes_dict = {B: {"👍": 0}}
    _force_roll(monkeypatch, app_module, LIKED_ROLL)
    assert set(_next_links(app_module)) - {B}


def test_liked_slot_is_blogs_only(app_module, monkeypatch):
    app_module.likes_dict = {B: {"👍": 3}}
    _force_roll(monkeypatch, app_module, LIKED_ROLL)
    # Mode 5 (flagged) over the same posts: no slot, so B does not win every pick.
    assert set(_next_links(app_module, mode=5)) - {B}


def _next_button_href(body):
    match = re.search(r'<a href="([^"]+)" class="stumble-link btn next-button"', body)
    assert match, "page rendered no Next button"
    return match.group(1)


def test_index_next_link_never_leaves_blogs_for_a_liked_video(
    client, app_module, monkeypatch
):
    video = entry("https://www.youtube.com/watch?v=abc123", "A liked video")
    app_module.urls_yt_cache = [video]
    app_module.urls_liked_cache = [video]
    app_module.likes_dict = {video.link: {"👍": 5}}
    _force_roll(monkeypatch, app_module, LIKED_ROLL)
    res = client.get(f"/?url={A}")
    assert "youtube" not in _next_button_href(res.get_data(as_text=True))


def test_like_target_next_link_never_leaves_blogs_for_a_liked_video(
    client, app_module, monkeypatch
):
    for name in ("_emb_matrix", "_emb_urls", "_emb_url_to_idx"):
        monkeypatch.setattr(app_module, name, getattr(app_module, name))
    app_module._build_embedding_matrix(
        {e.link: [1.0, 0.0] for e in app_module.urls_cache}
    )
    video = entry("https://www.youtube.com/watch?v=abc123", "A liked video")
    app_module.urls_yt_cache = [video]
    app_module.urls_liked_cache = [video]
    app_module.likes_dict = {video.link: {"👍": 5}}
    _force_roll(monkeypatch, app_module, LIKED_ROLL)
    res = client.get(f"/api/like-target?url={A}")
    post = res.get_json()["post"]
    assert post is not None, "no similar post was resolved"
    assert post["next_link"] and "youtube" not in post["next_link"]


def test_deck_search_never_queues_liked_posts_outside_results(
    client, app_module, monkeypatch
):
    _searchable(app_module)
    app_module.likes_dict = {"https://k.example/1": {"👍": 5}}
    _force_roll(monkeypatch, app_module, LIKED_ROLL)
    res = client.get("/api/deck?search=rust&count=3&url=https://r.example/1")
    links = [post["url"] for post in res.get_json()["posts"]]
    assert set(links) == {"https://r.example/2", "https://r.example/3"}


def test_index_next_link_never_leaves_search_results(client, app_module, monkeypatch):
    _searchable(app_module)
    app_module.likes_dict = {"https://k.example/1": {"👍": 5}}
    _force_roll(monkeypatch, app_module, LIKED_ROLL)
    res = client.get("/?search=rust&url=https://r.example/1")
    assert "r.example" in _next_button_href(res.get_data(as_text=True))


def test_deck_cat_never_queues_liked_posts_outside_category(
    client, app_module, monkeypatch
):
    app_module.likes_dict = {C: {"👍": 5}}
    _force_roll(monkeypatch, app_module, LIKED_ROLL)
    res = client.get(f"/api/deck?cat=tech&count=3&url={A}")
    assert [post["url"] for post in res.get_json()["posts"]] == [B]


# --- entry points share the picker ----------------------------------------------

# The first page load and /api/random have no current post, but they weight the
# pool the same way Next does.

def test_api_random_weights_domains_equally(client, app_module):
    app_module.urls_cache = _one_big_domain()
    hits = 0
    for _ in range(400):
        client.delete_cookie("seen", domain="localhost")
        hits += client.get("/api/random").get_json()["url"] == "https://small.example/1"
    assert 0.35 < hits / 400 < 0.65, f"single-post domain got {hits / 400:.0%}"


def test_api_random_takes_the_liked_slot(client, app_module, monkeypatch):
    app_module.likes_dict = {B: {"👍": 3}}
    _force_roll(monkeypatch, app_module, LIKED_ROLL)
    assert _random_links(client, "") == {B}


def test_api_random_liked_slot_is_blogs_only(client, app_module, monkeypatch):
    app_module.likes_dict = {"https://comic.example/1": {"👍": 3}}
    _force_roll(monkeypatch, app_module, LIKED_ROLL)
    assert _random_links(client, "comic") == {
        "https://comic.example/1",
        "https://comic.example/2",
    }


def test_first_load_weights_domains_equally(client, app_module):
    app_module.urls_cache = _one_big_domain()
    hits = 0
    for _ in range(400):
        client.delete_cookie("seen", domain="localhost")
        location = client.get("/").headers["Location"]
        hits += "small.example" in location
    assert 0.35 < hits / 400 < 0.65, f"single-post domain got {hits / 400:.0%}"


def test_first_load_takes_the_liked_slot(client, app_module, monkeypatch):
    app_module.likes_dict = {B: {"👍": 3}}
    _force_roll(monkeypatch, app_module, LIKED_ROLL)
    for _ in range(20):
        client.delete_cookie("seen", domain="localhost")
        assert "b.example" in client.get("/").headers["Location"]


# --- non-embeddable domains ----------------------------------------------------

# Tumblr sends X-Frame-Options: deny, so an iframe pointed at it renders blank.
# Those posts are dropped at ingest and never reach any cache.

def test_no_embed_flags_tumblr(app_module):
    assert app_module._is_embeddable("https://a.example/1") is True
    assert app_module._is_embeddable("https://bogleech.tumblr.com/post/1") is False
    # Subdomains and the apex are both blocked.
    assert app_module._is_embeddable("https://www.tumblr.com/x") is False
    assert app_module._is_embeddable("https://tumblr.com/x") is False
    # Lookalikes are not: the match is on a host-label boundary, not substring.
    assert app_module._is_embeddable("https://nottumblr.com/x") is True
    assert app_module._is_embeddable("https://tumblr.com.evil.example/x") is True


# --- category and cookie paths -------------------------------------------------

# The deck is fetched with same-origin credentials, so the cookie-driven filters
# have to apply there too or Next escapes the user's chosen topic.

def test_deck_respects_sticky_cat_cookie(client):
    client.set_cookie("sw_sticky_cat", "art", domain="localhost")
    res = client.get("/api/deck?count=4&url=https://c.example/3")
    links = [p["url"] for p in res.get_json()["posts"]]
    assert links == ["https://d.example/4"]


def test_deck_respects_excluded_cats_cookie(client):
    client.set_cookie("sw_excluded_cats", "tech", domain="localhost")
    res = client.get("/api/deck?count=5&url=https://c.example/3")
    links = [p["url"] for p in res.get_json()["posts"]]
    assert links, "excluded-cats cookie emptied the deck"
    assert "https://a.example/1" not in links
    assert "https://b.example/2" not in links


def test_deck_cat_param_overrides_sticky_cookie(client):
    client.set_cookie("sw_sticky_cat", "art", domain="localhost")
    res = client.get("/api/deck?cat=tech&count=4&url=https://a.example/1")
    links = [p["url"] for p in res.get_json()["posts"]]
    assert links == ["https://b.example/2"]


def test_deck_page_url_round_trips_cat(client):
    res = client.get("/api/deck?cat=art&count=1&url=https://c.example/3")
    post = res.get_json()["posts"][0]
    assert "cat=art" in post["page_url"]


def test_deck_recent_mode_walks_in_order(client, app_module):
    ordered = sorted(app_module.urls_cache, key=lambda e: e.updated, reverse=True)
    res = client.get(f"/api/deck?recent&count=2&url={ordered[0].link}")
    links = [p["url"] for p in res.get_json()["posts"]]
    assert links == [ordered[1].link, ordered[2].link]


def test_deck_sticky_cookie_ignored_outside_blog_mode(client):
    # _resolve_current_cat only honours the sticky cookie for mode 0, so comics
    # must not be filtered by a leftover blog category.
    client.set_cookie("sw_sticky_cat", "art", domain="localhost")
    res = client.get("/api/deck?comic&count=2&url=https://comic.example/1")
    assert res.status_code == 200
    assert [p["url"] for p in res.get_json()["posts"]] == ["https://comic.example/2"]


def test_index_search_and_deck_agree_on_pool(client, app_module):
    """The no-JS next anchor and the deck must not disagree about the pool."""
    _searchable(app_module)
    res = client.get("/?search=rust&url=https://r.example/1", follow_redirects=True)
    body = res.get_data(as_text=True)
    assert "k.example" not in body, "index leaked a non-matching post"
    deck = client.get("/api/deck?search=rust&count=4&url=https://r.example/1")
    for post in deck.get_json()["posts"]:
        assert "k.example" not in post["url"]


# --- /api/random --------------------------------------------------------------

def _random_links(client, query, draws=30):
    links = set()
    for _ in range(draws):
        client.delete_cookie("seen", domain="localhost")
        res = client.get(f"/api/random?{query}")
        assert res.status_code == 200
        links.add(res.get_json()["url"])
    return links


def test_api_random_drops_excluded_cats(client):
    links = _random_links(client, "exclude_cats=tech,uncategorized")
    assert links == {"https://c.example/3", "https://d.example/4"}


def test_api_random_ignores_unknown_excluded_cats(client):
    links = _random_links(client, "exclude_cats=nope,tech")
    assert links == {"https://c.example/3", "https://d.example/4", "https://e.example/5"}


def test_api_random_chosen_cat_overrides_excluded_cats(client):
    links = _random_links(client, "cat=tech&exclude_cats=tech")
    assert links == {"https://a.example/1", "https://b.example/2"}


def test_api_random_excluded_cats_only_apply_to_blogs(client):
    links = _random_links(client, "comic&exclude_cats=uncategorized")
    assert links == {"https://comic.example/1", "https://comic.example/2"}


SPAM = "https://spam.example/1"


def test_api_random_never_returns_spam(client, app_module):
    app_module.urls_cache = [
        entry(A, "Alpha", ["tech"]),
        entry(SPAM, "Buy now", ["spam"]),
        entry("https://both.example/1", "Tagged twice", ["tech", "spam"]),
    ]
    assert _random_links(client, "") == {A}
    assert _random_links(client, "cat=tech") == {A}
    assert _random_links(client, "exclude_cats=art") == {A}


def test_api_random_never_returns_spam_in_liked_mode(client, app_module):
    app_module.urls_liked_cache = [
        entry(A, "Alpha", ["tech"]),
        entry(SPAM, "Buy now", ["spam"]),
    ]
    assert _random_links(client, "liked") == {A}


def test_api_random_only_spam_left_is_404(client, app_module):
    app_module.urls_cache = [entry(SPAM, "Buy now", ["spam"])]
    assert client.get("/api/random").status_code == 404


def test_api_random_spam_category_can_be_asked_for(client, app_module):
    # Same as the web: ?cat=spam is how the spam bucket gets reviewed.
    app_module.urls_cache = [
        entry(A, "Alpha", ["tech"]),
        entry(SPAM, "Buy now", ["spam"]),
    ]
    assert _random_links(client, "cat=spam") == {SPAM}


def test_api_random_everything_excluded_is_404(client):
    res = client.get("/api/random?exclude_cats=tech,art,uncategorized")
    assert res.status_code == 404


# --- asset versioning -----------------------------------------------------------

def _static_hash(app_module, filename):
    import hashlib
    import os

    with open(os.path.join(app_module.app.static_folder, filename), "rb") as f:
        return hashlib.md5(f.read()).hexdigest()[:10]


def test_index_static_urls_carry_content_hash(client, app_module):
    # Pages are no-store, so a hash in the URL is what gets a changed script to
    # every reader on their next load, whatever their browser cached.
    res = client.get("/?url=https://a.example/1", follow_redirects=True)
    body = res.get_data(as_text=True)
    assert f"deck.js?v={_static_hash(app_module, 'deck.js')}" in body
    assert f"style.css?v={_static_hash(app_module, 'style.css')}" in body


def test_static_url_changes_when_file_changes(app_module, tmp_path, monkeypatch):
    import os

    monkeypatch.setattr(app_module.app, "static_folder", str(tmp_path))
    asset = tmp_path / "x.js"
    asset.write_text("one")
    with app_module.app.test_request_context():
        first = flask.url_for("static", filename="x.js")
    asset.write_text("two")
    os.utime(asset, (1, 1))  # a new mtime, as a deploy or an edit gives it
    with app_module.app.test_request_context():
        second = flask.url_for("static", filename="x.js")
    assert first != second


def test_explicit_static_version_is_kept(app_module):
    with app_module.app.test_request_context():
        url = flask.url_for("static", filename="favicon.png", v="pinned")
    assert url.endswith("v=pinned")


def test_deck_reports_the_version_the_page_ships(client, app_module):
    # deck.js compares the two to spot a tab left open across a deploy; they
    # must agree on a page served by the same process.
    page = client.get("/?url=https://a.example/1", follow_redirects=True)
    meta = f'name="sw-asset-version" content="{app_module.ASSET_VERSION}"'
    assert meta in page.get_data(as_text=True)
    res = client.get("/api/deck?url=https://a.example/1&count=1")
    assert json.loads(res.data)["version"] == app_module.ASSET_VERSION
