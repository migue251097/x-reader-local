import importlib.util
import unittest
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("xreader", ROOT / "scripts" / "xreader.py")
xreader = importlib.util.module_from_spec(spec)
assert spec and spec.loader
sys.modules[spec.name] = xreader
spec.loader.exec_module(xreader)


class ParserTests(unittest.TestCase):
    def test_extracts_posts_and_fields(self):
        html = (ROOT / "fixtures" / "example_saved_page.html").read_text(encoding="utf-8")
        result = xreader.parse_saved_html(html)
        self.assertEqual(result["count"], 2)
        self.assertEqual(result["posts"][0]["id"], "1900000000000000001")
        self.assertEqual(result["posts"][0]["author"]["handle"], "example")
        self.assertIn("texto visible", result["posts"][0]["text"])
        self.assertEqual(result["posts"][0]["created_at"], "2026-12-29T12:00:00.000Z")
        self.assertEqual(result["posts"][0]["links"], ["https://example.org/article"])
        self.assertEqual(result["posts"][0]["media"][0]["type"], "image")

    def test_uses_open_graph_fallback_for_single_post(self):
        html = '<meta property="og:url" content="https://x.com/test/status/123"><meta property="og:description" content="Texto de prueba">'
        result = xreader.parse_saved_html(html)
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["posts"][0]["id"], "123")
        self.assertEqual(result["posts"][0]["text"], "Texto de prueba")

    def test_no_content_returns_empty_result(self):
        result = xreader.parse_saved_html("<html><body><p>Sin publicaciones</p></body></html>")
        self.assertEqual(result["count"], 0)


if __name__ == "__main__":
    unittest.main()
