#!/usr/bin/env python3
"""X Reader Local: parse user-supplied, locally saved X page HTML.

This program performs no network requests and does not automate x.com.
It parses only the HTML file supplied by the user.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urljoin, urlparse

STATUS_RE = re.compile(r"/(?:[^/?#]+/)?status/(\d+)(?:[/?#]|$)")
HANDLE_RE = re.compile(r"^/@?([A-Za-z0-9_]{1,15})/?$")
VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}


@dataclass
class Node:
    tag: str
    attrs: dict[str, str] = field(default_factory=dict)
    children: list[Node | str] = field(default_factory=list)
    parent: Node | None = None

    def walk(self) -> Iterable[Node]:
        yield self
        for child in self.children:
            if isinstance(child, Node):
                yield from child.walk()

    def text(self) -> str:
        parts: list[str] = []
        for child in self.children:
            parts.append(child.text() if isinstance(child, Node) else child)
        return " ".join(" ".join(parts).split())

    def ancestors(self) -> Iterable[Node]:
        cur = self.parent
        while cur is not None:
            yield cur
            cur = cur.parent


class _TreeParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = Node("document")
        self.stack = [self.root]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        node = Node(tag.lower(), {k.lower(): (v or "") for k, v in attrs}, parent=self.stack[-1])
        self.stack[-1].children.append(node)
        if tag.lower() not in VOID_TAGS:
            self.stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        node = Node(tag.lower(), {k.lower(): (v or "") for k, v in attrs}, parent=self.stack[-1])
        self.stack[-1].children.append(node)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                break

    def handle_data(self, data: str) -> None:
        if data:
            self.stack[-1].children.append(data)


def _nodes(root: Node, predicate) -> list[Node]:
    return [n for n in root.walk() if predicate(n)]


def _meta(root: Node) -> dict[str, str]:
    result: dict[str, str] = {}
    for n in _nodes(root, lambda x: x.tag == "meta"):
        key = n.attrs.get("property") or n.attrs.get("name") or ""
        value = n.attrs.get("content", "").strip()
        if key and value:
            result[key.lower()] = value
    return result


def _is_status_href(href: str) -> bool:
    return bool(STATUS_RE.search(urlparse(href).path or href))


def _canonical_status_url(href: str, base_url: str = "https://x.com") -> tuple[str | None, str | None]:
    absolute = urljoin(base_url.rstrip("/") + "/", href)
    parsed = urlparse(absolute)
    match = STATUS_RE.search(parsed.path)
    if not match:
        return None, None
    tweet_id = match.group(1)
    path_parts = [p for p in parsed.path.split("/") if p]
    handle = None
    if len(path_parts) >= 3 and path_parts[-2] == "status":
        handle = path_parts[-3].lstrip("@")
    if handle and handle.lower() != "i":
        return f"https://x.com/{handle}/status/{tweet_id}", tweet_id
    return f"https://x.com/i/status/{tweet_id}", tweet_id


def _clean_handle(value: str) -> str | None:
    match = HANDLE_RE.match(value.strip())
    return match.group(1) if match else None


def _find_first(root: Node, *, tag: str | None = None, testid: str | None = None) -> Node | None:
    for node in root.walk():
        if tag and node.tag != tag:
            continue
        if testid and node.attrs.get("data-testid") != testid:
            continue
        return node
    return None


def _extract_post(article: Node, source_url: str | None) -> dict[str, Any] | None:
    all_nodes = list(article.walk())
    status_links: list[tuple[str, str, str | None]] = []
    for node in all_nodes:
        if node.tag != "a":
            continue
        href = node.attrs.get("href", "").strip()
        if not href:
            continue
        canonical, tweet_id = _canonical_status_url(href, source_url or "https://x.com")
        if canonical and tweet_id:
            status_links.append((canonical, tweet_id, href))
    if not status_links:
        return None

    # Prefer a status link that identifies the author rather than a generic /i/status URL.
    url, tweet_id, raw_href = next(
        (x for x in status_links if "/i/status/" not in x[0]), status_links[0]
    )
    handle_match = re.search(r"https?://(?:www\.)?(?:x\.com|twitter\.com)/([^/]+)/status/", url)
    handle = handle_match.group(1) if handle_match and handle_match.group(1).lower() != "i" else None

    text_node = _find_first(article, testid="tweetText")
    body_text = text_node.text() if text_node else ""

    time_node = _find_first(article, tag="time")
    created_at = time_node.attrs.get("datetime") if time_node else None

    name_node = _find_first(article, testid="User-Name")
    display_name = None
    if name_node:
        name_text = name_node.text()
        if handle:
            name_text = re.split(rf"@{re.escape(handle)}\b", name_text, maxsplit=1)[0]
        display_name = name_text.strip(" ·\u00b7\n") or None

    if not handle:
        for node in all_nodes:
            if node.tag == "a":
                candidate = _clean_handle(node.attrs.get("href", ""))
                if candidate:
                    handle = candidate
                    break

    if not display_name:
        for node in all_nodes:
            if node.tag == "a" and node.attrs.get("href") and _clean_handle(node.attrs["href"]):
                text = node.text().strip()
                if text and not text.startswith("@"):
                    display_name = text
                    break

    links: list[str] = []
    media: list[dict[str, str]] = []
    metrics: list[str] = []
    for node in all_nodes:
        if node.tag == "a":
            href = node.attrs.get("href", "").strip()
            if href.startswith(("http://", "https://")):
                host = (urlparse(href).hostname or "").lower()
                if host not in {"x.com", "www.x.com", "twitter.com", "www.twitter.com"} and href not in links:
                    links.append(href)
        if node.tag == "img":
            blocked_avatar = any("User-Avatar" in anc.attrs.get("data-testid", "") for anc in node.ancestors())
            src = node.attrs.get("src") or node.attrs.get("data-src")
            if src and not blocked_avatar:
                item = {"type": "image", "url": urljoin(source_url or "https://x.com", src)}
                if node.attrs.get("alt"):
                    item["alt"] = node.attrs["alt"]
                if item not in media:
                    media.append(item)
        if node.tag == "video":
            video_url = node.attrs.get("src") or ""
            poster = node.attrs.get("poster") or ""
            if video_url or poster:
                item = {"type": "video"}
                if video_url:
                    item["url"] = urljoin(source_url or "https://x.com", video_url)
                if poster:
                    item["poster"] = urljoin(source_url or "https://x.com", poster)
                media.append(item)
        if node.attrs.get("aria-label"):
            label = node.attrs["aria-label"].strip()
            if label and label not in metrics:
                metrics.append(label)

    return {
        "id": tweet_id,
        "url": url,
        "author": {
            "handle": handle,
            "display_name": display_name,
        },
        "created_at": created_at,
        "text": body_text,
        "links": links,
        "media": media,
        "metrics_labels": metrics,
        "source": "user_saved_html",
    }


def parse_saved_html(html: str, source_url: str | None = None) -> dict[str, Any]:
    """Parse visible post data from locally supplied HTML. No network access."""
    parser = _TreeParser()
    parser.feed(html)
    root = parser.root
    meta = _meta(root)

    articles = _nodes(
        root,
        lambda n: n.tag == "article" or n.attrs.get("data-testid") == "tweet",
    )
    # Avoid treating nested quote-post containers as independent top-level records.
    selected: list[Node] = []
    selected_ids: set[int] = set()
    for article in articles:
        if any(id(parent) in selected_ids for parent in article.ancestors()):
            continue
        selected.append(article)
        selected_ids.add(id(article))

    posts: list[dict[str, Any]] = []
    seen: set[str] = set()
    for article in selected:
        post = _extract_post(article, source_url)
        if post and post["id"] not in seen:
            seen.add(post["id"])
            posts.append(post)

    if not posts:
        single_url = meta.get("og:url") or source_url
        single_desc = meta.get("og:description") or meta.get("twitter:description")
        if single_url and single_desc:
            canonical, tweet_id = _canonical_status_url(single_url, source_url or "https://x.com")
            if canonical and tweet_id:
                posts.append({
                    "id": tweet_id,
                    "url": canonical,
                    "author": {"handle": None, "display_name": meta.get("og:title") or meta.get("twitter:title")},
                    "created_at": None,
                    "text": single_desc,
                    "links": [],
                    "media": [],
                    "metrics_labels": [],
                    "source": "saved_html_metadata",
                })

    return {
        "schema_version": "1.0",
        "source": {
            "type": "local_html",
            "url": source_url or meta.get("og:url"),
            "title": meta.get("og:title") or meta.get("twitter:title"),
            "description": meta.get("og:description") or meta.get("twitter:description"),
        },
        "posts": posts,
        "count": len(posts),
        "limitations": [
            "Only data present in the supplied HTML is available.",
            "Content loaded later by JavaScript may be absent from a saved HTML file.",
            "Missing fields are left null or empty; no values are inferred.",
        ],
    }


def to_markdown(result: dict[str, Any]) -> str:
    lines = ["# Lectura local de X", ""]
    source = result.get("source") or {}
    if source.get("title"):
        lines.extend([f"**Página:** {source['title']}", ""])
    if source.get("url"):
        lines.extend([f"**Origen:** {source['url']}", ""])
    lines.append(f"**Publicaciones encontradas:** {result.get('count', 0)}")
    lines.append("")
    for i, post in enumerate(result.get("posts", []), 1):
        author = post.get("author") or {}
        name = author.get("display_name") or "Autor sin identificar"
        handle = f" (@{author['handle']})" if author.get("handle") else ""
        lines.extend([f"## {i}. {name}{handle}"])
        if post.get("created_at"):
            lines.append(f"**Fecha:** {post['created_at']}")
        lines.append(f"**Enlace:** {post.get('url', '')}")
        lines.append("")
        lines.append(post.get("text") or "[No se encontró texto visible en el HTML guardado]")
        if post.get("links"):
            lines.extend(["", "**Enlaces externos:**"])
            lines.extend(f"- {url}" for url in post["links"])
        if post.get("media"):
            lines.extend(["", "**Medios:**"])
            lines.extend(f"- {m.get('type')}: {m.get('url') or m.get('poster') or '(sin URL)'}" for m in post["media"])
        if post.get("metrics_labels"):
            lines.extend(["", "**Etiquetas de métricas disponibles:** " + "; ".join(post["metrics_labels"])])
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description="Parsea un archivo HTML de X guardado manualmente; no accede a Internet.")
    ap.add_argument("html_file", help="Ruta a un archivo .html guardado por el usuario, o - para stdin")
    ap.add_argument("--url", help="URL original de la página (solo como metadato de origen)")
    ap.add_argument("--format", choices=("json", "markdown"), default="json")
    ap.add_argument("--output", help="Ruta de salida; por defecto stdout")
    args = ap.parse_args()

    try:
        if args.html_file == "-":
            html = sys.stdin.read()
        else:
            html = Path(args.html_file).read_text(encoding="utf-8", errors="replace")
        result = parse_saved_html(html, source_url=args.url)
        output = json.dumps(result, ensure_ascii=False, indent=2) if args.format == "json" else to_markdown(result)
        if args.output:
            Path(args.output).write_text(output, encoding="utf-8")
        else:
            sys.stdout.write(output)
        return 0
    except OSError as exc:
        print(f"xreader: no se pudo leer/escribir el archivo: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # defensive CLI boundary
        print(f"xreader: error al procesar el HTML: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
