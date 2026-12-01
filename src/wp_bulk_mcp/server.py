"""All server logic for wp-bulk-mcp by DotXeven.

Exposes four MCP tools backed by the WordPress REST API:

* ``create_wp_post``
* ``bulk_publish_from_csv``
* ``get_wp_taxonomies``
* ``update_wp_post_status``
"""

from __future__ import annotations

import asyncio
import csv
import os
import re
from pathlib import Path
from typing import Annotated, Any, Literal, Mapping

import httpx
from dotenv import find_dotenv, load_dotenv
from fastmcp import FastMCP
from pydantic import AnyHttpUrl, BaseModel, Field, ValidationError, field_validator

mcp = FastMCP(name="wp-bulk-mcp")

MAX_TAXONOMY_PAGES = 50

PostStatus = Literal["draft", "publish", "pending", "private", "future"]
UpdateStatus = Literal["draft", "publish", "private"]

TitleArg = Annotated[
    str, Field(min_length=1, max_length=1000, description="Post title.")
]
ContentArg = Annotated[
    str, Field(min_length=1, description="Post body as HTML or plain text.")
]
StatusArg = Annotated[
    PostStatus,
    Field(description="Post status: draft, publish, pending, private, or future."),
]
CategoriesArg = Annotated[
    list[int], Field(description="Existing WordPress category IDs.")
]
TagsArg = Annotated[list[int], Field(description="Existing WordPress tag IDs.")]
SlugArg = Annotated[str | None, Field(description="Optional URL slug.")]
FilePathArg = Annotated[str, Field(min_length=1, description="Path to a local CSV file.")]
PostIdArg = Annotated[int, Field(gt=0, description="WordPress post ID.")]
UpdateStatusArg = Annotated[
    UpdateStatus, Field(description="New status: draft, publish, or private.")
]


class ConfigurationError(RuntimeError):
    """Raised when WordPress credentials are missing or invalid."""


class WordPressError(RuntimeError):
    """Raised when the WordPress REST API cannot fulfill a request."""


class WordPressAuthError(WordPressError):
    """Raised for HTTP 401/403 responses."""


class Settings(BaseModel):
    """Validated WordPress connection settings."""

    wp_url: AnyHttpUrl
    wp_user: str = Field(min_length=1)
    wp_app_password: str = Field(min_length=1)
    max_concurrency: int = Field(default=3, ge=1, le=20)
    request_timeout: float = Field(default=30.0, gt=0)

    @field_validator("wp_user", "wp_app_password")
    @classmethod
    def _strip_credentials(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("must not be blank")
        return cleaned

    @property
    def base_url(self) -> str:
        return str(self.wp_url).rstrip("/")


class CreatePostInput(BaseModel):
    """Validated payload for a single post creation."""

    title: str = Field(min_length=1, max_length=1000)
    content: str = Field(min_length=1)
    status: PostStatus = "draft"
    categories: list[int] = Field(default_factory=list)
    tags: list[int] = Field(default_factory=list)
    slug: str | None = None


class BulkPublishInput(BaseModel):
    """Validated arguments for CSV bulk publishing."""

    file_path: str = Field(min_length=1)
    default_status: PostStatus = "draft"


class CsvRowInput(BaseModel):
    """Validated CSV row, ready to be sent to WordPress."""

    row_number: int = Field(gt=1)
    title: str = Field(min_length=1, max_length=1000)
    content: str = Field(min_length=1)
    status: PostStatus = "draft"
    categories: list[int] = Field(default_factory=list)
    tags: list[int] = Field(default_factory=list)

    def to_post_input(self) -> CreatePostInput:
        return CreatePostInput(
            title=self.title,
            content=self.content,
            status=self.status,
            categories=self.categories,
            tags=self.tags,
        )


class UpdatePostStatusInput(BaseModel):
    """Validated arguments for a status update."""

    post_id: int = Field(gt=0)
    status: UpdateStatus


def summarize_validation_error(exc: ValidationError) -> str:
    """Render Pydantic errors as a short, agent-friendly message."""
    parts: list[str] = []
    for error in exc.errors()[:5]:
        location = ".".join(str(part) for part in error.get("loc", ())) or "input"
        parts.append(f"{location}: {error.get('msg', 'invalid value')}")
    return "; ".join(parts) or str(exc)


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    """Load credentials from an explicit mapping, process env, or .env file."""
    if env is None:
        explicit_env_file = os.getenv("WP_ENV_FILE")
        if explicit_env_file:
            env_path = Path(explicit_env_file).expanduser()
            if not env_path.is_file():
                raise ConfigurationError(
                    f"WP_ENV_FILE points to a missing file: {env_path}. "
                    "Fix the path or remove WP_ENV_FILE to use automatic .env discovery."
                )
            load_dotenv(env_path, override=False)
        else:
            discovered = find_dotenv(usecwd=True)
            if discovered:
                load_dotenv(discovered, override=False)
        values: Mapping[str, str] = os.environ
    else:
        values = env

    missing = [
        name
        for name in ("WP_URL", "WP_USER", "WP_APP_PASSWORD")
        if not str(values.get(name, "")).strip()
    ]
    if missing:
        raise ConfigurationError(
            "Missing required WordPress environment variable(s): "
            + ", ".join(missing)
            + ". Add them to your .env file (see .env.example), pass them in the "
            "MCP client's env block, or set WP_ENV_FILE to an explicit .env path."
        )

    def env_number(name: str, default: str, cast: type) -> Any:
        raw = str(values.get(name, default)).strip()
        try:
            return cast(raw)
        except (TypeError, ValueError) as exc:
            raise ConfigurationError(
                f"{name} must be a number, got {raw!r}."
            ) from exc

    try:
        return Settings(
            wp_url=str(values["WP_URL"]).strip(),
            wp_user=str(values["WP_USER"]).strip(),
            wp_app_password=str(values["WP_APP_PASSWORD"]).strip(),
            max_concurrency=env_number("WP_MAX_CONCURRENCY", "3", int),
            request_timeout=env_number("WP_REQUEST_TIMEOUT", "30", float),
        )
    except ValidationError as exc:
        raise ConfigurationError(
            "Invalid WordPress configuration: " + summarize_validation_error(exc)
        ) from exc


def describe_http_error(response: httpx.Response) -> str:
    """Convert a WordPress error response into an actionable message."""
    code: str | None = None
    message: str | None = None
    try:
        payload = response.json()
    except ValueError:
        payload = None

    if isinstance(payload, Mapping):
        code = str(payload.get("code")) if payload.get("code") else None
        message = str(payload.get("message")) if payload.get("message") else None
    if message is None and response.text.strip():
        message = response.text.strip()[:400]

    detail = ""
    if code:
        detail += f" code={code}"
    if message:
        detail += f" message={message}"
    return f"WordPress returned HTTP {response.status_code}.{detail}"


def auth_error_message(status_code: int) -> str:
    return (
        f"WordPress authentication failed (HTTP {status_code}). Check WP_USER and "
        "WP_APP_PASSWORD in your .env. Create a fresh Application Password at "
        "WP Admin -> Users -> Profile -> Application Passwords, use HTTPS, and "
        "confirm your host does not strip the Authorization header."
    )


def rendered_value(value: Any) -> Any:
    """Unwrap WordPress ``{"rendered": ...}`` API fields."""
    if isinstance(value, Mapping) and "rendered" in value:
        return value["rendered"]
    return value


def header_int(headers: Mapping[str, str], name: str, default: int) -> int:
    try:
        return int(headers.get(name, default))
    except (TypeError, ValueError):
        return default


def as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _error_message(exc: Exception) -> str:
    if isinstance(exc, ValidationError):
        return "Invalid input: " + summarize_validation_error(exc)
    if isinstance(
        exc, (ConfigurationError, WordPressError, ValueError, OSError)
    ):
        return str(exc)
    return f"{type(exc).__name__}: {exc}"


def _parse_ids(raw: str | None) -> list[int]:
    if not raw or not raw.strip():
        return []
    tokens = [token for token in re.split(r"[;,\s]+", raw.strip()) if token]
    try:
        return [int(token) for token in tokens]
    except ValueError as exc:
        raise ValueError(f"expected numeric IDs, got {raw!r}") from exc


class WordPressClient:
    """Async WordPress REST client with a hard concurrency limit."""

    def __init__(
        self,
        settings: Settings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.settings = settings
        self._semaphore = asyncio.Semaphore(settings.max_concurrency)
        self._http = httpx.AsyncClient(
            base_url=f"{settings.base_url}/",
            auth=(settings.wp_user, settings.wp_app_password),
            headers={
                "Accept": "application/json",
                "User-Agent": "wp-bulk-mcp/1.0 (+https://dotxeven.com)",
            },
            timeout=settings.request_timeout,
            transport=transport,
        )

    async def __aenter__(self) -> "WordPressClient":
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _request(
        self, method: str, path: str, **kwargs: Any
    ) -> httpx.Response:
        async with self._semaphore:
            try:
                response = await self._http.request(method, path, **kwargs)
            except httpx.RequestError as exc:
                raise WordPressError(
                    f"Could not reach WordPress at {self.settings.base_url}: {exc}"
                ) from exc

        if response.status_code in (401, 403):
            raise WordPressAuthError(auth_error_message(response.status_code))

        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise WordPressError(describe_http_error(response)) from exc
        return response

    async def create_post(self, data: CreatePostInput) -> dict[str, Any]:
        payload = data.model_dump(exclude_none=True)
        response = await self._request(
            "POST", "wp-json/wp/v2/posts", json=payload
        )
        return response.json()

    async def update_post_status(
        self, post_id: int, status: UpdateStatus
    ) -> dict[str, Any]:
        response = await self._request(
            "POST", f"wp-json/wp/v2/posts/{post_id}", json={"status": status}
        )
        return response.json()

    async def get_taxonomies(self) -> dict[str, Any]:
        categories, tags = await asyncio.gather(
            self._fetch_terms("categories"), self._fetch_terms("tags")
        )
        return {
            "categories": categories,
            "tags": tags,
            "counts": {
                "categories": len(categories),
                "tags": len(tags),
            },
            "site_url": self.settings.base_url,
        }

    async def _fetch_terms(self, endpoint: str) -> list[dict[str, Any]]:
        path = f"wp-json/wp/v2/{endpoint}"
        base_params: dict[str, Any] = {
            "per_page": 100,
            "page": 1,
            "orderby": "name",
            "order": "asc",
        }
        response = await self._request("GET", path, params=base_params)
        items = as_list(response.json())
        total_pages = min(
            header_int(response.headers, "X-WP-TotalPages", 1), MAX_TAXONOMY_PAGES
        )

        if total_pages > 1:
            extra_responses = await asyncio.gather(
                *[
                    self._request(
                        "GET", path, params={**base_params, "page": page}
                    )
                    for page in range(2, total_pages + 1)
                ]
            )
            for extra in extra_responses:
                items.extend(as_list(extra.json()))

        return [summarize_term(item) for item in items if isinstance(item, Mapping)]


def summarize_term(item: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": item.get("id"),
        "name": rendered_value(item.get("name")),
        "slug": item.get("slug"),
        "count": item.get("count"),
    }


def summarize_post(post: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "post_id": post.get("id"),
        "link": post.get("link"),
        "status": post.get("status"),
        "title": rendered_value(post.get("title")),
    }


def post_edit_url(base_url: str, post_id: Any) -> str:
    return f"{base_url}/wp-admin/post.php?post={post_id}&action=edit"


def _build_client() -> WordPressClient:
    """Factory kept separate so tests can inject a MockTransport client."""
    return WordPressClient(load_settings())


def _read_csv(
    path: Path, default_status: PostStatus
) -> tuple[list[CsvRowInput], list[dict[str, Any]]]:
    rows: list[CsvRowInput] = []
    failures: list[dict[str, Any]] = []

    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if not reader.fieldnames:
            raise ValueError(
                "CSV needs a header row: title,content,status,categories,tags"
            )
        reader.fieldnames = [
            name.strip().lower() if name else "" for name in reader.fieldnames
        ]
        missing = {"title", "content"} - set(reader.fieldnames)
        if missing:
            raise ValueError(
                "CSV is missing required column(s): " + ", ".join(sorted(missing))
            )

        for row_number, row in enumerate(reader, start=2):
            title = (row.get("title") or "").strip()
            try:
                rows.append(
                    CsvRowInput(
                        row_number=row_number,
                        title=title,
                        content=row.get("content") or "",
                        status=(row.get("status") or "").strip() or default_status,
                        categories=_parse_ids(row.get("categories")),
                        tags=_parse_ids(row.get("tags")),
                    )
                )
            except (ValidationError, ValueError) as exc:
                failures.append(
                    {
                        "row": row_number,
                        "title": title,
                        "status": "failed",
                        "error": _error_message(exc),
                    }
                )

    return rows, failures


async def _publish_row(
    client: WordPressClient, row: CsvRowInput
) -> dict[str, Any]:
    try:
        post = summarize_post(await client.create_post(row.to_post_input()))
        return {
            "row": row.row_number,
            "title": row.title,
            "status": "success",
            "post_id": post["post_id"],
            "edit_url": post_edit_url(client.settings.base_url, post["post_id"]),
            "link": post["link"],
        }
    except Exception as exc:
        return {
            "row": row.row_number,
            "title": row.title,
            "status": "failed",
            "error": _error_message(exc),
        }


async def create_wp_post(
    title: TitleArg,
    content: ContentArg,
    status: StatusArg = "draft",
    categories: CategoriesArg = [],
    tags: TagsArg = [],
    slug: SlugArg = None,
) -> dict[str, Any]:
    """Create one WordPress post and return its ID and admin edit URL.

    Args:
        title: Post title.
        content: Post body as HTML or plain text.
        status: draft, publish, pending, private, or future. Defaults to draft.
        categories: Existing category IDs. Use get_wp_taxonomies to find them.
        tags: Existing tag IDs. Use get_wp_taxonomies to find them.
        slug: Optional URL slug.

    Returns:
        ``{"ok": True, "post_id": ..., "edit_url": ...}`` on success, otherwise
        ``{"ok": False, "error": "..."}`` with an actionable message.
    """
    try:
        data = CreatePostInput(
            title=title,
            content=content,
            status=status,
            categories=categories,
            tags=tags,
            slug=slug,
        )
        async with _build_client() as client:
            post = summarize_post(await client.create_post(data))
            base_url = client.settings.base_url

        if post["post_id"] is None:
            raise WordPressError("WordPress did not return a post ID.")

        return {
            "ok": True,
            **post,
            "edit_url": post_edit_url(base_url, post["post_id"]),
        }
    except Exception as exc:
        return {"ok": False, "error": _error_message(exc)}


async def bulk_publish_from_csv(
    file_path: FilePathArg,
    default_status: StatusArg = "draft",
) -> dict[str, Any]:
    """Publish many posts from a local CSV with rate-limit-safe concurrency.

    Required columns: ``title,content``. Optional columns: ``status,categories,tags``.
    Category/tag cells accept comma-, semicolon-, or space-separated integer IDs.
    At most 3 WordPress requests run at the same time.

    Args:
        file_path: Absolute or relative path to a UTF-8 CSV file.
        default_status: Status used for rows without a ``status`` value.

    Returns:
        A summary with ``succeeded``, ``failed``, ``total_rows``, and one result
        entry per row. Row failures are reported individually, not raised.
    """
    try:
        args = BulkPublishInput(file_path=file_path, default_status=default_status)
        path = Path(args.file_path).expanduser().resolve()
        if not path.is_file():
            raise ValueError(f"CSV file not found: {path}")

        rows, results = _read_csv(path, args.default_status)
        async with _build_client() as client:
            results.extend(
                await asyncio.gather(*[_publish_row(client, row) for row in rows])
            )

        results.sort(key=lambda item: item["row"])
        succeeded = sum(1 for item in results if item["status"] == "success")
        return {
            "ok": True,
            "total_rows": len(results),
            "succeeded": succeeded,
            "failed": len(results) - succeeded,
            "results": results,
        }
    except Exception as exc:
        return {"ok": False, "error": _error_message(exc)}


async def get_wp_taxonomies() -> dict[str, Any]:
    """Fetch all WordPress categories and tags with IDs for accurate mapping.

    Returns:
        ``{"ok": True, "categories": [...], "tags": [...], "counts": {...}}``
        with ``id``, ``name``, ``slug``, and ``count`` for every term.
    """
    try:
        async with _build_client() as client:
            taxonomies = await client.get_taxonomies()
        return {"ok": True, **taxonomies}
    except Exception as exc:
        return {"ok": False, "error": _error_message(exc)}


async def update_wp_post_status(
    post_id: PostIdArg, status: UpdateStatusArg
) -> dict[str, Any]:
    """Change a post's status to draft, publish, or private.

    Args:
        post_id: WordPress post ID to update.
        status: New status — draft, publish, or private.

    Returns:
        ``{"ok": True, "post_id": ..., "status": ..., "edit_url": ...}``.
    """
    try:
        args = UpdatePostStatusInput(post_id=post_id, status=status)
        async with _build_client() as client:
            post = summarize_post(
                await client.update_post_status(args.post_id, args.status)
            )
            base_url = client.settings.base_url

        return {
            "ok": True,
            "post_id": args.post_id,
            "status": post["status"] or args.status,
            "edit_url": post_edit_url(base_url, args.post_id),
            "link": post["link"],
        }
    except Exception as exc:
        return {"ok": False, "error": _error_message(exc)}


mcp.tool()(create_wp_post)
mcp.tool()(bulk_publish_from_csv)
mcp.tool()(get_wp_taxonomies)
mcp.tool()(update_wp_post_status)
