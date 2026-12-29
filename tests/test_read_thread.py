import copy
import io
import json
import unittest
import urllib.error
from email.message import Message
from pathlib import Path
from unittest import mock

from scripts import read_post as read_post_module
from scripts.read_post import HttpRedirectError, MalformedPayloadError, ReadPostError
from scripts.read_thread import read_thread

ROOT = Path(__file__).resolve().parents[1]
ORIGINAL_ID = "2137730328710295827"
THREAD_IDS = [ORIGINAL_ID, "2137730328710295828", "2137730328710295829"]
POST_SCHEMA_KEYS = {
    "id", "url", "text", "links", "created_at", "created_timestamp",
    "author", "metrics", "media", "quote", "source", "partial",
}


def load_fixture():
    fixture_path = ROOT / "fixtures" / "fxembed_thread_shape.json"
    return json.loads(fixture_path.read_text(encoding="utf-8"))


def make_fetch(payload, calls=None):
    def fetch(url, timeout):
        if calls is not None:
            calls.append((url, timeout))
        if isinstance(payload, Exception):
            raise payload
        if isinstance(payload, bytes):
            return payload
        return json.dumps(payload).encode("utf-8")

    return fetch


class ReadThreadTests(unittest.TestCase):
    def test_single_post_thread(self):
        payload = load_fixture()
        payload["thread"] = [copy.deepcopy(payload["status"])]
        calls = []
        result = read_thread(
            "https://x.com/HadiATG666/status/2137730328710295827",
            fetch=make_fetch(payload, calls),
        )
        self.assertEqual(
            calls[0][0], "https://api.fxtwitter.com/2/thread/2137730328710295827"
        )
        self.assertEqual(result["count"], 1)
        self.assertEqual([post["id"] for post in result["posts"]], [ORIGINAL_ID])
        self.assertTrue(result["requested_post_included"])
        self.assertEqual(result["source"], "fxembed_public_api")
        self.assertFalse(result["partial"])
        self.assertEqual(result["integrity"], "complete")
        self.assertEqual(result["warnings"], [])

    def test_multi_post_thread_keeps_order_and_schema(self):
        payload = load_fixture()
        result = read_thread(ORIGINAL_ID, fetch=make_fetch(payload))
        self.assertEqual([post["id"] for post in result["posts"]], THREAD_IDS)
        self.assertEqual(result["count"], 3)
        self.assertFalse(result["partial"])
        self.assertEqual(result["integrity"], "complete")
        for post in result["posts"]:
            self.assertEqual(set(post.keys()), POST_SCHEMA_KEYS)
            self.assertEqual(post["author"]["handle"], "HadiATG666")
            self.assertEqual(post["source"], "fxembed_public_api")
            self.assertFalse(post["partial"])
        self.assertEqual(result["posts"][0]["links"], ["https://example.org/hilo"])
        self.assertEqual(result["posts"][1]["metrics"]["likes"], 40)

    def test_original_duplicated_in_status_and_thread(self):
        payload = load_fixture()
        payload["thread"] = [
            copy.deepcopy(payload["status"]),
            copy.deepcopy(payload["status"]),
            copy.deepcopy(payload["thread"][1]),
        ]
        result = read_thread(ORIGINAL_ID, fetch=make_fetch(payload))
        self.assertEqual(
            [post["id"] for post in result["posts"]],
            [ORIGINAL_ID, "2137730328710295828"],
        )
        self.assertEqual(result["duplicates_removed"], 1)
        self.assertTrue(result["partial"])
        self.assertEqual(result["integrity"], "partial")

    def test_empty_thread_returns_status_as_partial(self):
        payload = load_fixture()
        payload["thread"] = []
        result = read_thread(ORIGINAL_ID, fetch=make_fetch(payload))
        self.assertEqual([post["id"] for post in result["posts"]], [ORIGINAL_ID])
        self.assertTrue(result["requested_post_included"])
        self.assertTrue(result["partial"])
        self.assertEqual(result["integrity"], "partial")
        self.assertTrue(any("thread vacío" in warning for warning in result["warnings"]))

    def test_missing_status_rebuilds_from_thread_as_partial(self):
        payload = load_fixture()
        del payload["status"]
        result = read_thread(ORIGINAL_ID, fetch=make_fetch(payload))
        self.assertEqual([post["id"] for post in result["posts"]], THREAD_IDS)
        self.assertTrue(result["requested_post_included"])
        self.assertTrue(result["partial"])
        self.assertEqual(result["integrity"], "partial")
        self.assertTrue(any("no incluyó status" in warning for warning in result["warnings"]))

    def test_missing_status_and_original_is_an_error(self):
        payload = load_fixture()
        del payload["status"]
        payload["thread"] = payload["thread"][1:]
        with self.assertRaises(ReadPostError):
            read_thread(ORIGINAL_ID, fetch=make_fetch(payload))

    def test_other_authors_replies_are_excluded(self):
        payload = load_fixture()
        other_reply = copy.deepcopy(payload["thread"][1])
        other_reply["id"] = "2137730328710295830"
        other_reply["url"] = "https://x.com/otra_cuenta/status/2137730328710295830"
        other_reply["text"] = "Respuesta de otra persona, no es parte del hilo"
        other_reply["author"] = {
            "id": "9999999999999999999",
            "name": "Otra cuenta",
            "screen_name": "otra_cuenta",
            "type": "profile",
        }
        payload["thread"] = [
            payload["thread"][0],
            other_reply,
            payload["thread"][1],
            payload["thread"][2],
        ]
        result = read_thread(ORIGINAL_ID, fetch=make_fetch(payload))
        self.assertEqual([post["id"] for post in result["posts"]], THREAD_IDS)
        self.assertEqual(result["excluded_other_authors"], 1)
        self.assertTrue(result["partial"])
        self.assertTrue(
            any("otros autores" in warning for warning in result["warnings"])
        )

    def test_invalid_reference_rejected_without_fetch(self):
        calls = []
        with self.assertRaises(ValueError):
            read_thread("https://example.com/status/1234567890", fetch=make_fetch({}, calls))
        self.assertEqual(calls, [])

    def test_mismatched_status_id_rejected(self):
        payload = load_fixture()
        payload["status"] = copy.deepcopy(payload["status"])
        payload["status"]["id"] = "9999999999999999999"
        with self.assertRaises(ReadPostError):
            read_thread(ORIGINAL_ID, fetch=make_fetch(payload))

    def test_http_error_propagates(self):
        with self.assertRaises(ReadPostError) as ctx:
            read_thread(
                ORIGINAL_ID,
                fetch=make_fetch(ReadPostError("HTTP 500 al consultar la fuente.")),
            )
        self.assertIn("HTTP 500", str(ctx.exception))

    def test_network_error_is_wrapped(self):
        with self.assertRaises(ReadPostError):
            read_thread(ORIGINAL_ID, fetch=make_fetch(OSError("sin conexión")))

    def test_invalid_json_rejected(self):
        with self.assertRaises(ReadPostError) as ctx:
            read_thread(ORIGINAL_ID, fetch=make_fetch(b"esto no es json"))
        self.assertIn("JSON válido", str(ctx.exception))


class MalformedThreadTests(unittest.TestCase):
    """Elemento malformado se omite; raíz malformada es error explícito."""

    def _post(self, post_id, **overrides):
        post = {
            "type": "status", "id": post_id,
            "url": f"https://x.com/autor/status/{post_id}",
            "text": "Texto",
            "author": {"id": "1", "name": "Autor", "screen_name": "autor"},
        }
        post.update(overrides)
        return post

    def test_malformed_item_is_skipped_without_traceback(self):
        root = self._post(ORIGINAL_ID)
        malformed = self._post(
            "2137730328710295828",
            media=[{"url": "https://example.org/a.jpg"}],
            replying_to={"screen_name": "autor", "status": ORIGINAL_ID},
        )
        payload = {"code": 200, "status": root, "thread": [root, malformed]}
        result = read_thread(ORIGINAL_ID, fetch=make_fetch(payload))
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["posts"][0]["id"], ORIGINAL_ID)
        self.assertEqual(result["skipped_posts"], 1)
        self.assertTrue(result["partial"])
        self.assertEqual(result["integrity"], "partial")
        self.assertTrue(result["warnings"])

    def test_root_without_id_is_explicit_error(self):
        root = self._post(ORIGINAL_ID)
        del root["id"]
        payload = {"code": 200, "status": root, "thread": [self._post(ORIGINAL_ID)]}
        with self.assertRaises(MalformedPayloadError) as ctx:
            read_thread(ORIGINAL_ID, fetch=make_fetch(payload))
        self.assertIn("'id'", str(ctx.exception))

    def test_root_with_different_id_rejected(self):
        payload = {
            "code": 200,
            "status": self._post("2137730328710295999"),
            "thread": [self._post(ORIGINAL_ID)],
        }
        with self.assertRaises(ReadPostError) as ctx:
            read_thread(ORIGINAL_ID, fetch=make_fetch(payload))
        self.assertIn("ID distinto", str(ctx.exception))

    def test_item_without_id_skipped_with_partial_integrity(self):
        root = self._post(ORIGINAL_ID)
        no_id = self._post("2137730328710295828")
        del no_id["id"]
        payload = {"code": 200, "status": root, "thread": [root, no_id]}
        result = read_thread(ORIGINAL_ID, fetch=make_fetch(payload))
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["posts"][0]["id"], ORIGINAL_ID)
        self.assertEqual(result["skipped_posts"], 1)
        self.assertEqual(result["integrity"], "partial")
        self.assertTrue(result["warnings"])

    def test_malformed_root_is_explicit_error(self):
        root = self._post(ORIGINAL_ID, raw_text="Texto crudo")
        del root["text"]
        payload = {"code": 200, "status": root, "thread": [root]}
        with self.assertRaises(MalformedPayloadError) as ctx:
            read_thread(ORIGINAL_ID, fetch=make_fetch(payload))
        self.assertIn("'raw_text'", str(ctx.exception))


class CompletenessTests(unittest.TestCase):
    """integrity = procesamiento; completeness de la fuente = unknown."""

    CURSOR = "CURSOR_OPACO_DE_PRUEBA_0123456789"
    EXISTING_KEYS = {
        "id", "url", "source", "partial", "integrity", "count",
        "requested_post_included", "duplicates_removed",
        "excluded_other_authors", "skipped_posts", "warnings", "posts",
    }

    def test_cursor_bottom_preserved_exactly(self):
        payload = load_fixture()
        payload["cursor"] = {"bottom": self.CURSOR}
        calls = []
        result = read_thread(ORIGINAL_ID, fetch=make_fetch(payload, calls))
        self.assertEqual(result["pagination"], {
            "cursor_present": True,
            "cursor": self.CURSOR,
            "has_more": None,
            "next_page_supported": False,
        })
        self.assertEqual(result["completeness"], "unknown")
        self.assertEqual(len(calls), 1)

    def test_cursor_absent(self):
        payload = load_fixture()
        self.assertNotIn("cursor", payload)
        calls = []
        result = read_thread(ORIGINAL_ID, fetch=make_fetch(payload, calls))
        self.assertEqual(result["pagination"], {
            "cursor_present": False,
            "cursor": None,
            "has_more": None,
            "next_page_supported": False,
        })
        # La ausencia de cursor tampoco demuestra completitud.
        self.assertEqual(result["completeness"], "unknown")
        self.assertEqual(len(calls), 1)

    def test_cursor_with_zero_warnings_keeps_completeness_unknown(self):
        payload = load_fixture()
        payload["cursor"] = {"bottom": self.CURSOR}
        calls = []
        result = read_thread(ORIGINAL_ID, fetch=make_fetch(payload, calls))
        self.assertEqual(result["warnings"], [])
        self.assertEqual(result["integrity"], "complete")
        self.assertFalse(result["partial"])
        self.assertEqual(result["completeness"], "unknown")
        self.assertEqual(len(calls), 1)

    def test_malformed_item_partial_without_completeness_claim(self):
        payload = load_fixture()
        payload["thread"][1]["media"] = [{"url": "https://example.org/a.jpg"}]
        calls = []
        result = read_thread(ORIGINAL_ID, fetch=make_fetch(payload, calls))
        self.assertEqual(result["integrity"], "partial")
        self.assertTrue(result["partial"])
        self.assertEqual(result["skipped_posts"], 1)
        self.assertEqual(result["completeness"], "unknown")
        self.assertEqual(len(calls), 1)

    def test_existing_json_fields_preserved(self):
        payload = load_fixture()
        payload["cursor"] = {"bottom": self.CURSOR}
        calls = []
        result = read_thread(ORIGINAL_ID, fetch=make_fetch(payload, calls))
        self.assertTrue(self.EXISTING_KEYS.issubset(result.keys()))
        self.assertEqual(
            set(result.keys()),
            self.EXISTING_KEYS
            | {"pagination", "completeness", "excluded_outside_chain", "excluded_unverifiable"},
        )
        self.assertEqual([post["id"] for post in result["posts"]], THREAD_IDS)
        self.assertEqual(len(calls), 1)


class ChainIdentificationTests(unittest.TestCase):
    """Pertenencia al hilo = mismo autor + cadena replying_to verificada.

    Payloads sintéticos construidos en la prueba; no son respuestas reales.
    """

    ROOT = "3000000000000000001"
    CONT_1 = "3000000000000000002"
    CONT_2 = "3000000000000000003"
    THIRD = "3000000000000000004"
    AUTHOR_TO_THIRD = "3000000000000000005"
    AUTHOR_TO_OUTSIDE = "3000000000000000006"
    NO_PARENT = "3000000000000000007"
    ABSENT_PARENT = "3000000000000000008"

    def _post(self, post_id, author_id="1", handle="autor", parent=None):
        post = {
            "type": "status", "id": post_id,
            "url": f"https://x.com/{handle}/status/{post_id}",
            "text": f"Texto {post_id}",
            "author": {"id": author_id, "name": handle, "screen_name": handle},
        }
        if parent is not None:
            post["replying_to"] = {"screen_name": handle, "status": parent}
        return post

    def _payload(self, thread_items):
        return {
            "code": 200,
            "status": self._post(self.ROOT),
            "thread": thread_items,
        }

    def _ids(self, result):
        return [post["id"] for post in result["posts"]]

    def test_continuation_replying_to_root_included(self):
        payload = self._payload([
            self._post(self.ROOT),
            self._post(self.CONT_1, parent=self.ROOT),
        ])
        result = read_thread(self.ROOT, fetch=make_fetch(payload))
        self.assertEqual(self._ids(result), [self.ROOT, self.CONT_1])
        self.assertEqual(result["excluded_outside_chain"], 0)
        self.assertEqual(result["excluded_unverifiable"], 0)
        self.assertEqual(result["integrity"], "complete")

    def test_second_continuation_replying_to_first_included(self):
        payload = self._payload([
            self._post(self.ROOT),
            self._post(self.CONT_1, parent=self.ROOT),
            self._post(self.CONT_2, parent=self.CONT_1),
        ])
        result = read_thread(self.ROOT, fetch=make_fetch(payload))
        self.assertEqual(self._ids(result), [self.ROOT, self.CONT_1, self.CONT_2])

    def test_author_reply_to_third_party_excluded(self):
        payload = self._payload([
            self._post(self.ROOT),
            self._post(self.CONT_1, parent=self.ROOT),
            self._post(self.THIRD, author_id="2", handle="tercero", parent=self.ROOT),
            self._post(self.AUTHOR_TO_THIRD, parent=self.THIRD),
        ])
        result = read_thread(self.ROOT, fetch=make_fetch(payload))
        self.assertEqual(self._ids(result), [self.ROOT, self.CONT_1])
        self.assertEqual(result["excluded_outside_chain"], 1)
        self.assertEqual(result["excluded_other_authors"], 1)
        self.assertTrue(result["warnings"])

    def test_author_reply_to_outside_post_also_excluded(self):
        payload = self._payload([
            self._post(self.ROOT),
            self._post(self.THIRD, author_id="2", handle="tercero", parent=self.ROOT),
            self._post(self.AUTHOR_TO_THIRD, parent=self.THIRD),
            self._post(self.AUTHOR_TO_OUTSIDE, parent=self.AUTHOR_TO_THIRD),
        ])
        result = read_thread(self.ROOT, fetch=make_fetch(payload))
        self.assertEqual(self._ids(result), [self.ROOT])
        self.assertEqual(result["excluded_outside_chain"], 2)

    def test_other_author_reply_excluded(self):
        payload = self._payload([
            self._post(self.ROOT),
            self._post(self.THIRD, author_id="2", handle="tercero", parent=self.ROOT),
        ])
        result = read_thread(self.ROOT, fetch=make_fetch(payload))
        self.assertEqual(self._ids(result), [self.ROOT])
        self.assertEqual(result["excluded_other_authors"], 1)

    def test_chain_reconstructed_out_of_order(self):
        payload = self._payload([
            self._post(self.CONT_2, parent=self.CONT_1),
            self._post(self.ROOT),
            self._post(self.CONT_1, parent=self.ROOT),
        ])
        result = read_thread(self.ROOT, fetch=make_fetch(payload))
        # Cadena reconstruida; orden original de incluidos conservado.
        self.assertEqual(self._ids(result), [self.CONT_2, self.ROOT, self.CONT_1])
        self.assertEqual(result["integrity"], "complete")

    def test_no_replying_to_not_confirmed_continuation(self):
        payload = self._payload([
            self._post(self.ROOT),
            self._post(self.NO_PARENT),
        ])
        result = read_thread(self.ROOT, fetch=make_fetch(payload))
        self.assertEqual(self._ids(result), [self.ROOT])
        self.assertEqual(result["excluded_unverifiable"], 1)
        self.assertEqual(result["integrity"], "partial")
        self.assertTrue(any("sin relación verificable" in w for w in result["warnings"]))

    def test_absent_parent_excluded_with_uncertainty_warning(self):
        payload = self._payload([
            self._post(self.ROOT),
            self._post(self.ABSENT_PARENT, parent="3999999999999999999"),
        ])
        result = read_thread(self.ROOT, fetch=make_fetch(payload))
        self.assertEqual(self._ids(result), [self.ROOT])
        self.assertEqual(result["excluded_unverifiable"], 1)
        self.assertEqual(result["excluded_outside_chain"], 0)
        self.assertEqual(result["integrity"], "partial")
        self.assertTrue(result["partial"])

    def test_root_appears_once(self):
        payload = self._payload([
            self._post(self.ROOT),
            self._post(self.ROOT),
            self._post(self.CONT_1, parent=self.ROOT),
        ])
        result = read_thread(self.ROOT, fetch=make_fetch(payload))
        self.assertEqual(self._ids(result).count(self.ROOT), 1)
        self.assertEqual(result["duplicates_removed"], 1)

    def test_original_order_of_included_preserved(self):
        payload = self._payload([
            self._post(self.ROOT),
            self._post(self.THIRD, author_id="2", handle="tercero", parent=self.ROOT),
            self._post(self.CONT_2, parent=self.CONT_1),
            self._post(self.AUTHOR_TO_THIRD, parent=self.THIRD),
            self._post(self.CONT_1, parent=self.ROOT),
        ])
        result = read_thread(self.ROOT, fetch=make_fetch(payload))
        self.assertEqual(self._ids(result), [self.ROOT, self.CONT_2, self.CONT_1])


class CounterCoherenceTests(unittest.TestCase):
    """Deduplicación y advertencias coherentes (B5)."""

    def _post(self, post_id, author_id="1", handle="autor", parent=None, **overrides):
        post = {
            "type": "status", "id": post_id,
            "url": f"https://x.com/{handle}/status/{post_id}",
            "text": "Texto",
            "author": {"id": author_id, "name": handle, "screen_name": handle},
        }
        if parent is not None:
            post["replying_to"] = {"screen_name": handle, "status": parent}
        post.update(overrides)
        return post

    def test_duplicated_other_author_counted_once(self):
        root = self._post(ORIGINAL_ID)
        other = self._post(
            "2137730328710295900", author_id="2", handle="tercero",
            parent=ORIGINAL_ID,
        )
        payload = {
            "code": 200, "status": root,
            "thread": [root, other, dict(other), dict(other)],
        }
        result = read_thread(ORIGINAL_ID, fetch=make_fetch(payload))
        self.assertEqual(result["excluded_other_authors"], 1)
        self.assertEqual(result["duplicates_removed"], 2)
        self.assertEqual(result["count"], 1)

    def test_malformed_warning_kept_alongside_other_warnings(self):
        root = self._post(ORIGINAL_ID)
        malformed = self._post(
            "2137730328710295828",
            media=[{"url": "https://pbs.twimg.com/a.jpg"}],
            replying_to={"screen_name": "autor", "status": ORIGINAL_ID},
        )
        no_id = self._post("2137730328710295829")
        del no_id["id"]
        other = self._post(
            "2137730328710295900", author_id="2", handle="tercero",
            parent=ORIGINAL_ID,
        )
        payload = {
            "code": 200, "status": root,
            "thread": [root, malformed, no_id, other],
        }
        result = read_thread(ORIGINAL_ID, fetch=make_fetch(payload))
        self.assertEqual(result["skipped_posts"], 2)
        self.assertTrue(any("omitida" in w for w in result["warnings"]))
        self.assertTrue(any("sin formato válido" in w for w in result["warnings"]))
        self.assertTrue(any("otros autores" in w for w in result["warnings"]))
        self.assertEqual(result["integrity"], "partial")


class FixtureIdentificationTests(unittest.TestCase):
    """Fixtures sintéticas identificadas; reales sin marcar (B7)."""

    def test_thread_fixture_marked_synthetic(self):
        payload = load_fixture()
        self.assertEqual(payload["_fixture"]["type"], "synthetic")
        self.assertTrue(payload["_fixture"]["synthetic"])
        self.assertIn("continuaciones", payload["_fixture"]["description"])

    def test_synthetic_fixtures_identified_and_real_ones_not_marked(self):
        fixtures = ROOT / "fixtures"
        conversation = json.loads(
            (fixtures / "fxembed_conversation_synthetic.json").read_text()
        )
        self.assertTrue(conversation["_fixture"]["synthetic"])
        html = (fixtures / "example_saved_page.html").read_text()
        self.assertIn("Fixture sintético", html)
        for name in ("fxembed_real_post_shape.json", "x_oembed_real_response.json"):
            data = json.loads((fixtures / name).read_text())
            self.assertNotIn("_fixture", data)

    def test_reader_still_processes_marked_fixture(self):
        result = read_thread(ORIGINAL_ID, fetch=make_fetch(load_fixture()))
        self.assertEqual([p["id"] for p in result["posts"]], THREAD_IDS)


class TransportInheritanceTests(unittest.TestCase):
    """read_thread hereda el transporte sin redirecciones de read_post."""

    def test_read_thread_rejects_redirect(self):
        location = "https://example.org/destino-que-no-debe-consultarse"
        requests = []

        class FakeOpener:
            def open(self, request, timeout=None):
                requests.append(request)
                message = Message()
                message["Location"] = location
                raise urllib.error.HTTPError(
                    request.full_url, 302, "Found", message, io.BytesIO(b"")
                )

        with mock.patch.object(
            read_post_module.urllib.request,
            "build_opener",
            lambda *handlers: FakeOpener(),
        ):
            with self.assertRaises(HttpRedirectError) as ctx:
                read_thread(ORIGINAL_ID)
        self.assertIn("HTTP 302", str(ctx.exception))
        self.assertEqual(len(requests), 1)
        self.assertEqual(
            requests[0].full_url,
            f"https://api.fxtwitter.com/2/thread/{ORIGINAL_ID}",
        )
        self.assertNotIn(location, [request.full_url for request in requests])
        header_names = {name.lower() for name, _ in requests[0].header_items()}
        self.assertNotIn("cookie", header_names)
        self.assertNotIn("authorization", header_names)


if __name__ == "__main__":
    unittest.main()
