"""Unit tests for wp-bulk-mcp using httpx.MockTransport (no live WordPress)."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from wp_bulk_mcp import server


@pytest.fixture
def settings() -> server.Settings:
    return server.Settings(
        wp_url="https://example.com",
        wp_user="admin",
        wp_app_password="1234 5678 abcd",
    )


def patch_client(
    monkeypatch: pytest.MonkeyPatch,
    settings: server.Settings,
    handler,
) -> None:
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        server,
        "_build_client",
        lambda: server.WordPressClient(settings, transport=transport),
    )


def test_load_settings_reports_missing_variables() -> None:
    with pytest.raises(server.ConfigurationError, match="WP_URL") as excinfo:
        server.load_settings(env={})
    assert "WP_USER" in str(excinfo.value)
    assert "WP_APP_PASSWORD" in str(excinfo.value)


def test_load_settings_rejects_bad_concurrency() -> None:
    env = {
        "WP_URL": "https://example.com",
        "WP_USER": "admin",
        "WP_APP_PASSWORD": "secret",
        "WP_MAX_CONCURRENCY": "not-a-number",
    }
    with pytest.raises(server.ConfigurationError, match="WP_MAX_CONCURRENCY"):
        server.load_settings(env=env)


async def test_create_wp_post_returns_id_and_edit_url(
    monkeypatch: pytest.MonkeyPatch, settings: server.Settings
) -> None:
    captured: dict[str, object] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        captured["method"] = request.method
        captured["path"] = request.url.path
        captured["authorization"] = request.headers.get("authorization")
        captured["payload"] = json.loads(request.content)
        return httpx.Response(
            201,
            json={
                "id": 42,
                "link": "https://example.com/hello/",
                "status": "draft",
                "title": {"rendered": "Hello"},
            },
        )

    patch_client(monkeypatch, settings, handler)

    result = await server.create_wp_post(
        "Hello",
        "<p>Hi</p>",
        status="draft",
        categories=[3],
        tags=[7],
        slug="hello",
    )

    assert result["ok"] is True
    assert result["post_id"] == 42
    assert result["title"] == "Hello"
    assert result["edit_url"] == (
        "https://example.com/wp-admin/post.php?post=42&action=edit"
    )
    assert captured["method"] == "POST"
    assert captured["path"] == "/wp-json/wp/v2/posts"
    assert str(captured["authorization"]).startswith("Basic ")
    payload = captured["payload"]
    assert isinstance(payload, dict)
    assert payload["title"] == "Hello"
    assert payload["content"] == "<p>Hi</p>"
    assert payload["status"] == "draft"
    assert payload["categories"] == [3]
    assert payload["tags"] == [7]
    assert payload["slug"] == "hello"


async def test_create_wp_post_rejects_invalid_status() -> None:
    result = await server.create_wp_post("Hello", "Body", status="archive")
    assert result["ok"] is False
    assert "status" in result["error"]


@pytest.mark.parametrize("status_code", [401, 403])
async def test_auth_errors_are_actionable(
    monkeypatch: pytest.MonkeyPatch,
    settings: server.Settings,
    status_code: int,
) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status_code,
            json={"code": "unauthorized", "message": "Not allowed."},
        )

    patch_client(monkeypatch, settings, handler)

    result = await server.create_wp_post("Hello", "Body")
    assert result["ok"] is False
    assert str(status_code) in result["error"]
    assert "WP_APP_PASSWORD" in result["error"]
    assert "Application Password" in result["error"]


async def test_missing_env_is_reported_by_tool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail() -> server.Settings:
        raise server.ConfigurationError(
            "Missing required WordPress environment variable(s): WP_URL, "
            "WP_USER, WP_APP_PASSWORD. Add them to your .env file."
        )

    monkeypatch.setattr(server, "load_settings", fail)

    result = await server.create_wp_post("Hello", "Body")
    assert result["ok"] is False
    assert "WP_URL" in result["error"]
    assert ".env" in result["error"]


async def test_bulk_publish_from_csv_limits_concurrency(
    monkeypatch: pytest.MonkeyPatch, settings: server.Settings, tmp_path
) -> None:
    csv_path = tmp_path / "posts.csv"
    csv_path.write_text(
        "title,content,status,categories,tags\n"
        + "".join(
            f"Post {index},Body {index},draft,3;4,7 8\n" for index in range(1, 6)
        ),
        encoding="utf-8",
    )

    active = 0
    max_active = 0
    lock = asyncio.Lock()

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal active, max_active
        async with lock:
            active += 1
            max_active = max(max_active, active)
        await asyncio.sleep(0.01)
        payload = json.loads(request.content)
        post_id = 100 + int(payload["title"].split()[-1])
        async with lock:
            active -= 1
        return httpx.Response(
            201,
            json={
                "id": post_id,
                "link": f"https://example.com/post-{post_id}/",
                "status": "draft",
                "title": {"rendered": payload["title"]},
            },
        )

    patch_client(monkeypatch, settings, handler)

    result = await server.bulk_publish_from_csv(str(csv_path))

    assert result["ok"] is True
    assert result["total_rows"] == 5
    assert result["succeeded"] == 5
    assert result["failed"] == 0
    assert [item["row"] for item in result["results"]] == [2, 3, 4, 5, 6]
    assert max_active <= 3
    assert result["results"][0]["post_id"] == 101


async def test_bulk_publish_reports_invalid_rows(
    monkeypatch: pytest.MonkeyPatch, settings: server.Settings, tmp_path
) -> None:
    csv_path = tmp_path / "posts.csv"
    csv_path.write_text(
        "title,content,status,categories,tags\n"
        "Good,Body,draft,,\n"
        "Bad,Body,archive,,\n",
        encoding="utf-8",
    )

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            201,
            json={"id": 1, "link": "https://example.com/good/", "status": "draft"},
        )

    patch_client(monkeypatch, settings, handler)

    result = await server.bulk_publish_from_csv(str(csv_path))

    assert result["ok"] is True
    assert result["succeeded"] == 1
    assert result["failed"] == 1
    assert result["results"][1]["status"] == "failed"
    assert "status" in result["results"][1]["error"]


async def test_bulk_publish_rejects_missing_file(tmp_path) -> None:
    missing = tmp_path / "nope.csv"
    result = await server.bulk_publish_from_csv(str(missing))
    assert result["ok"] is False
    assert "CSV file not found" in result["error"]


async def test_get_wp_taxonomies_fetches_all_pages(
    monkeypatch: pytest.MonkeyPatch, settings: server.Settings
) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        page = int(request.url.params.get("page", "1"))

        if path.endswith("/categories"):
            if page == 1:
                return httpx.Response(
                    200,
                    json=[{"id": 1, "name": "News", "slug": "news", "count": 4}],
                    headers={"X-WP-TotalPages": "2", "X-WP-Total": "2"},
                )
            return httpx.Response(
                200,
                json=[{"id": 2, "name": "Tips", "slug": "tips", "count": 9}],
                headers={"X-WP-TotalPages": "2", "X-WP-Total": "2"},
            )

        if path.endswith("/tags"):
            return httpx.Response(
                200,
                json=[{"id": 11, "name": "SEO", "slug": "seo", "count": 2}],
                headers={"X-WP-TotalPages": "1", "X-WP-Total": "1"},
            )

        return httpx.Response(404, json={"message": "not found"})

    patch_client(monkeypatch, settings, handler)

    result = await server.get_wp_taxonomies()

    assert result["ok"] is True
    assert [item["id"] for item in result["categories"]] == [1, 2]
    assert [item["name"] for item in result["tags"]] == ["SEO"]
    assert result["counts"] == {"categories": 2, "tags": 1}
    assert result["site_url"] == "https://example.com"


async def test_update_wp_post_status(
    monkeypatch: pytest.MonkeyPatch, settings: server.Settings
) -> None:
    captured: dict[str, object] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        captured["payload"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "id": 42,
                "status": "publish",
                "link": "https://example.com/hello/",
            },
        )

    patch_client(monkeypatch, settings, handler)

    result = await server.update_wp_post_status(42, "publish")

    assert result["ok"] is True
    assert result["status"] == "publish"
    assert result["edit_url"].endswith("post=42&action=edit")
    assert captured["path"] == "/wp-json/wp/v2/posts/42"
    assert captured["payload"] == {"status": "publish"}


async def test_update_wp_post_status_rejects_unsupported_status() -> None:
    result = await server.update_wp_post_status(42, "archive")
    assert result["ok"] is False
    assert "status" in result["error"]


async def test_all_four_tools_are_registered() -> None:
    tools = await server.mcp.list_tools()
    names = {tool.name for tool in tools}
    assert names == {
        "create_wp_post",
        "bulk_publish_from_csv",
        "get_wp_taxonomies",
        "update_wp_post_status",
    }
