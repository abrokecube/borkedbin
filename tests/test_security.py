import asyncio
import base64
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi import HTTPException
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine
from starlette.requests import Request

import database
import dependencies
import main_public
import ratelimit
from database import ApiKey, ContentItem
from utils import StaticAssets


class FakeSession:
    def __init__(self, *, fail_commit=False):
        self.items = {}
        self.pending = None
        self.fail_commit = fail_commit
        self.rolled_back = False

    def get(self, model, item_id):
        return self.items.get(item_id)

    def add(self, item):
        self.pending = item
        self.items[item.id] = item

    def commit(self):
        if self.fail_commit:
            raise RuntimeError("database unavailable")

    def rollback(self):
        self.rolled_back = True


class TrackedUpload:
    def __init__(self, content, filename, content_type):
        self._file = io.BytesIO(content)
        self.filename = filename
        self.content_type = content_type
        self.read_sizes = []
        self.closed = False

    async def read(self, size=-1):
        self.read_sizes.append(size)
        return self._file.read(size)

    async def close(self):
        self.closed = True
        self._file.close()


def request_for(path):
    return Request(
        {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": b"",
            "root_path": "",
            "headers": [],
            "client": ("test", 1234),
            "server": ("testserver", 80),
        }
    )


class UploadSecurityTests(unittest.TestCase):
    def setUp(self):
        self.api_key = ApiKey(key="test", allowed_types="*")

    def test_storage_name_is_server_controlled_and_raw_download_is_hardened(self):
        payload = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwC"
            "AAAAC0lEQVR42mP8/x8AAusB9Wl5nW0AAAAASUVORK5CYII="
        )
        upload = TrackedUpload(payload, r"..\..\outside.html", "text/html")
        session = FakeSession()

        with tempfile.TemporaryDirectory() as directory, patch.object(
            main_public.settings, "uploads_dir", directory
        ), patch.object(main_public, "MAX_BLOB_SIZE", 1), patch.object(
            main_public, "MAX_FILE_SIZE", 1024
        ), patch.object(main_public, "new_content_id", return_value="serverid"):
            result = asyncio.run(
                main_public.add_file(
                    file=upload,
                    title=None,
                    expires_in=None,
                    session=session,
                    api_key=self.api_key,
                )
            )
            item = session.items[result["id"]]
            stored_path = Path(item.file_path).resolve()

            self.assertEqual(stored_path.parent, Path(directory).resolve())
            self.assertNotIn("outside", stored_path.name)
            self.assertEqual(item.metadata_dict["filename"], r"..\..\outside.html")
            self.assertTrue(stored_path.is_file())
            self.assertTrue(upload.closed)
            self.assertTrue(upload.read_sizes)
            self.assertTrue(all(size == main_public.UPLOAD_CHUNK_SIZE for size in upload.read_sizes))

            raw_response = asyncio.run(main_public.get_raw_item(item.id, session))
            self.assertEqual(raw_response.headers["content-type"], "image/png")
            self.assertEqual(raw_response.headers["x-content-type-options"], "nosniff")
            self.assertEqual(
                raw_response.headers["content-disposition"],
                "attachment; filename*=UTF-8''outside.html",
            )

            stored_path.unlink()

    def test_oversized_upload_stops_chunked_read_and_removes_partial_file(self):
        upload = TrackedUpload(b"12345", "large.bin", "application/octet-stream")
        session = FakeSession()

        with tempfile.TemporaryDirectory() as directory, patch.object(
            main_public.settings, "uploads_dir", directory
        ), patch.object(main_public, "MAX_FILE_SIZE", 4), patch.object(
            main_public, "UPLOAD_CHUNK_SIZE", 2
        ), patch.object(main_public, "new_content_id", return_value="serverid"):
            with self.assertRaises(HTTPException) as raised:
                asyncio.run(
                    main_public.add_file(
                        file=upload,
                        title=None,
                        expires_in=None,
                        session=session,
                        api_key=self.api_key,
                    )
                )

            self.assertEqual(raised.exception.status_code, 413)
            self.assertEqual(upload.read_sizes, [2, 2, 2])
            self.assertTrue(upload.closed)
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_database_failure_removes_filesystem_upload(self):
        payload = b"\x89PNG\r\n\x1a\n" + (b"\x00" * 128)
        upload = TrackedUpload(payload, "image.png", "image/png")
        session = FakeSession(fail_commit=True)

        with tempfile.TemporaryDirectory() as directory, patch.object(
            main_public.settings, "uploads_dir", directory
        ), patch.object(main_public, "MAX_BLOB_SIZE", 1), patch.object(
            main_public, "MAX_FILE_SIZE", 1024
        ), patch.object(main_public, "new_content_id", return_value="serverid"):
            with self.assertRaises(HTTPException) as raised:
                asyncio.run(
                    main_public.add_file(
                        file=upload,
                        title=None,
                        expires_in=None,
                        session=session,
                        api_key=self.api_key,
                    )
                )

            self.assertEqual(raised.exception.status_code, 500)
            self.assertTrue(session.rolled_back)
            self.assertEqual(list(Path(directory).iterdir()), [])


class StaticAssetTests(unittest.TestCase):
    def test_asset_url_changes_when_file_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.css"
            path.write_text("a{}", encoding="utf-8")
            assets = StaticAssets({"/a.css": str(path)})
            first = assets.url("/a.css")
            self.assertRegex(first, r"^/a\.css\?v=[0-9a-f]{12}$")
            self.assertEqual(first, assets.url("/a.css"))

            path.write_text("a{color:red}", encoding="utf-8")
            self.assertNotEqual(first, assets.url("/a.css"))

    def test_static_pages_use_versioned_asset_urls(self):
        html = main_public.assets.render_page("static/index.html")

        self.assertIn(f'"{main_public.assets.url("/styles.css")}"', html)
        self.assertIn(f'"{main_public.assets.url("/theme.css")}"', html)
        self.assertNotIn('"/styles.css"', html)


class RenderingSecurityTests(unittest.TestCase):
    def test_markdown_keeps_normal_formatting_but_disables_active_content(self):
        item = ContentItem(
            id="markdown",
            type="markdown",
            content_text=(
                "# Heading\n\n**bold**\n\n"
                "<script>alert(1)</script>\n\n"
                "[unsafe](javascript:alert(2))\n\n"
                "```html\n<div>example</div>\n```"
            ),
        )
        session = FakeSession()
        session.items[item.id] = item

        response = asyncio.run(
            main_public.get_item(request_for("/markdown"), item.id, session)
        )
        body = response.body.decode("utf-8")

        self.assertIn("<strong>bold</strong>", body)
        self.assertIn('<code class="language-html">&lt;div&gt;example&lt;/div&gt;', body)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", body)
        self.assertNotIn("<script", body.lower())
        self.assertNotIn("javascript:", body.lower())
        self.assertIn("default-src 'none'", response.headers["content-security-policy"])

    def _render_markdown_page(self, content_text):
        item = ContentItem(id="markdown", type="markdown", content_text=content_text)
        session = FakeSession()
        session.items[item.id] = item
        response = asyncio.run(
            main_public.get_item(request_for("/markdown"), item.id, session)
        )
        return response.body.decode("utf-8")

    def test_markdown_table_of_contents_links_to_headings(self):
        body = self._render_markdown_page(
            "# Intro\n\n## Details\n\n#### Too deep\n\n[TOC]\n"
        )

        self.assertIn('<h1 id="intro">Intro</h1>', body)
        self.assertIn('<h2 id="details">Details</h2>', body)
        self.assertIn('class="md-toc md-toc-side"', body)
        self.assertIn('class="md-toc-bar"', body)
        self.assertIn(
            f'<script src="{main_public.assets.url("/md_toc.js")}" defer></script>',
            body,
        )
        self.assertIn('class="md-toc md-toc-inline"', body)
        self.assertIn('<a href="#intro">Intro</a>', body)
        self.assertIn('<a href="#details">Details</a>', body)
        self.assertNotIn('href="#too-deep"', body)
        self.assertIn("<p>[TOC]</p>", body)

    def test_markdown_table_of_contents_escapes_heading_html(self):
        body = self._render_markdown_page(
            "# One <img src=x onerror=alert(1)>\n\n# Two\n"
        )

        self.assertIn("&lt;img src=x onerror=alert(1)&gt;</a>", body)
        self.assertNotIn("<img", body.lower())

    def test_markdown_character_entities_are_not_double_escaped(self):
        body = self._render_markdown_page(
            "## Fish &amp; chips &copy;\n\n## Other\n\n"
            "Tom &amp; Jerry &#169; &#xA9; & more\n\n"
            "&lt;script&gt;alert(1)&lt;/script&gt; <b>&amp;</b>\n"
        )

        self.assertIn("Fish &amp; chips &copy;</h2>", body)
        self.assertIn("Fish &amp; chips &copy;</a>", body)
        self.assertIn("Tom &amp; Jerry &#169; &#xA9; &amp; more", body)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", body)
        self.assertIn("&lt;b&gt;&amp;&lt;/b&gt;", body)
        self.assertNotIn("&amp;amp;", body)
        self.assertNotIn(
            "<script",
            body.replace(
                f'<script src="{main_public.assets.url("/md_toc.js")}" defer>', ""
            ).lower(),
        )
        self.assertNotIn("<b>", body)

    def test_markdown_without_enough_headings_has_no_table_of_contents(self):
        body = self._render_markdown_page("# Only heading\n\nText")

        self.assertNotIn("md-toc", body)
        self.assertNotIn("<script", body.lower())

    def test_markdown_csp_allows_only_same_origin_scripts(self):
        item = ContentItem(id="markdown", type="markdown", content_text="# A\n\n# B\n")
        session = FakeSession()
        session.items[item.id] = item
        response = asyncio.run(
            main_public.get_item(request_for("/markdown"), item.id, session)
        )
        csp = response.headers["content-security-policy"]

        self.assertIn("script-src 'self';", csp)
        self.assertNotIn("unsafe-inline", csp)
        self.assertNotIn("unsafe-eval", csp)

    @staticmethod
    def _request_messages(path, chunks, headers):
        async def exercise():
            sent = []
            pending_chunks = list(chunks)

            async def receive():
                if pending_chunks:
                    body = pending_chunks.pop(0)
                    return {
                        "type": "http.request",
                        "body": body,
                        "more_body": bool(pending_chunks),
                    }
                return {"type": "http.disconnect"}

            async def send(message):
                sent.append(message)

            scope = {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": "POST",
                "scheme": "http",
                "path": path,
                "raw_path": path.encode("ascii"),
                "query_string": b"",
                "root_path": "",
                "headers": headers,
                "client": ("test", 1234),
                "server": ("testserver", 80),
            }
            await main_public.app(scope, receive, send)
            return sent

        return asyncio.run(exercise())

    def test_request_body_limiter_rejects_content_length_before_parsing(self):
        with patch.object(main_public, "MAX_FILE_SIZE", 4), patch.object(
            main_public, "MULTIPART_OVERHEAD", 2
        ):
            messages = self._request_messages(
                "/api/add/file",
                [b""],
                [(b"content-length", b"7")],
            )

        response_starts = [
            message["status"]
            for message in messages
            if message["type"] == "http.response.start"
        ]
        self.assertEqual(response_starts, [413])

    def test_streamed_body_limit_replaces_parser_400_with_413(self):
        with self.subTest(content_type="multipart"):
            with patch.object(main_public, "MAX_FILE_SIZE", 1), patch.object(
                main_public, "MULTIPART_OVERHEAD", 0
            ):
                messages = self._request_messages(
                    "/api/add/file",
                    [b"-", b"-"],
                    [(b"content-type", b"multipart/form-data; boundary=boundary")],
                )

            response_starts = [
                message["status"]
                for message in messages
                if message["type"] == "http.response.start"
            ]
            self.assertEqual(response_starts, [413])

        with self.subTest(content_type="json"):
            with patch.object(main_public, "MAX_TEXT_SIZE", 1), patch.object(
                main_public, "JSON_BODY_OVERHEAD", 0
            ):
                messages = self._request_messages(
                    "/api/add/text",
                    [b'{"con', b'tent":'],
                    [(b"content-type", b"application/json")],
                )

            response_starts = [
                message["status"]
                for message in messages
                if message["type"] == "http.response.start"
            ]
            self.assertEqual(response_starts, [413])


class AppHarness(unittest.TestCase):
    """Drives the real ASGI app against an in-memory database."""

    def setUp(self):
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        SQLModel.metadata.create_all(self.engine)
        with Session(self.engine) as session:
            session.add(ApiKey(key="goodkey", name="Tester", allowed_types="text"))
            session.add(ApiKey(key="oldkey", name="Old", is_active=False))
            session.commit()

        def override_session():
            with Session(self.engine) as session:
                yield session

        overrides = main_public.app.dependency_overrides
        overrides[database.get_session] = override_session
        overrides[dependencies.get_session] = override_session
        self.addCleanup(overrides.clear)
        ratelimit.reset_all()
        self.addCleanup(ratelimit.reset_all)

    def request(self, method, path, *, body=None, headers=None):
        """Send one request to the app; returns (status, headers, json-or-None)."""
        raw_headers = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
        payload = b""
        if body is not None:
            payload = json.dumps(body).encode()
            raw_headers.append((b"content-type", b"application/json"))
            raw_headers.append((b"content-length", str(len(payload)).encode()))

        async def exercise():
            sent = []
            delivered = False

            async def receive():
                nonlocal delivered
                if not delivered:
                    delivered = True
                    return {"type": "http.request", "body": payload, "more_body": False}
                return {"type": "http.disconnect"}

            async def send(message):
                sent.append(message)

            await main_public.app(
                {
                    "type": "http",
                    "asgi": {"version": "3.0"},
                    "http_version": "1.1",
                    "method": method,
                    "scheme": "http",
                    "path": path,
                    "raw_path": path.encode("ascii"),
                    "query_string": b"",
                    "root_path": "",
                    "headers": raw_headers,
                    "client": ("test", 1234),
                    "server": ("testserver", 80),
                },
                receive,
                send,
            )
            return sent

        sent = asyncio.run(exercise())
        start = next(m for m in sent if m["type"] == "http.response.start")
        response_body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
        response_headers = [(k.decode().lower(), v.decode()) for k, v in start["headers"]]
        try:
            data = json.loads(response_body) if response_body else None
        except ValueError:
            data = response_body.decode("utf-8", "replace")
        return start["status"], response_headers, data

    @staticmethod
    def set_cookies(headers):
        return [v for k, v in headers if k == "set-cookie"]


class LoginCookieTests(AppHarness):

    def test_login_sets_hardened_long_lived_cookie(self):
        status, headers, data = self.request("POST", "/api/login", body={"key": "goodkey"})

        self.assertEqual(status, 200)
        self.assertEqual(data, {"name": "Tester", "allowed_types": ["text"]})
        [cookie] = self.set_cookies(headers)
        self.assertTrue(cookie.startswith("bb_key=goodkey;"))
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=strict", cookie)
        self.assertIn(f"Max-Age={400 * 24 * 60 * 60}", cookie)

    def test_login_rejects_unknown_and_inactive_keys_without_cookie(self):
        for key in ("nope", "oldkey"):
            with self.subTest(key=key):
                status, headers, _ = self.request("POST", "/api/login", body={"key": key})
                self.assertEqual(status, 401)
                self.assertEqual(self.set_cookies(headers), [])

    def test_cookie_authenticates_uploads_and_permissions(self):
        cookie = {"cookie": "bb_key=goodkey"}

        status, _, data = self.request(
            "POST", "/api/add/text", body={"content": "hi"}, headers=cookie
        )
        self.assertEqual(status, 200)
        self.assertIn("id", data)

        status, _, _ = self.request(
            "POST", "/api/add/url", body={"url": "https://example.com"}, headers=cookie
        )
        self.assertEqual(status, 403)

    def test_me_reports_key_and_refreshes_cookie(self):
        status, headers, data = self.request("GET", "/api/me", headers={"cookie": "bb_key=goodkey"})

        self.assertEqual(status, 200)
        self.assertEqual(data["name"], "Tester")
        self.assertEqual(len(self.set_cookies(headers)), 1)

        status, headers, _ = self.request("GET", "/api/me", headers={"x-api-key": "goodkey"})
        self.assertEqual(status, 200)
        self.assertEqual(self.set_cookies(headers), [])

    def test_deactivated_key_cookie_is_rejected(self):
        status, _, _ = self.request("GET", "/api/me", headers={"cookie": "bb_key=oldkey"})
        self.assertEqual(status, 401)

    def test_logout_clears_cookie(self):
        status, headers, _ = self.request("POST", "/api/logout")

        self.assertEqual(status, 204)
        [cookie] = self.set_cookies(headers)
        self.assertTrue(cookie.startswith('bb_key="";') or cookie.startswith("bb_key=;"))
        self.assertIn("Max-Age=0", cookie)

    def test_cross_site_requests_cannot_use_cookie(self):
        status, _, _ = self.request(
            "POST",
            "/api/add/text",
            body={"content": "hi"},
            headers={"cookie": "bb_key=goodkey", "sec-fetch-site": "cross-site"},
        )
        self.assertEqual(status, 403)

        status, _, _ = self.request(
            "POST",
            "/api/add/text",
            body={"content": "hi"},
            headers={"cookie": "bb_key=goodkey", "sec-fetch-site": "same-origin"},
        )
        self.assertEqual(status, 200)

    def test_header_takes_priority_over_cookie(self):
        status, _, _ = self.request(
            "GET", "/api/me", headers={"cookie": "bb_key=goodkey", "x-api-key": "nope"}
        )
        self.assertEqual(status, 401)

        # An explicit header is not a browser-attached credential, so the
        # cross-site guard does not apply to it.
        status, _, _ = self.request(
            "GET",
            "/api/me",
            headers={"x-api-key": "goodkey", "sec-fetch-site": "cross-site"},
        )
        self.assertEqual(status, 200)


class RateLimitTests(AppHarness):
    def test_sliding_window_expires_old_events(self):
        now = [0.0]
        limiter = ratelimit.SlidingWindowLimiter(lambda: 2, lambda: 10, clock=lambda: now[0])

        self.assertIsNone(limiter.hit("a"))
        now[0] = 4
        self.assertIsNone(limiter.hit("a"))
        self.assertEqual(limiter.hit("a"), 6)
        self.assertIsNone(limiter.hit("b"))
        now[0] = 10
        self.assertIsNone(limiter.hit("a"))

    def test_zero_limit_disables_limiter(self):
        limiter = ratelimit.SlidingWindowLimiter(lambda: 0, lambda: 10)
        for _ in range(100):
            self.assertIsNone(limiter.hit("a"))

    def test_failed_keys_block_ip_even_for_correct_key(self):
        with patch.object(main_public.settings, "rate_limit_auth_failures", 3):
            for _ in range(2):
                status, _, _ = self.request("POST", "/api/login", body={"key": "nope"})
                self.assertEqual(status, 401)
            status, _, _ = self.request("GET", "/api/me", headers={"x-api-key": "nope"})
            self.assertEqual(status, 401)

            status, headers, data = self.request("POST", "/api/login", body={"key": "goodkey"})
            self.assertEqual(status, 429)
            self.assertIn("retry-after", dict(headers))
            self.assertEqual(self.set_cookies(headers), [])

            status, _, _ = self.request(
                "POST", "/api/add/text", body={"content": "hi"}, headers={"x-api-key": "goodkey"}
            )
            self.assertEqual(status, 429)

    def test_successful_auth_does_not_count_as_failure(self):
        with patch.object(main_public.settings, "rate_limit_auth_failures", 2):
            for _ in range(5):
                status, _, _ = self.request("GET", "/api/me", headers={"x-api-key": "goodkey"})
                self.assertEqual(status, 200)

    def test_client_ip_header_separates_clients(self):
        with patch.object(main_public.settings, "rate_limit_auth_failures", 1), patch.object(
            main_public.settings, "client_ip_header", "CF-Connecting-IP"
        ):
            status, _, _ = self.request(
                "POST", "/api/login", body={"key": "nope"}, headers={"cf-connecting-ip": "1.1.1.1"}
            )
            self.assertEqual(status, 401)
            status, _, _ = self.request(
                "POST", "/api/login", body={"key": "goodkey"}, headers={"cf-connecting-ip": "1.1.1.1"}
            )
            self.assertEqual(status, 429)
            status, _, _ = self.request(
                "POST", "/api/login", body={"key": "goodkey"}, headers={"cf-connecting-ip": "2.2.2.2"}
            )
            self.assertEqual(status, 200)

    def test_uploads_are_limited_per_key(self):
        with patch.object(main_public.settings, "rate_limit_uploads_per_minute", 2):
            for _ in range(2):
                status, _, _ = self.request(
                    "POST", "/api/add/text", body={"content": "hi"}, headers={"x-api-key": "goodkey"}
                )
                self.assertEqual(status, 200)
            status, headers, data = self.request(
                "POST", "/api/add/text", body={"content": "hi"}, headers={"x-api-key": "goodkey"}
            )
            self.assertEqual(status, 429)
            self.assertIn("Upload rate limit", data["detail"])
            self.assertIn("retry-after", dict(headers))

    def test_reads_are_limited_per_ip(self):
        with patch.object(main_public.settings, "rate_limit_reads_per_minute", 2):
            for path in ("/missing", "/raw/missing"):
                status, _, _ = self.request("GET", path)
                self.assertEqual(status, 404)
            status, headers, _ = self.request("GET", "/missing")
            self.assertEqual(status, 429)
            self.assertIn("retry-after", dict(headers))


if __name__ == "__main__":
    unittest.main()
