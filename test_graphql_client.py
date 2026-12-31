"""Smoke & regression tests for graphql_client.py."""
from __future__ import annotations

from unittest.mock import MagicMock

import requests

from graphql_client import (
    GraphQLAuthError,
    GraphQLCancelledError,
    GraphQLPersistedClient,
    GraphQLRateLimitError,
    GraphQLResponseError,
    GraphQLTimeoutError,
    import_from_bearer_token,
    parse_tracks_response,
)


def test_nested_playlistv2_cyrillic_japanese_multi_artist_and_v3_fallback() -> None:
    """Smoke test: playlistV2 -> content -> items with itemV2, itemV3 fallback,
    Cyrillic, Japanese, multiple artists, maxWidth/maxHeight covers, and duration fallback.
    """
    payload = {
        "data": {
            "playlistV2": {
                "content": {
                    "totalCount": 3,
                    "items": [
                        # 1. itemV2 -> data: Cyrillic + multiple artists + width/height
                        {
                            "itemV2": {
                                "data": {
                                    "name": "Группа крови",
                                    "uri": "media:track:cyrillic001",
                                    "trackDuration": {"totalMilliseconds": 284500},
                                    "artists": {
                                        "items": [
                                            {"profile": {"name": "Кино"}},
                                            {"profile": {"name": "Виктор Цой"}},
                                        ]
                                    },
                                    "albumOfTrack": {
                                        "name": "Группа крови (Remastered)",
                                        "coverArt": {
                                            "sources": [
                                                {"width": 64, "height": 64, "url": "https://cdn.example.invalid/k64.jpg"},
                                                {"width": 640, "height": 640, "url": "https://cdn.example.invalid/k640.jpg"},
                                                {"width": 300, "height": 300, "url": "https://cdn.example.invalid/k300.jpg"},
                                            ]
                                        },
                                    },
                                }
                            }
                        },
                        # 2. itemV3 -> data fallback: Japanese + contributors + identityTrait
                        #    + visualIdentityTrait (maxWidth/maxHeight) + duration(seconds, nanoSeconds)
                        {
                            "itemV2": {"data": None},
                            "itemV3": {
                                "data": {
                                    "uri": "media:track:jp002",
                                    "identityTrait": {"name": "夜に駆ける (Racing into the Night)"},
                                    "contributors": {
                                        "items": [
                                            {"name": "YOASOBI"},
                                            {"name": "Ayase"},
                                            {"name": "ikura"},
                                        ]
                                    },
                                    "contentHierarchyParent": {
                                        "identityTrait": {"name": "THE BOOK"}
                                    },
                                    "visualIdentityTrait": {
                                        "squareCoverImage": {
                                            "image": {
                                                "data": {
                                                    "sources": [
                                                        {
                                                            "maxWidth": 300,
                                                            "maxHeight": 300,
                                                            "url": "https://cdn.example.invalid/jp300.jpg",
                                                        },
                                                        {
                                                            "maxWidth": 1000,
                                                            "maxHeight": 1000,
                                                            "url": "https://cdn.example.invalid/jp1000.jpg",
                                                        },
                                                    ]
                                                }
                                            }
                                        }
                                    },
                                    "duration": {
                                        "seconds": 261,
                                        "nanoSeconds": 456_000_000,
                                    },
                                }
                            },
                        },
                        # 3. Null / broken item should be safely skipped without crashing
                        {
                            "itemV2": None,
                            "itemV3": {"data": {"artists": None, "albumOfTrack": None}},
                        },
                    ],
                }
            }
        }
    }

    tracks = parse_tracks_response(payload)
    assert len(tracks) == 2

    assert tracks[0] == {
        "title": "Группа крови",
        "artist": "Кино, Виктор Цой",
        "album": "Группа крови (Remastered)",
        "cover_url": "https://cdn.example.invalid/k640.jpg",
        "duration_ms": 284500,
        "uri": "media:track:cyrillic001",
    }

    assert tracks[1] == {
        "title": "夜に駆ける (Racing into the Night)",
        "artist": "YOASOBI, Ayase, ikura",
        "album": "THE BOOK",
        "cover_url": "https://cdn.example.invalid/jp1000.jpg",
        "duration_ms": 261456,
        "uri": "media:track:jp002",
    }


def test_legacy_collection_and_flat_structures() -> None:
    """Backward compatibility with collection.items.trackWrap and flat dicts."""
    legacy_payload = {
        "data": {
            "collection": {
                "items": [
                    {
                        "trackWrap": {
                            "data": {
                                "name": "Example Track Title",
                                "uri": "media:track:12epYxzmLOXyd3bMMM7ELE",
                                "trackDuration": {"totalMilliseconds": 170156},
                                "artists": {
                                    "items": [{"profile": {"name": "Example Artist"}}]
                                },
                                "albumOfTrack": {
                                    "name": "Example Album",
                                    "coverArt": {
                                        "sources": [
                                            {"height": 640, "width": 640, "url": "https://cdn.example.invalid/640.jpg"},
                                            {"height": 64, "width": 64, "url": "https://cdn.example.invalid/64.jpg"},
                                        ]
                                    },
                                },
                            }
                        }
                    }
                ]
            }
        }
    }

    parsed = parse_tracks_response(legacy_payload)
    assert parsed == [
        {
            "title": "Example Track Title",
            "artist": "Example Artist",
            "album": "Example Album",
            "cover_url": "https://cdn.example.invalid/640.jpg",
            "duration_ms": 170156,
            "uri": "media:track:12epYxzmLOXyd3bMMM7ELE",
        }
    ]

    flat_items = [
        {
            "name": "怪獣の花唄",
            "uri": "media:track:flat001",
            "artists": {"items": [{"name": "Vaundy"}]},
            "album": "strobo",
            "cover_url": "https://cdn.example.invalid/flat.jpg",
            "duration_ms": 224000,
        }
    ]
    assert parse_tracks_response(flat_items) == [
        {
            "title": "怪獣の花唄",
            "artist": "Vaundy",
            "album": "strobo",
            "cover_url": "https://cdn.example.invalid/flat.jpg",
            "duration_ms": 224000,
            "uri": "media:track:flat001",
        }
    ]


def test_pagination_inaccurate_total_count_and_empty_stop() -> None:
    """Must NOT stop early when totalCount is lower than actual items; stops on empty page."""
    sess = MagicMock(spec=requests.Session)
    sess.headers = {}

    def make_item(idx: int) -> dict:
        return {
            "itemV2": {
                "data": {
                    "name": f"Трек {idx}",
                    "uri": f"media:track:{idx}",
                    "artists": {"items": [{"profile": {"name": "Исполнитель"}}]},
                    "trackDuration": {"totalMilliseconds": 180000},
                }
            }
        }

    # Server claims totalCount=2, but actually returns 4 items across 2 pages + empty 3rd page
    r1 = MagicMock(status_code=200)
    r1.json.return_value = {"data": {"playlistV2": {"content": {"totalCount": 2, "items": [make_item(1), make_item(2)]}}}}
    r2 = MagicMock(status_code=200)
    r2.json.return_value = {"data": {"playlistV2": {"content": {"totalCount": 2, "items": [make_item(3), make_item(4)]}}}}
    r3 = MagicMock(status_code=200)
    r3.json.return_value = {"data": {"playlistV2": {"content": {"totalCount": 2, "items": []}}}}
    sess.post.side_effect = [r1, r2, r3]

    progress = []
    tracks = import_from_bearer_token(
        endpoint_url="https://api.example.invalid/query",
        bearer_token="test-token",
        operation_name="fetchPlaylist",
        sha256_hash="deadbeef",
        extra_variables={"uri": "media:playlist:123"},
        limit=2,
        on_progress=lambda fetched, total: progress.append((fetched, total)),
        session=sess,
    )

    assert [t["uri"] for t in tracks] == [
        "media:track:1",
        "media:track:2",
        "media:track:3",
        "media:track:4",
    ]
    assert progress == [(2, 2), (4, 4)]
    assert sess.post.call_count == 3


def test_pagination_stops_on_repeated_uris() -> None:
    """Stops explicitly if the server repeats already-seen URIs (prevents infinite loop)."""
    sess = MagicMock(spec=requests.Session)
    sess.headers = {}

    item = {
        "itemV2": {
            "data": {
                "name": "Loop Track",
                "uri": "media:track:same",
            }
        }
    }
    r1 = MagicMock(status_code=200)
    r1.json.return_value = {"data": {"playlistV2": {"content": {"items": [item]}}}}
    r2 = MagicMock(status_code=200)
    r2.json.return_value = {"data": {"playlistV2": {"content": {"items": [item]}}}}
    sess.post.side_effect = [r1, r2]

    tracks = import_from_bearer_token(
        endpoint_url="https://api.example.invalid/query",
        bearer_token="test-token",
        operation_name="fetchPlaylist",
        sha256_hash="deadbeef",
        limit=1,
        session=sess,
    )
    assert len(tracks) == 1
    assert sess.post.call_count == 2


def test_cancellation_and_errors() -> None:
    """Verify cancel_check and HTTP/timeout/GraphQL error handling."""
    sess = MagicMock(spec=requests.Session)
    sess.headers = {}

    # Cancellation before first request
    try:
        import_from_bearer_token(
            endpoint_url="https://api.example.invalid/query",
            bearer_token="tok",
            operation_name="op",
            sha256_hash="hash",
            cancel_check=lambda: True,
            session=sess,
        )
        assert False, "Expected GraphQLCancelledError"
    except GraphQLCancelledError:
        assert sess.post.call_count == 0

    client = GraphQLPersistedClient(
        "https://api.example.invalid/query",
        "tok",
        "op",
        "hash",
        backoff_factor=0.0,
        max_retries=2,
        session=sess,
    )

    sess.post.side_effect = [MagicMock(status_code=401)]
    try:
        client.fetch_page()
        assert False, "Expected GraphQLAuthError"
    except GraphQLAuthError:
        pass

    sess.post.side_effect = [MagicMock(status_code=429, headers={"Retry-After": "0"}) for _ in range(3)]
    try:
        client.fetch_page()
        assert False, "Expected GraphQLRateLimitError"
    except GraphQLRateLimitError:
        pass

    sess.post.side_effect = requests.Timeout("timeout")
    try:
        client.fetch_page()
        assert False, "Expected GraphQLTimeoutError"
    except GraphQLTimeoutError:
        pass

    r_err = MagicMock(status_code=200)
    r_err.json.return_value = {"errors": [{"message": "PersistedQueryNotFound"}]}
    sess.post.side_effect = [r_err]
    try:
        client.fetch_page()
        assert False, "Expected GraphQLResponseError"
    except GraphQLResponseError:
        pass


if __name__ == "__main__":
    test_nested_playlistv2_cyrillic_japanese_multi_artist_and_v3_fallback()
    test_legacy_collection_and_flat_structures()
    test_pagination_inaccurate_total_count_and_empty_stop()
    test_pagination_stops_on_repeated_uris()
    test_cancellation_and_errors()
    print("ALL SMOKE TESTS PASSED")
