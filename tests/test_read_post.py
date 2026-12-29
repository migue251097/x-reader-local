import io
import json
import unittest
import urllib.error
from email.message import Message
from unittest import mock
from urllib.parse import urlparse, parse_qs

from scripts import read_post as read_post_module
from scripts.read_post import (
    HttpRedirectError,
    MalformedPayloadError,
    ReadPostError,
    parse_post_ref,
    read_post,
)


class FakeFetcher:
    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def __call__(self, url, timeout):
        self.calls.append((url, timeout))
        for matcher, payload in self.responses:
            if matcher in url:
                if isinstance(payload, Exception):
                    raise payload
                if isinstance(payload, bytes):
                    return payload
                return json.dumps(payload).encode("utf-8")
        raise ReadPostError("sin respuesta simulada")


class ReadPostTests(unittest.TestCase):
    def test_parse_x_url(self):
        post_id, canonical = parse_post_ref("https://x.com/OpenAI/status/1234567890123456789?s=20")
        self.assertEqual(post_id, "1234567890123456789")
        self.assertEqual(canonical, "https://x.com/OpenAI/status/1234567890123456789")

    def test_parse_bare_id(self):
        post_id, canonical = parse_post_ref("1234567890")
        self.assertEqual(post_id, "1234567890")
        self.assertEqual(canonical, "https://x.com/i/status/1234567890")

    def test_parse_valid_handle_variants(self):
        for ref in (
            "https://x.com/OpenAI/status/1234567890123456789",
            "https://www.x.com/OpenAI/status/1234567890123456789?s=20",
            "https://mobile.twitter.com/OpenAI/status/1234567890123456789/",
            "x.com/OpenAI/status/1234567890123456789",
            "https://x.com/i/status/1234567890123456789",
        ):
            post_id, canonical = parse_post_ref(ref)
            self.assertEqual(post_id, "1234567890123456789")
            self.assertTrue(canonical.startswith("https://x.com/"))

    def test_parse_rejects_invalid_handle(self):
        for ref in (
            "https://x.com//status/1234567890",
            "https://x.com/handle-con-guiones/status/1234567890",
            "https://x.com/handle.demasiado.largo1/status/1234567890",
            "https://x.com/../status/1234567890",
        ):
            with self.assertRaises(ValueError):
                parse_post_ref(ref)

    def test_parse_rejects_path_prefix_and_extra_segments(self):
        for ref in (
            "https://x.com/foo/bar/status/1234567890",
            "https://x.com/OpenAI/status/1234567890/extra",
            "https://x.com/OpenAI/likes/status/1234567890",
        ):
            with self.assertRaises(ValueError):
                parse_post_ref(ref)

    def test_parse_rejects_non_numeric_id(self):
        with self.assertRaises(ValueError):
            parse_post_ref("https://x.com/OpenAI/status/no-es-numerico")

    def test_parse_rejects_disallowed_host(self):
        with self.assertRaises(ValueError):
            parse_post_ref("https://example.org/OpenAI/status/1234567890")

    def test_parse_bare_numeric_id_still_works(self):
        post_id, canonical = parse_post_ref("1234567890")
        self.assertEqual(post_id, "1234567890")
        self.assertEqual(canonical, "https://x.com/i/status/1234567890")

    def test_reject_non_x_url(self):
        with self.assertRaises(ValueError):
            parse_post_ref("https://example.com/status/1234567890")

    def test_fxembed_primary_normalisation(self):
        payload = {
            "code": 200,
            "status": {
                "type": "status", "id": "1234567890",
                "url": "https://x.com/test/status/1234567890",
                "text": "Texto de prueba", "created_at": "2026-12-29T12:00:00Z",
                "created_timestamp": 1798545600,
                "likes": 12, "reposts": 3, "quotes": 1, "replies": 4,
                "author": {"id": "77", "name": "Cuenta de prueba", "screen_name": "test"},
                "media": {"photos": [{"type": "photo", "url": "https://pbs.twimg.com/media/demo.jpg", "width": 640, "height": 480, "altText": "Imagen"}], "videos": []},
            },
        }
        fake = FakeFetcher([(f"{'/2/status/1234567890'}", payload)])
        result = read_post("1234567890", fetch=fake)
        self.assertEqual(result["text"], "Texto de prueba")
        self.assertEqual(result["author"]["handle"], "test")
        self.assertEqual(result["metrics"]["likes"], 12)
        self.assertEqual(result["media"][0]["type"], "image")
        self.assertFalse(result["partial"])
        self.assertEqual(result["source"], "fxembed_public_api")
        self.assertEqual(len(fake.calls), 1)

    def test_oembed_fallback_is_marked_partial(self):
        oembed = {
            "author_name": "Cuenta de prueba",
            "author_url": "https://x.com/test",
            "html": '<blockquote class="twitter-tweet"><p>Texto del post</p><a href="https://x.com/test/status/1234567890">Post</a></blockquote>',
        }
        fake = FakeFetcher([
            ("api.fxtwitter.com", ReadPostError("FxEmbed temporalmente inaccesible")),
            ("publish.x.com/oembed", oembed),
        ])
        result = read_post("https://x.com/test/status/1234567890", fetch=fake)
        self.assertEqual(result["text"], "Texto del post")
        self.assertEqual(result["source"], "x_oembed")
        self.assertTrue(result["partial"])
        self.assertEqual(result["author"]["handle"], "test")
        self.assertEqual(len(fake.calls), 2)


    def test_oembed_real_response_fixture_normalisation(self):
        from pathlib import Path
        fixture_path = Path(__file__).resolve().parents[1] / "fixtures" / "x_oembed_real_response.json"
        raw = fixture_path.read_bytes()
        payload = json.loads(raw)
        self.assertNotIn("title", payload)
        fake = FakeFetcher([
            ("api.fxtwitter.com", ReadPostError("FxEmbed simulado caído")),
            ("publish.x.com/oembed", raw),
        ])
        result = read_post("https://x.com/HadiATG666/status/2137730328710295827", fetch=fake)
        self.assertEqual(len(fake.calls), 2)
        self.assertEqual(
            fake.calls[1][0],
            "https://publish.x.com/oembed?url=https%3A%2F%2Fx.com%2FHadiATG666%2Fstatus%2F2137730328710295827&omit_script=true&dnt=true",
        )
        self.assertEqual(result["id"], "2137730328710295827")
        self.assertEqual(result["url"], "https://x.com/HadiATG666/status/2137730328710295827")
        self.assertEqual(result["author"]["display_name"], "黑人牙膏")
        self.assertEqual(result["author"]["handle"], "HadiATG666")
        self.assertEqual(
            result["text"],
            "卧槽，有人给 Muse 做了个电脑桌面，文件、编辑器、终端全搬进空间里了🤯 "
            "Muse OS，12 月 27 日刚开源的社区玩法：打开就是一个桌面，窗口能拖、图标能点，跟真电脑一个样。 "
            "里面能玩这些： "
            "1️⃣ 文件柜：自己传文件进去整理、预览、下载、打包，演示里给了约 75GB 空间，回收站误删能恢复 "
            "2️⃣… pic.twitter.com/GaCBWIOdgV",
        )
        self.assertNotIn("— 黑人牙膏", result["text"])
        self.assertNotIn("(@HadiATG666)", result["text"])
        self.assertNotIn("December 29, 2026", result["text"])
        self.assertEqual(result["links"], ["https://t.co/GaCBWIOdgV"])
        self.assertEqual(result["source"], "x_oembed")
        self.assertTrue(result["partial"])
        self.assertNotIn("title", result)

    def test_real_post_response_shape_from_live_fxembed_fetch(self):
        from pathlib import Path
        fixture_path = Path(__file__).resolve().parents[1] / "fixtures" / "fxembed_real_post_shape.json"
        payload = json.loads(fixture_path.read_text(encoding="utf-8"))
        fake = FakeFetcher([("/2/status/2137730328710295827", payload)])
        result = read_post("https://x.com/HadiATG666/status/2137730328710295827", fetch=fake)
        self.assertEqual(result["id"], "2137730328710295827")
        self.assertEqual(result["author"]["handle"], "HadiATG666")
        self.assertEqual(result["metrics"]["likes"], 276)
        self.assertEqual(result["metrics"]["views"], 29298)
        self.assertEqual(result["media"][0]["type"], "video")
        self.assertEqual(result["media"][0]["duration"], 31.6)
        self.assertIn("https://github.com/fuzionix/muse-os", result["links"])
        self.assertFalse(result["partial"])

    def test_id_mismatch_rejected_then_fallback(self):
        bad = {"code": 200, "status": {"id": "999", "text": "No corresponde", "author": {}}}
        oembed = {"author_name": "Cuenta", "author_url": "https://x.com/test", "html": '<blockquote class="twitter-tweet"><p>Texto</p></blockquote>'}
        fake = FakeFetcher([
            ("api.fxtwitter.com", bad),
            ("publish.x.com/oembed", oembed),
        ])
        result = read_post("1234567890", fetch=fake)
        self.assertTrue(result["partial"])
        self.assertEqual(result["source"], "x_oembed")


def fx_payload(**status_overrides):
    status = {
        "type": "status", "id": "1234567890",
        "url": "https://x.com/test/status/1234567890",
        "text": "Texto de prueba",
        "author": {"id": "77", "name": "Cuenta de prueba", "screen_name": "test"},
    }
    status.update(status_overrides)
    return {"code": 200, "status": status}


class MalformedPayloadTests(unittest.TestCase):
    """Estructuras malformadas: error explícito, nunca AttributeError/TypeError."""

    def assert_malformed(self, payload, field):
        fake = FakeFetcher([("api.fxtwitter.com", payload)])
        with self.assertRaises(MalformedPayloadError) as ctx:
            read_post("1234567890", fetch=fake)
        self.assertIn(f"'{field}'", str(ctx.exception))
        self.assertIsInstance(ctx.exception, ReadPostError)
        # Sin fallback oEmbed ni peticiones adicionales.
        self.assertEqual(len(fake.calls), 1)

    def test_media_non_empty_list_rejected(self):
        self.assert_malformed(
            fx_payload(media=[{"url": "https://example.org/a.jpg"}]), "media"
        )

    def test_media_string_rejected(self):
        self.assert_malformed(fx_payload(media="https://example.org/a.jpg"), "media")

    def test_media_photos_not_a_list_rejected(self):
        self.assert_malformed(fx_payload(media={"photos": "una-foto"}), "media.photos")

    def test_media_external_not_an_object_rejected(self):
        self.assert_malformed(fx_payload(media={"external": ["x"]}), "media.external")

    def test_raw_text_string_rejected(self):
        status = fx_payload(raw_text="Texto crudo")
        del status["status"]["text"]
        self.assert_malformed(status, "raw_text")

    def test_raw_text_list_rejected(self):
        self.assert_malformed(fx_payload(raw_text=["Texto crudo"]), "raw_text")

    def test_raw_text_text_integer_rejected(self):
        status = fx_payload(raw_text={"text": 123})
        del status["status"]["text"]
        self.assert_malformed(status, "raw_text.text")

    def test_raw_text_text_list_rejected(self):
        self.assert_malformed(fx_payload(raw_text={"text": ["Texto"]}), "raw_text.text")

    def test_root_without_id_rejected_not_substituted(self):
        payload = fx_payload()
        del payload["status"]["id"]
        self.assert_malformed(payload, "id")

    def test_root_null_id_rejected(self):
        self.assert_malformed(fx_payload(id=None), "id")

    def test_root_non_numeric_id_rejected(self):
        self.assert_malformed(fx_payload(id="no-es-un-id"), "id")

    def test_optional_fields_absent_are_valid(self):
        status = fx_payload()
        del status["status"]["text"]
        fake = FakeFetcher([("api.fxtwitter.com", status)])
        result = read_post("1234567890", fetch=fake)
        self.assertEqual(result["text"], "")
        self.assertEqual(result["media"], [])
        self.assertFalse(result["partial"])

    def test_optional_fields_null_are_valid(self):
        payload = fx_payload(text=None, raw_text=None, media=None)
        fake = FakeFetcher([("api.fxtwitter.com", payload)])
        result = read_post("1234567890", fetch=fake)
        self.assertEqual(result["text"], "")
        self.assertEqual(result["media"], [])

        payload = fx_payload(
            text=None,
            raw_text={"text": None},
            media={"photos": None, "videos": None, "external": None},
        )
        fake = FakeFetcher([("api.fxtwitter.com", payload)])
        result = read_post("1234567890", fetch=fake)
        self.assertEqual(result["text"], "")
        self.assertEqual(result["media"], [])

    def test_valid_media_and_raw_text(self):
        payload = fx_payload(
            raw_text={"text": "Texto desde raw_text"},
            media={
                "photos": [{
                    "url": "https://pbs.twimg.com/foto.jpg",
                    "altText": "Una foto", "width": 800, "height": 600,
                }],
                "videos": [],
                "external": None,
            },
        )
        del payload["status"]["text"]
        fake = FakeFetcher([("api.fxtwitter.com", payload)])
        result = read_post("1234567890", fetch=fake)
        self.assertEqual(result["text"], "Texto desde raw_text")
        self.assertEqual(result["media"], [{
            "type": "image", "url": "https://pbs.twimg.com/foto.jpg",
            "alt": "Una foto", "width": 800, "height": 600,
        }])


class UrlValidationTests(unittest.TestCase):
    """URLs de metadatos del proveedor validadas por esquema y host."""

    def read(self, payload):
        fake = FakeFetcher([("api.fxtwitter.com", payload)])
        return read_post("1234567890", fetch=fake), fake

    def assert_url_rejected(self, payload, field):
        fake = FakeFetcher([("api.fxtwitter.com", payload)])
        with self.assertRaises(MalformedPayloadError) as ctx:
            read_post("1234567890", fetch=fake)
        self.assertIn(f"'{field}'", str(ctx.exception))
        self.assertEqual(len(fake.calls), 1)

    def test_legitimate_post_url_accepted(self):
        result, _ = self.read(fx_payload(url="https://x.com/test/status/1234567890"))
        self.assertEqual(result["url"], "https://x.com/test/status/1234567890")
        result, _ = self.read(
            fx_payload(url="https://twitter.com/test/status/1234567890")
        )
        self.assertEqual(result["url"], "https://twitter.com/test/status/1234567890")

    def test_legitimate_quote_url_accepted(self):
        payload = fx_payload(quote={
            "type": "status", "id": "9999999999",
            "url": "https://x.com/otro/status/9999999999",
            "text": "Citado", "author": {"screen_name": "otro", "name": "Otro"},
        })
        result, _ = self.read(payload)
        self.assertEqual(result["quote"]["url"], "https://x.com/otro/status/9999999999")

    def test_javascript_url_rejected(self):
        self.assert_url_rejected(fx_payload(url="javascript:alert(1)"), "url")

    def test_data_url_rejected(self):
        self.assert_url_rejected(
            fx_payload(url="data:text/html;base64,SG9sYQ=="), "url"
        )

    def test_relative_url_rejected(self):
        self.assert_url_rejected(fx_payload(url="/test/status/1234567890"), "url")

    def test_url_without_host_rejected(self):
        self.assert_url_rejected(fx_payload(url="https:///test/status/1"), "url")

    def test_arbitrary_host_post_url_rejected(self):
        self.assert_url_rejected(
            fx_payload(url="https://example.org/test/status/1234567890"), "url"
        )

    def test_embedded_credentials_rejected(self):
        self.assert_url_rejected(
            fx_payload(url="https://usuario:clave@x.com/test/status/1234567890"),
            "url",
        )

    def test_avatar_authorised_cdn_accepted(self):
        payload = fx_payload()
        payload["status"]["author"]["avatar_url"] = (
            "https://pbs.twimg.com/profile_images/1/avatar.jpg"
        )
        result, _ = self.read(payload)
        self.assertEqual(
            result["author"]["avatar_url"],
            "https://pbs.twimg.com/profile_images/1/avatar.jpg",
        )

    def test_avatar_unknown_domain_rejected(self):
        payload = fx_payload()
        payload["status"]["author"]["avatar_url"] = "https://example.org/avatar.jpg"
        self.assert_url_rejected(payload, "author.avatar_url")

    def test_absent_and_null_url_fields_keep_optional_behaviour(self):
        payload = fx_payload(url=None, quote=None)
        payload["status"]["author"]["avatar_url"] = None
        result, _ = self.read(payload)
        self.assertEqual(result["url"], "https://x.com/i/status/1234567890")
        self.assertIsNone(result["author"]["avatar_url"])
        self.assertIsNone(result["quote"])

        payload = fx_payload()
        del payload["status"]["url"]
        result, _ = self.read(payload)
        self.assertEqual(result["url"], "https://x.com/i/status/1234567890")

    def test_valid_media_and_thumbnail_urls_still_work(self):
        payload = fx_payload(media={
            "photos": [{"url": "https://pbs.twimg.com/media/foto.jpg"}],
            "videos": [{
                "url": "https://video.twimg.com/video.mp4",
                "thumbnail_url": "https://pbs.twimg.com/thumb.jpg",
                "duration": 12.5,
            }],
            "external": {
                "url": "https://example.org/articulo",
                "thumbnail_url": "https://example.org/thumb.jpg",
            },
        })
        result, _ = self.read(payload)
        urls = [entry["url"] for entry in result["media"]]
        self.assertEqual(urls, [
            "https://pbs.twimg.com/media/foto.jpg",
            "https://video.twimg.com/video.mp4",
            "https://example.org/articulo",
        ])

    def test_media_unknown_domain_rejected(self):
        payload = fx_payload(media={
            "photos": [{"url": "https://example.org/foto.jpg"}], "videos": [],
        })
        self.assert_url_rejected(payload, "media.photos[0].url")

    def test_author_external_link_in_text_preserved(self):
        payload = fx_payload(text="Mirá https://example.org/articulo")
        result, _ = self.read(payload)
        self.assertEqual(result["links"], ["https://example.org/articulo"])


class FakeResponse:
    def __init__(self, body):
        self._body = body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, amount=-1):
        return self._body


class FakeOpener:
    """Simula el opener de urllib sin red: registra cada petición."""

    def __init__(self, behaviour):
        self.behaviour = behaviour
        self.requests = []

    def open(self, request, timeout=None):
        self.requests.append(request)
        return self.behaviour(request)


def http_error(url, code, headers=None):
    message = Message()
    for key, value in (headers or {}).items():
        message[key] = value
    return urllib.error.HTTPError(url, code, f"HTTP {code}", message, io.BytesIO(b""))


def patched_opener(opener, captured_handlers=None):
    def fake_build_opener(*handlers):
        if captured_handlers is not None:
            captured_handlers.extend(handlers)
        return opener

    return mock.patch.object(
        read_post_module.urllib.request, "build_opener", fake_build_opener
    )


FX_PAYLOAD = {
    "code": 200,
    "status": {
        "type": "status", "id": "1234567890",
        "url": "https://x.com/test/status/1234567890",
        "text": "Texto de prueba",
        "author": {"id": "77", "name": "Cuenta de prueba", "screen_name": "test"},
        "media": {"photos": [], "videos": []},
    },
}
OEMBED_PAYLOAD = {
    "author_name": "Cuenta de prueba",
    "author_url": "https://x.com/test",
    "html": '<blockquote class="twitter-tweet"><p>Texto del post</p></blockquote>',
}
REDIRECT_LOCATION = "https://example.org/destino-que-no-debe-consultarse"


class TransportTests(unittest.TestCase):
    """Transporte real de read_post: sin redirecciones ni reintentos."""

    def assert_no_credential_headers(self, opener):
        for request in opener.requests:
            header_names = {name.lower() for name, _ in request.header_items()}
            self.assertNotIn("cookie", header_names)
            self.assertNotIn("authorization", header_names)

    def test_fxembed_success_performs_exactly_one_get(self):
        opener = FakeOpener(
            lambda request: FakeResponse(json.dumps(FX_PAYLOAD).encode("utf-8"))
        )
        handlers = []
        with patched_opener(opener, handlers):
            result = read_post("1234567890")
        self.assertEqual(result["source"], "fxembed_public_api")
        self.assertEqual(len(opener.requests), 1)
        request = opener.requests[0]
        self.assertEqual(request.get_method(), "GET")
        self.assertTrue(
            request.full_url.startswith("https://api.fxtwitter.com/2/status/1234567890")
        )
        self.assertEqual(handlers, [read_post_module._NoRedirect])
        self.assertIsNone(
            handlers[0]().redirect_request(request, None, 302, "Found", {}, REDIRECT_LOCATION)
        )
        self.assert_no_credential_headers(opener)

    def test_oembed_fallback_one_get_per_endpoint_without_repeats(self):
        def behaviour(request):
            if "api.fxtwitter.com" in request.full_url:
                raise http_error(request.full_url, 500)
            return FakeResponse(json.dumps(OEMBED_PAYLOAD).encode("utf-8"))

        opener = FakeOpener(behaviour)
        with patched_opener(opener):
            result = read_post("1234567890")
        self.assertEqual(result["source"], "x_oembed")
        self.assertTrue(result["partial"])
        urls = [request.full_url for request in opener.requests]
        self.assertEqual(len(urls), 2)
        self.assertEqual(len(set(urls)), 2)
        self.assertTrue(urls[0].startswith("https://api.fxtwitter.com/2/status/"))
        self.assertTrue(urls[1].startswith("https://publish.x.com/oembed"))
        self.assert_no_credential_headers(opener)

    def test_fxembed_redirect_rejected_without_fallback(self):
        def behaviour(request):
            raise http_error(request.full_url, 302, {"Location": REDIRECT_LOCATION})

        opener = FakeOpener(behaviour)
        with patched_opener(opener):
            with self.assertRaises(HttpRedirectError) as ctx:
                read_post("1234567890")
        self.assertIn("HTTP 302", str(ctx.exception))
        urls = [request.full_url for request in opener.requests]
        self.assertEqual(len(urls), 1)
        self.assertNotIn(REDIRECT_LOCATION, urls)
        self.assertFalse(any("publish.x.com" in url for url in urls))

    def test_oembed_redirect_rejected(self):
        def behaviour(request):
            if "api.fxtwitter.com" in request.full_url:
                raise http_error(request.full_url, 500)
            raise http_error(request.full_url, 302, {"Location": REDIRECT_LOCATION})

        opener = FakeOpener(behaviour)
        with patched_opener(opener):
            with self.assertRaises(HttpRedirectError) as ctx:
                read_post("1234567890")
        self.assertIn("HTTP 302", str(ctx.exception))
        urls = [request.full_url for request in opener.requests]
        self.assertEqual(len(urls), 2)
        self.assertNotIn(REDIRECT_LOCATION, urls)
        self.assert_no_credential_headers(opener)

    def test_http_failure_does_not_retry(self):
        def behaviour(request):
            raise http_error(request.full_url, 500)

        opener = FakeOpener(behaviour)
        with patched_opener(opener):
            with self.assertRaises(ReadPostError):
                read_post("1234567890")
        urls = [request.full_url for request in opener.requests]
        # Una petición por endpoint contemplado, ninguna repetida.
        self.assertEqual(len(urls), 2)
        self.assertEqual(len(set(urls)), 2)


if __name__ == "__main__":
    unittest.main()
