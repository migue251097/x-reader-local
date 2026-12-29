import copy
import io
import json
import unittest
import urllib.error
from email.message import Message
from pathlib import Path
from unittest import mock

from scripts import read_replies as read_replies_module
from scripts.read_post import MalformedPayloadError, ReadPostError
from scripts.read_replies import read_replies

ROOT = Path(__file__).resolve().parents[1]
ROOT_ID = "2000000000000000001"
# IDs del fixture SINTÉTICO (no es una respuesta real de FxEmbed).
DIRECT_ID = "2000000000000000002"
CONTINUATION_1_ID = "2000000000000000003"
CONTINUATION_2_ID = "2000000000000000004"
REPLY_TO_CONTINUATION_ID = "2000000000000000005"
AUTHOR_TO_THIRD_ID = "2000000000000000006"
SUB_LEVEL_2_ID = "2000000000000000007"
SUB_LEVEL_3_ID = "2000000000000000008"
UNRESOLVED_ID = "2000000000000000009"
POST_SCHEMA_KEYS = {
    "id", "url", "text", "links", "created_at", "created_timestamp",
    "author", "metrics", "media", "quote", "source", "partial", "replying_to",
}


def load_fixture():
    fixture_path = ROOT / "fixtures" / "fxembed_conversation_synthetic.json"
    payload = json.loads(fixture_path.read_text(encoding="utf-8"))
    assert payload["_fixture"]["synthetic"] is True
    return payload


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


def by_id(result):
    return {item["id"]: item for item in result["items"]}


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


def patched_opener(opener, captured_handlers):
    def fake_build_opener(*handlers):
        captured_handlers.extend(handlers)
        return opener

    return mock.patch.object(
        read_replies_module.urllib.request, "build_opener", fake_build_opener
    )


class ReadRepliesTests(unittest.TestCase):
    def test_root_separated_and_not_duplicated_in_items(self):
        payload = load_fixture()
        calls = []
        result = read_replies(
            "https://x.com/autor_original/status/2000000000000000001",
            fetch=make_fetch(payload, calls),
        )
        self.assertEqual(
            calls,
            [("https://api.fxtwitter.com/2/conversation/2000000000000000001", 15.0)],
        )
        self.assertEqual(result["status"]["id"], ROOT_ID)
        self.assertNotIn(ROOT_ID, by_id(result))
        self.assertEqual(result["received_count"], 10)
        self.assertEqual(result["count"], 8)
        self.assertEqual(result["duplicates_removed"], 2)

    def test_order_and_positions_preserved(self):
        result = read_replies(ROOT_ID, fetch=make_fetch(load_fixture()))
        self.assertEqual(
            [item["id"] for item in result["items"]],
            [
                DIRECT_ID, CONTINUATION_1_ID, CONTINUATION_2_ID,
                REPLY_TO_CONTINUATION_ID, AUTHOR_TO_THIRD_ID,
                SUB_LEVEL_2_ID, SUB_LEVEL_3_ID, UNRESOLVED_ID,
            ],
        )
        self.assertEqual([item["position"] for item in result["items"]], list(range(8)))

    def test_classification_of_each_case(self):
        result = read_replies(ROOT_ID, fetch=make_fetch(load_fixture()))
        items = by_id(result)
        self.assertEqual(items[DIRECT_ID]["kind"], "direct_reply")
        self.assertEqual(items[CONTINUATION_1_ID]["kind"], "author_thread_continuation")
        self.assertEqual(items[CONTINUATION_2_ID]["kind"], "author_thread_continuation")
        self.assertEqual(items[REPLY_TO_CONTINUATION_ID]["kind"], "nested_reply")
        # Respuesta del autor a un tercero: respuesta normal, no continuación.
        self.assertEqual(items[AUTHOR_TO_THIRD_ID]["kind"], "nested_reply")
        self.assertEqual(items[SUB_LEVEL_2_ID]["kind"], "nested_reply")
        self.assertEqual(items[SUB_LEVEL_3_ID]["kind"], "nested_reply")
        self.assertEqual(items[UNRESOLVED_ID]["kind"], "unresolved")
        self.assertEqual(
            result["summary"],
            {
                "author_thread_continuation": 2,
                "direct_reply": 1,
                "nested_reply": 4,
                "unresolved": 1,
            },
        )

    def test_parent_relationships(self):
        result = read_replies(ROOT_ID, fetch=make_fetch(load_fixture()))
        items = by_id(result)
        self.assertEqual(items[DIRECT_ID]["parent_id"], ROOT_ID)
        self.assertTrue(items[DIRECT_ID]["parent_in_response"])
        self.assertEqual(items[CONTINUATION_2_ID]["parent_id"], CONTINUATION_1_ID)
        self.assertTrue(items[CONTINUATION_2_ID]["parent_in_response"])
        self.assertEqual(items[REPLY_TO_CONTINUATION_ID]["parent_id"], CONTINUATION_2_ID)
        self.assertEqual(items[AUTHOR_TO_THIRD_ID]["parent_id"], DIRECT_ID)
        self.assertEqual(items[SUB_LEVEL_3_ID]["parent_id"], SUB_LEVEL_2_ID)
        self.assertEqual(items[UNRESOLVED_ID]["parent_id"], "2999999999999999999")
        self.assertFalse(items[UNRESOLVED_ID]["parent_in_response"])

    def test_continuation_chain_identified_regardless_of_order(self):
        payload = load_fixture()
        replies = payload["replies"]
        # Segunda continuación antes que la primera en la respuesta.
        replies[1], replies[2] = replies[2], replies[1]
        result = read_replies(ROOT_ID, fetch=make_fetch(payload))
        items = by_id(result)
        self.assertEqual(items[CONTINUATION_1_ID]["kind"], "author_thread_continuation")
        self.assertEqual(items[CONTINUATION_2_ID]["kind"], "author_thread_continuation")
        self.assertEqual(items[CONTINUATION_2_ID]["position"], 1)
        self.assertEqual(items[CONTINUATION_1_ID]["position"], 2)

    def test_post_schema_and_replying_to_conserved(self):
        result = read_replies(ROOT_ID, fetch=make_fetch(load_fixture()))
        self.assertEqual(set(result["status"].keys()), POST_SCHEMA_KEYS)
        self.assertIsNone(result["status"]["replying_to"])
        self.assertEqual(result["status"]["media"][0]["type"], "image")
        self.assertEqual(result["status"]["quote"]["id"], "2000000000000000099")
        for item in result["items"]:
            self.assertTrue(POST_SCHEMA_KEYS.issubset(item.keys()))
            self.assertEqual(item["source"], "fxembed_public_api")
            self.assertIn("likes", item["metrics"])
            self.assertIsNotNone(item["author"]["id"])
        direct = by_id(result)[DIRECT_ID]
        self.assertEqual(direct["replying_to"]["status_id"], ROOT_ID)
        self.assertEqual(direct["replying_to"]["handle"], "autor_original")

    def test_cursor_preserved_without_claiming_more_pages(self):
        result = read_replies(ROOT_ID, fetch=make_fetch(load_fixture()))
        self.assertEqual(
            result["pagination"],
            {
                "cursor_present": True,
                "cursor": "CURSOR_SINTETICO_NO_REAL",
                "has_more": None,
                "next_page_supported": False,
            },
        )
        self.assertEqual(result["completeness"], "unknown")
        self.assertEqual(result["source"], "fxembed_public_api")

    def test_missing_cursor(self):
        payload = load_fixture()
        del payload["cursor"]
        result = read_replies(ROOT_ID, fetch=make_fetch(payload))
        self.assertEqual(
            result["pagination"],
            {
                "cursor_present": False,
                "cursor": None,
                "has_more": None,
                "next_page_supported": False,
            },
        )
        self.assertEqual(result["completeness"], "unknown")

    def test_root_recovered_from_thread_when_status_missing(self):
        payload = load_fixture()
        del payload["status"]
        result = read_replies(ROOT_ID, fetch=make_fetch(payload))
        self.assertEqual(result["status"]["id"], ROOT_ID)
        self.assertNotIn(ROOT_ID, by_id(result))
        self.assertTrue(result["warnings"])

    def test_invalid_reference_rejected_without_fetch(self):
        calls = []
        with self.assertRaises(ValueError):
            read_replies("https://example.com/status/1234567890", fetch=make_fetch({}, calls))
        self.assertEqual(calls, [])

    def test_mismatched_status_id_rejected(self):
        payload = load_fixture()
        payload["status"] = copy.deepcopy(payload["status"])
        payload["status"]["id"] = "2999999999999999998"
        with self.assertRaises(ReadPostError):
            read_replies(ROOT_ID, fetch=make_fetch(payload))

    def test_http_error_propagates(self):
        with self.assertRaises(ReadPostError) as ctx:
            read_replies(
                ROOT_ID,
                fetch=make_fetch(ReadPostError("HTTP 500 al consultar la fuente.")),
            )
        self.assertIn("HTTP 500", str(ctx.exception))

    def test_invalid_json_rejected(self):
        with self.assertRaises(ReadPostError) as ctx:
            read_replies(ROOT_ID, fetch=make_fetch(b"esto no es json"))
        self.assertIn("JSON válido", str(ctx.exception))

    def test_root_without_id_is_explicit_error(self):
        payload = load_fixture()
        del payload["status"]["id"]
        calls = []
        with self.assertRaises(MalformedPayloadError) as ctx:
            read_replies(ROOT_ID, fetch=make_fetch(payload, calls))
        self.assertIn("'id'", str(ctx.exception))
        self.assertEqual(len(calls), 1)

    def test_reply_without_id_is_explicit_error(self):
        payload = load_fixture()
        del payload["replies"][0]["id"]
        calls = []
        with self.assertRaises(ReadPostError):
            read_replies(ROOT_ID, fetch=make_fetch(payload, calls))
        self.assertEqual(len(calls), 1)

    def test_legitimate_profile_url_accepted(self):
        result = read_replies(ROOT_ID, fetch=make_fetch(load_fixture()))
        with_profile = [
            item for item in result["items"]
            if item["replying_to"] and item["replying_to"].get("profile_url")
        ]
        self.assertTrue(with_profile)
        for item in with_profile:
            self.assertTrue(
                item["replying_to"]["profile_url"].startswith("https://x.com/")
            )

    def test_invalid_replying_to_url_is_controlled_error(self):
        payload = load_fixture()
        payload["replies"][0]["replying_to"]["url"] = "javascript:alert(1)"
        calls = []
        with self.assertRaises(MalformedPayloadError) as ctx:
            read_replies(ROOT_ID, fetch=make_fetch(payload, calls))
        self.assertIn("'replying_to.url'", str(ctx.exception))
        self.assertEqual(len(calls), 1)

    def test_arbitrary_host_profile_url_rejected(self):
        payload = load_fixture()
        payload["replies"][0]["replying_to"]["profile_url"] = (
            "https://example.org/perfil"
        )
        with self.assertRaises(MalformedPayloadError) as ctx:
            read_replies(ROOT_ID, fetch=make_fetch(payload))
        self.assertIn("'replying_to.profile_url'", str(ctx.exception))

    def test_root_without_author_identity_direct_reply_unresolved(self):
        payload = load_fixture()
        payload["status"]["author"] = {}
        result = read_replies(ROOT_ID, fetch=make_fetch(payload))
        direct = by_id(result)[DIRECT_ID]
        self.assertEqual(direct["kind"], "unresolved")
        self.assertEqual(direct["parent_id"], ROOT_ID)
        self.assertTrue(direct["parent_in_response"])
        self.assertGreaterEqual(result["summary"]["unresolved"], 1)
        self.assertTrue(any("unresolved" in w for w in result["warnings"]))

    def test_root_without_identity_possible_continuation_unresolved(self):
        payload = load_fixture()
        payload["status"]["author"] = {}
        result = read_replies(ROOT_ID, fetch=make_fetch(payload))
        kinds = {item["id"]: item["kind"] for item in result["items"]}
        self.assertEqual(kinds[CONTINUATION_1_ID], "unresolved")
        self.assertEqual(result["summary"]["author_thread_continuation"], 0)
        self.assertEqual(
            sum(result["summary"].values()), result["count"]
        )

    def test_nested_reply_keeps_structural_classification(self):
        payload = load_fixture()
        payload["status"]["author"] = {}
        result = read_replies(ROOT_ID, fetch=make_fetch(payload))
        kinds = {item["id"]: item["kind"] for item in result["items"]}
        # Relación estructural identificable aunque falte identidad raíz.
        self.assertEqual(kinds[SUB_LEVEL_2_ID], "nested_reply")
        self.assertEqual(kinds[SUB_LEVEL_3_ID], "nested_reply")

    def test_item_without_author_identity_unresolved(self):
        payload = load_fixture()
        for item in payload["replies"]:
            if str(item["id"]) == DIRECT_ID:
                item["author"] = {}
        result = read_replies(ROOT_ID, fetch=make_fetch(payload))
        self.assertEqual(by_id(result)[DIRECT_ID]["kind"], "unresolved")
        self.assertTrue(any("unresolved" in w for w in result["warnings"]))

    def test_malformed_item_is_explicit_error(self):
        payload = load_fixture()
        payload["replies"][0]["media"] = "https://example.org/a.jpg"
        calls = []
        with self.assertRaises(MalformedPayloadError) as ctx:
            read_replies(ROOT_ID, fetch=make_fetch(payload, calls))
        self.assertIn("'media'", str(ctx.exception))
        self.assertEqual(len(calls), 1)


class FetchConversationTests(unittest.TestCase):
    """_fetch_conversation: una única GET, sin redirecciones ni reintentos."""

    CONVERSATION_URL = "https://api.fxtwitter.com/2/conversation/2000000000000000001"
    REDIRECT_LOCATION = "https://example.org/destino-que-no-debe-consultarse"

    def test_successful_fetch_performs_exactly_one_get(self):
        payload = json.dumps(load_fixture()).encode("utf-8")
        opener = FakeOpener(lambda request: FakeResponse(payload))
        handlers = []
        with patched_opener(opener, handlers):
            result = read_replies(ROOT_ID)
        self.assertEqual(result["count"], 8)
        self.assertEqual(len(opener.requests), 1)
        request = opener.requests[0]
        self.assertEqual(request.full_url, self.CONVERSATION_URL)
        self.assertEqual(request.get_method(), "GET")
        header_names = {name.lower() for name, _ in request.header_items()}
        self.assertNotIn("cookie", header_names)
        self.assertNotIn("authorization", header_names)

    def _redirect_opener(self):
        def behaviour(request):
            raise http_error(
                request.full_url, 302, {"Location": self.REDIRECT_LOCATION}
            )

        return FakeOpener(behaviour)

    def test_redirect_is_not_followed(self):
        opener = self._redirect_opener()
        handlers = []
        with patched_opener(opener, handlers):
            with self.assertRaises(ReadPostError) as ctx:
                read_replies(ROOT_ID)
        self.assertIn("HTTP 302", str(ctx.exception))
        # El mecanismo real: el handler instalado rechaza seguir la redirección.
        # build_opener recibe la clase _NoRedirect, no una instancia.
        self.assertEqual(len(handlers), 1)
        self.assertIs(handlers[0], read_replies_module._NoRedirect)
        self.assertIsNone(
            handlers[0]().redirect_request(
                opener.requests[0], None, 302, "Found", {}, self.REDIRECT_LOCATION
            )
        )
        requested_urls = [request.full_url for request in opener.requests]
        self.assertNotIn(self.REDIRECT_LOCATION, requested_urls)

    def test_redirect_does_not_trigger_second_request(self):
        opener = self._redirect_opener()
        handlers = []
        with patched_opener(opener, handlers):
            with self.assertRaises(ReadPostError):
                read_replies(ROOT_ID)
        self.assertEqual(len(opener.requests), 1)
        self.assertEqual(opener.requests[0].full_url, self.CONVERSATION_URL)

    def test_http_failure_does_not_retry(self):
        def behaviour(request):
            raise http_error(request.full_url, 500)

        opener = FakeOpener(behaviour)
        handlers = []
        with patched_opener(opener, handlers):
            with self.assertRaises(ReadPostError) as ctx:
                read_replies(ROOT_ID)
        self.assertIn("HTTP 500", str(ctx.exception))
        self.assertEqual(len(opener.requests), 1)
        self.assertEqual(opener.requests[0].full_url, self.CONVERSATION_URL)


class CursorExposureTests(unittest.TestCase):
    """El cursor completo solo aparece en --json, nunca en el CLI humano."""

    CURSOR = "CURSOR_OPACO_QUE_NO_DEBE_IMPRIMIRSE_0123456789"

    def _result(self, cursor_present=True):
        payload = load_fixture()
        if cursor_present:
            payload["cursor"] = {"bottom": self.CURSOR}
        else:
            payload.pop("cursor", None)
        calls = []
        result = read_replies(ROOT_ID, fetch=make_fetch(payload, calls))
        self.assertEqual(len(calls), 1)
        return result

    def _run_cli(self, result, argv):
        output = io.StringIO()
        with mock.patch.object(
            read_replies_module, "read_replies", return_value=result
        ):
            from contextlib import redirect_stdout

            with redirect_stdout(output):
                exit_code = read_replies_module.main(argv)
        self.assertEqual(exit_code, 0)
        return output.getvalue()

    def test_cursor_preserved_exactly_in_json_result(self):
        result = self._result()
        self.assertEqual(result["pagination"]["cursor"], self.CURSOR)
        self.assertTrue(result["pagination"]["cursor_present"])
        self.assertIsNone(result["pagination"]["has_more"])

    def test_cursor_absent(self):
        result = self._result(cursor_present=False)
        self.assertFalse(result["pagination"]["cursor_present"])
        self.assertIsNone(result["pagination"]["cursor"])

    def test_human_cli_does_not_expose_cursor_value(self):
        output = self._run_cli(self._result(), [ROOT_ID])
        self.assertNotIn(self.CURSOR, output)
        self.assertIn("cursor_present: true", output)

    def test_json_cli_preserves_cursor_value(self):
        output = self._run_cli(self._result(), [ROOT_ID, "--json"])
        self.assertIn(self.CURSOR, output)
        parsed = json.loads(output)
        self.assertEqual(parsed["pagination"]["cursor"], self.CURSOR)


if __name__ == "__main__":
    unittest.main()
