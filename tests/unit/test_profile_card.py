from __future__ import annotations

import asyncio
import socket
import unittest
from collections.abc import Awaitable, Callable
from typing import Any

import aiohttp

from kira.ui.cards.profile_card import (
    MAX_REDIRECTS,
    SafeResolver,
    UnsafeURLError,
    create_safe_http_session,
    fetch_image_bytes,
    is_public_ip,
    validate_static_https_url,
)


def _ipv4_info(ip: str, port: int = 443) -> tuple[Any, ...]:
    return (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, port))


def _ipv6_info(ip: str, port: int = 443, scope_id: int = 0) -> tuple[Any, ...]:
    return (socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, port, 0, scope_id))


class _FakeStreamContent:
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    async def iter_chunked(self, _size: int):
        for chunk in self._chunks:
            yield chunk


class _FakeResponse:
    def __init__(
        self,
        *,
        status: int = 200,
        headers: dict[str, str] | None = None,
        chunks: list[bytes] | None = None,
        raise_on_read: Exception | None = None,
    ) -> None:
        self.status = status
        self.headers = headers or {}
        self._chunks = chunks or []
        self._raise_on_read = raise_on_read
        self.entered = False
        self.exited = False
        self.content = self._make_content()

    def _make_content(self):
        if self._raise_on_read is not None:
            exc = self._raise_on_read

            class _ErrorContent:
                async def iter_chunked(self, _size: int):
                    raise exc
                    yield b""  # pragma: no cover

            return _ErrorContent()
        return _FakeStreamContent(self._chunks)

    async def __aenter__(self) -> _FakeResponse:
        self.entered = True
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        self.exited = True


class _FakeSession:
    def __init__(
        self,
        handler: Callable[[str], _FakeResponse],
    ) -> None:
        self._handler = handler
        self.requested_urls: list[str] = []
        self.responses: list[_FakeResponse] = []
        self.allow_redirects_flags: list[bool] = []

    def get(self, url: str, *, timeout: object = None, allow_redirects: bool = True) -> _FakeResponse:
        self.requested_urls.append(url)
        self.allow_redirects_flags.append(allow_redirects)
        resp = self._handler(url)
        self.responses.append(resp)
        return resp


class TestIpAndStaticUrlValidation(unittest.TestCase):
    def test_public_ips_allowed(self) -> None:
        for ip in ("162.159.135.232", "8.8.8.8", "1.1.1.1", "2606:4700::6810:84e5"):
            with self.subTest(ip=ip):
                self.assertTrue(is_public_ip(ip))

    def test_non_public_ipv4_and_ipv6_rejected(self) -> None:
        blocked = [
            "127.0.0.1",
            "127.255.255.254",
            "10.0.0.1",
            "172.16.0.1",
            "192.168.1.10",
            "169.254.169.254",
            "100.64.0.1",
            "0.0.0.0",
            "224.0.0.1",
            "240.0.0.1",
            "::1",
            "fc00::1",
            "fd12:3456::1",
            "fe80::1",
            "fe80::1%eth0",
            "::",
            "ff02::1",
            "::ffff:127.0.0.1",
            "::ffff:169.254.169.254",
            "not-an-ip",
        ]
        for ip in blocked:
            with self.subTest(ip=ip):
                self.assertFalse(is_public_ip(ip))

    def test_validate_static_https_url_accepts_public_and_discord_cdn(self) -> None:
        valid_urls = [
            "https://cdn.discordapp.com/banners/12345/abcdef.png?size=1024",
            "https://media.discordapp.net/attachments/1/2/banner.webp",
            "https://images.example.com/path/pic.jpg",
            "https://8.8.8.8/image.png",
        ]
        for url in valid_urls:
            with self.subTest(url=url):
                self.assertEqual(validate_static_https_url(url), url)

    def test_validate_static_https_url_rejects_http_localhost_private_and_malformed(self) -> None:
        invalid_urls = [
            None,
            "",
            "   ",
            "http://cdn.discordapp.com/banners/1/2.png",
            "http://example.com/banner.png",
            "file:///etc/passwd",
            "ftp://example.com/banner.png",
            "javascript:alert(1)",
            "https://localhost/banner.png",
            "https://LOCALHOST./banner.png",
            "https://sub.localhost/banner.png",
            "https://127.0.0.1/banner.png",
            "https://[::1]/banner.png",
            "https://169.254.169.254/latest/meta-data/",
            "https://10.0.0.5/banner.png",
            "https://192.168.1.1/banner.png",
            "https://[fc00::1]/banner.png",
            "https://[fe80::1]/banner.png",
            "https://user:pass@cdn.discordapp.com/banner.png",
            "https://example.com:99999/banner.png",
        ]
        for url in invalid_urls:
            with self.subTest(url=url):
                self.assertIsNone(validate_static_https_url(url))


class TestSafeResolver(unittest.IsolatedAsyncioTestCase):
    async def test_resolves_public_ip_and_pins_host_result(self) -> None:
        async def fake_gai(host: str, port: int, family: int):
            return [_ipv4_info("162.159.135.232", port)]

        resolver = SafeResolver(getaddrinfo_fn=fake_gai)
        results = await resolver.resolve("cdn.discordapp.com", 443)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["hostname"], "cdn.discordapp.com")
        self.assertEqual(results[0]["host"], "162.159.135.232")
        self.assertEqual(results[0]["port"], 443)

    async def test_rejects_mixed_public_and_private_records(self) -> None:
        async def fake_gai(host: str, port: int, family: int):
            return [_ipv4_info("93.184.216.34", port), _ipv4_info("127.0.0.1", port)]

        resolver = SafeResolver(getaddrinfo_fn=fake_gai)
        with self.assertRaises(UnsafeURLError):
            await resolver.resolve("dual.example.com", 443)

    async def test_rejects_dns_rebinding_on_subsequent_resolution(self) -> None:
        calls = 0

        async def rebinding_gai(host: str, port: int, family: int):
            nonlocal calls
            calls += 1
            if calls == 1:
                return [_ipv4_info("93.184.216.34", port)]
            return [_ipv4_info("169.254.169.254", port)]

        resolver = SafeResolver(getaddrinfo_fn=rebinding_gai)
        first = await resolver.resolve("rebind.example.com", 443)
        self.assertEqual(first[0]["host"], "93.184.216.34")
        with self.assertRaises(UnsafeURLError):
            await resolver.resolve("rebind.example.com", 443)

    async def test_rejects_dns_failure_and_empty_results(self) -> None:
        async def failing_gai(host: str, port: int, family: int):
            raise socket.gaierror("NXDOMAIN")

        async def empty_gai(host: str, port: int, family: int):
            return []

        with self.assertRaises(UnsafeURLError):
            await SafeResolver(getaddrinfo_fn=failing_gai).resolve("missing.invalid", 443)
        with self.assertRaises(UnsafeURLError):
            await SafeResolver(getaddrinfo_fn=empty_gai).resolve("empty.invalid", 443)

    async def test_rejects_scoped_ipv6_link_local(self) -> None:
        async def scoped_gai(host: str, port: int, family: int):
            return [_ipv6_info("fe80::1", port, scope_id=2)]

        with self.assertRaises(UnsafeURLError):
            await SafeResolver(getaddrinfo_fn=scoped_gai).resolve("linklocal.example", 443)

    async def test_create_safe_http_session_configures_resolver_and_disables_cache(self) -> None:
        session = create_safe_http_session()
        try:
            self.assertFalse(session.trust_env)
            connector = session.connector
            self.assertIsInstance(connector, aiohttp.TCPConnector)
            assert isinstance(connector, aiohttp.TCPConnector)
            self.assertFalse(connector._use_dns_cache)
            self.assertIsInstance(connector._resolver, SafeResolver)
        finally:
            await session.close()


class TestFetchImageBytes(unittest.IsolatedAsyncioTestCase):
    def _make_resolver(
        self, mapping: dict[str, list[tuple[Any, ...]] | Exception]
    ) -> SafeResolver:
        async def fake_gai(host: str, port: int, family: int):
            entry = mapping.get(host)
            if entry is None:
                raise socket.gaierror(f"unknown host {host}")
            if isinstance(entry, Exception):
                raise entry
            return entry

        return SafeResolver(getaddrinfo_fn=fake_gai)

    async def test_fetches_valid_discord_cdn_image(self) -> None:
        payload = b"\x89PNG\r\n\x1a\nfake-png-data"
        url = "https://cdn.discordapp.com/banners/123/abc.png?size=1024"
        session = _FakeSession(
            lambda _u: _FakeResponse(
                status=200,
                headers={"Content-Type": "image/png", "Content-Length": str(len(payload))},
                chunks=[payload],
            )
        )
        resolver = self._make_resolver({"cdn.discordapp.com": [_ipv4_info("162.159.135.232")]})

        result = await fetch_image_bytes(session, url, resolver=resolver)  # type: ignore[arg-type]
        self.assertEqual(result, payload)
        self.assertEqual(session.requested_urls, [url])
        self.assertEqual(session.allow_redirects_flags, [False])
        self.assertTrue(all(r.exited for r in session.responses))

    async def test_rejects_http_and_private_urls_without_network_call(self) -> None:
        session = _FakeSession(lambda _u: _FakeResponse(status=200, chunks=[b"data"]))
        resolver = self._make_resolver({})

        for url in (
            "http://cdn.discordapp.com/banner.png",
            "https://localhost/banner.png",
            "https://127.0.0.1/banner.png",
            "https://10.0.0.1/banner.png",
            "https://[::1]/banner.png",
        ):
            with self.subTest(url=url):
                result = await fetch_image_bytes(session, url, resolver=resolver)  # type: ignore[arg-type]
                self.assertIsNone(result)

        self.assertEqual(session.requested_urls, [])

    async def test_rejects_hostname_resolving_to_private_ip_or_dns_failure(self) -> None:
        session = _FakeSession(lambda _u: _FakeResponse(status=200, chunks=[b"data"]))
        resolver = self._make_resolver(
            {
                "internal.example.com": [_ipv4_info("192.168.1.5")],
                "ipv6-private.example.com": [_ipv6_info("fc00::1")],
                "broken.example.com": socket.gaierror("NXDOMAIN"),
            }
        )

        for url in (
            "https://internal.example.com/a.png",
            "https://ipv6-private.example.com/a.png",
            "https://broken.example.com/a.png",
        ):
            with self.subTest(url=url):
                result = await fetch_image_bytes(session, url, resolver=resolver)  # type: ignore[arg-type]
                self.assertIsNone(result)

        self.assertEqual(session.requested_urls, [])

    async def test_allows_up_to_max_redirects_and_releases_every_response(self) -> None:
        payload = b"valid-webp"
        routes = {
            "https://hop0.example.com/img": _FakeResponse(
                status=302, headers={"Location": "https://hop1.example.com/img"}
            ),
            "https://hop1.example.com/img": _FakeResponse(
                status=301, headers={"Location": "/hop2"}
            ),
            "https://hop1.example.com/hop2": _FakeResponse(
                status=307, headers={"Location": "https://cdn.discordapp.com/final.webp"}
            ),
            "https://cdn.discordapp.com/final.webp": _FakeResponse(
                status=200,
                headers={"Content-Type": "image/webp"},
                chunks=[payload],
            ),
        }
        session = _FakeSession(lambda u: routes[u])
        resolver = self._make_resolver(
            {
                "hop0.example.com": [_ipv4_info("93.184.216.34")],
                "hop1.example.com": [_ipv4_info("93.184.216.35")],
                "cdn.discordapp.com": [_ipv4_info("162.159.135.232")],
            }
        )

        result = await fetch_image_bytes(
            session, "https://hop0.example.com/img", resolver=resolver  # type: ignore[arg-type]
        )
        self.assertEqual(result, payload)
        self.assertEqual(len(session.responses), MAX_REDIRECTS + 1)
        self.assertTrue(all(r.entered and r.exited for r in session.responses))

    async def test_rejects_redirect_to_private_host_or_http(self) -> None:
        for target in (
            "https://127.0.0.1/secret.png",
            "https://private.example.com/secret.png",
            "http://cdn.discordapp.com/downgrade.png",
        ):
            with self.subTest(target=target):
                session = _FakeSession(
                    lambda _u, loc=target: _FakeResponse(status=302, headers={"Location": loc})
                )
                resolver = self._make_resolver(
                    {
                        "public.example.com": [_ipv4_info("93.184.216.34")],
                        "private.example.com": [_ipv4_info("10.0.0.10")],
                        "cdn.discordapp.com": [_ipv4_info("162.159.135.232")],
                    }
                )
                result = await fetch_image_bytes(
                    session, "https://public.example.com/start.png", resolver=resolver  # type: ignore[arg-type]
                )
                self.assertIsNone(result)
                self.assertEqual(session.requested_urls, ["https://public.example.com/start.png"])
                self.assertEqual(len(session.responses), 1)
                self.assertTrue(session.responses[0].exited)

    async def test_rejects_redirect_loop(self) -> None:
        routes = {
            "https://a.example.com/1": lambda: _FakeResponse(
                status=302, headers={"Location": "https://b.example.com/2"}
            ),
            "https://b.example.com/2": lambda: _FakeResponse(
                status=302, headers={"Location": "https://a.example.com/1"}
            ),
        }
        session = _FakeSession(lambda u: routes[u]())
        resolver = self._make_resolver(
            {
                "a.example.com": [_ipv4_info("93.184.216.34")],
                "b.example.com": [_ipv4_info("93.184.216.35")],
            }
        )

        result = await fetch_image_bytes(
            session, "https://a.example.com/1", resolver=resolver  # type: ignore[arg-type]
        )
        self.assertIsNone(result)
        self.assertEqual(
            session.requested_urls,
            ["https://a.example.com/1", "https://b.example.com/2"],
        )
        self.assertTrue(all(r.exited for r in session.responses))

    async def test_rejects_excessive_redirects(self) -> None:
        def handler(url: str) -> _FakeResponse:
            hop_num = int(url.rsplit("/", 1)[-1])
            return _FakeResponse(
                status=302,
                headers={"Location": f"https://chain.example.com/{hop_num + 1}"},
            )

        session = _FakeSession(handler)
        resolver = self._make_resolver({"chain.example.com": [_ipv4_info("93.184.216.34")]})

        result = await fetch_image_bytes(
            session, "https://chain.example.com/0", resolver=resolver  # type: ignore[arg-type]
        )
        self.assertIsNone(result)
        self.assertEqual(len(session.requested_urls), MAX_REDIRECTS + 1)
        self.assertTrue(all(r.exited for r in session.responses))

    async def test_enforces_mime_limit_size_limit_and_cleans_up_on_timeout(self) -> None:
        resolver = self._make_resolver({"cdn.discordapp.com": [_ipv4_info("162.159.135.232")]})
        url = "https://cdn.discordapp.com/banner.png"

        # Disallowed MIME type
        mime_session = _FakeSession(
            lambda _u: _FakeResponse(
                status=200, headers={"Content-Type": "text/html"}, chunks=[b"<html>"]
            )
        )
        self.assertIsNone(
            await fetch_image_bytes(mime_session, url, resolver=resolver)  # type: ignore[arg-type]
        )
        self.assertTrue(mime_session.responses[0].exited)

        # Exceeds max_bytes during streaming
        big_session = _FakeSession(
            lambda _u: _FakeResponse(
                status=200,
                headers={"Content-Type": "image/png"},
                chunks=[b"a" * 60, b"b" * 60],
            )
        )
        self.assertIsNone(
            await fetch_image_bytes(big_session, url, max_bytes=100, resolver=resolver)  # type: ignore[arg-type]
        )
        self.assertTrue(big_session.responses[0].exited)

        # Timeout while streaming
        timeout_session = _FakeSession(
            lambda _u: _FakeResponse(
                status=200,
                headers={"Content-Type": "image/png"},
                raise_on_read=asyncio.TimeoutError(),
            )
        )
        self.assertIsNone(
            await fetch_image_bytes(timeout_session, url, resolver=resolver)  # type: ignore[arg-type]
        )
        self.assertTrue(timeout_session.responses[0].exited)


if __name__ == "__main__":
    unittest.main()
