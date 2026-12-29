#!/usr/bin/env python3
"""Read one public X post through documented, unauthenticated endpoints.

This module does not log in to X, read browser cookies, use developer API keys,
call private GraphQL endpoints, or automate the X website.

Primary source: FxEmbed's documented public FxTwitter API v2.
Fallback: X's public oEmbed endpoint (which may return less information).
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from typing import Any, Callable

FX_BASE = "https://api.fxtwitter.com/2"
OEMBED_URL = "https://publish.x.com/oembed"
USER_AGENT = "XReaderLocal/0.1 (read-only public-post reader)"
MAX_RESPONSE_BYTES = 5 * 1024 * 1024
POST_ID_RE = re.compile(r"^\d{2,20}$")
POST_PATH_RE = re.compile(r"/(?:[^/?#]+/)?status/(\d{2,20})(?:[/?#]|$)", re.I)
ALLOWED_X_HOSTS = {"x.com", "www.x.com", "mobile.x.com", "twitter.com", "www.twitter.com", "mobile.twitter.com"}
# CDN hosts observed in real provider responses kept as fixtures:
# pbs.twimg.com (avatars, photo media, thumbnails) and
# video.twimg.com (video media). No other image host is assumed legitimate.
ALLOWED_MEDIA_HOSTS = {"pbs.twimg.com", "video.twimg.com"}


class ReadPostError(RuntimeError):
    """Raised when no public source can return the requested post."""


class MalformedPayloadError(ReadPostError):
    """Raised when the source returns a structure with unexpected types.

    The message names the defective field. Malformed data is never silently
    converted to empty values or invented content, and it does not activate
    the oEmbed fallback: it is not a provider outage.
    """


class HttpRedirectError(ReadPostError):
    """Raised when a source answers with an HTTP redirect.

    Redirects are never followed: the ``Location`` target is not consulted.
    This is a distinct error so a 3xx from FxEmbed does not activate the
    oEmbed fallback, which is reserved for provider failures.
    """


class _BlockquoteText(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.in_blockquote = 0
        self.parts: list[str] = []
        self.links: list[str] = []
        self._anchor_skip_stack: list[bool] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attrs_d = {k.lower(): (v or "") for k, v in attrs}
        if tag.lower() == "blockquote" and "twitter-tweet" in attrs_d.get("class", ""):
            self.in_blockquote += 1
        if self.in_blockquote and tag.lower() == "a":
            href = attrs_d.get("href", "").strip()
            parsed = urllib.parse.urlparse(href)
            host = (parsed.hostname or "").lower()
            is_post_permalink = bool(POST_PATH_RE.search(parsed.path)) and host in ALLOWED_X_HOSTS
            self._anchor_skip_stack.append(is_post_permalink)
            if href.startswith(("http://", "https://")) and host not in ALLOWED_X_HOSTS and href not in self.links:
                self.links.append(href)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "a" and self.in_blockquote and self._anchor_skip_stack:
            self._anchor_skip_stack.pop()
        elif tag.lower() == "blockquote" and self.in_blockquote:
            self.in_blockquote -= 1

    def handle_data(self, data: str) -> None:
        if self.in_blockquote and data.strip() and not any(self._anchor_skip_stack):
            self.parts.append(data.strip())


POST_URL_PATH_RE = re.compile(r"^/([A-Za-z0-9_]{1,15})/status/(\d{2,20})/?$", re.I)


def parse_post_ref(value: str) -> tuple[str, str]:
    """Return (post_id, canonical_url); accept an X post URL or a numeric ID.

    A URL must have exactly the shape ``https://x.com/{handle}/status/{id}``
    on an allowed X/Twitter host: a valid handle (1-15 alphanumeric or
    underscore characters), a numeric ID, and no extra path segments or
    prefixes. Query strings and fragments are tolerated, as before.
    """
    value = value.strip()
    if POST_ID_RE.fullmatch(value):
        return value, f"https://x.com/i/status/{value}"

    parsed = urllib.parse.urlparse(value if "://" in value else f"https://{value}")
    host = (parsed.hostname or "").lower()
    if (
        parsed.scheme not in ("http", "https")
        or host not in ALLOWED_X_HOSTS
        or parsed.username
        or parsed.password
    ):
        raise ValueError("Usá una URL de x.com/twitter.com o el ID numérico de una publicación.")

    match = POST_URL_PATH_RE.fullmatch(parsed.path)
    if not match:
        raise ValueError(
            "La URL debe tener la forma https://x.com/{usuario}/status/{id}, "
            "sin segmentos adicionales."
        )

    handle, post_id = match.group(1), match.group(2)
    return post_id, f"https://x.com/{handle}/status/{post_id}"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _default_fetch(url: str, timeout: float) -> bytes:
    """One unauthenticated GET. No redirects, no retries, no credentials."""
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/json,text/html;q=0.9,*/*;q=0.8",
        },
        method="GET",
    )
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(request, timeout=timeout) as response:
            body = response.read(MAX_RESPONSE_BYTES + 1)
            if len(body) > MAX_RESPONSE_BYTES:
                raise ReadPostError("La fuente devolvió una respuesta demasiado grande.")
            return body
    except urllib.error.HTTPError as exc:
        if 300 <= exc.code < 400:
            raise HttpRedirectError(
                f"HTTP {exc.code}: redirección rechazada; "
                "no se sigue el encabezado Location."
            ) from exc
        raise ReadPostError(f"HTTP {exc.code} al consultar la fuente.") from exc
    except urllib.error.URLError as exc:
        raise ReadPostError(f"No se pudo conectar con la fuente: {exc.reason}") from exc
    except TimeoutError as exc:
        raise ReadPostError("La fuente agotó el tiempo de espera.") from exc


def _number(value: Any) -> int | float | None:
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _malformed(field: str, value: Any, expected: str) -> MalformedPayloadError:
    return MalformedPayloadError(
        f"La fuente devolvió el campo '{field}' con un tipo inesperado "
        f"({type(value).__name__}); se esperaba {expected}."
    )


def _optional_str(container: dict[str, Any], key: str, field: str) -> str | None:
    value = container.get(key)
    if value is not None and not isinstance(value, str):
        raise _malformed(field, value, "una cadena o null")
    return value


def _validate_url(
    value: Any, field: str, allowed_hosts: set[str] | None = None
) -> str | None:
    """Validate a provider URL field; absent/null stays optional.

    A present value must be an absolute HTTPS URL with a valid host, no
    embedded credentials and, when ``allowed_hosts`` is given, a host in
    that set. Invalid values are never rebuilt or passed through: they
    raise ``MalformedPayloadError`` naming the field. This applies only to
    provider metadata URLs, never to links the author wrote in the text.
    """
    if value is None:
        return None
    if not isinstance(value, str) or not value or any(c.isspace() for c in value):
        raise _malformed(field, value, "una URL HTTPS válida o null")
    try:
        parsed = urllib.parse.urlparse(value)
        host = (parsed.hostname or "").lower()
        _ = parsed.port
    except ValueError:
        raise _malformed(field, value, "una URL HTTPS válida o null") from None
    if (
        parsed.scheme != "https"
        or not host
        or parsed.username
        or parsed.password
        or (allowed_hosts is not None and host not in allowed_hosts)
    ):
        expected = (
            "una URL HTTPS de un dominio permitido o null"
            if allowed_hosts is not None
            else "una URL HTTPS válida o null"
        )
        raise _malformed(field, value, expected)
    return value


def _optional_url(
    container: dict[str, Any],
    key: str,
    field: str,
    allowed_hosts: set[str] | None = None,
) -> str | None:
    return _validate_url(container.get(key), field, allowed_hosts)


def _normalise_media(status: dict[str, Any]) -> list[dict[str, Any]]:
    media = status.get("media")
    if media is None:
        media = {}
    elif not isinstance(media, dict):
        raise _malformed("media", media, "un objeto o null")
    output: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    for key, kind in (("photos", "image"), ("videos", "video")):
        items = media.get(key)
        if items is None:
            items = []
        elif not isinstance(items, list):
            raise _malformed(f"media.{key}", items, "una lista o null")
        for index, item in enumerate(items):
            if not isinstance(item, dict):
                raise _malformed(f"media.{key}[{index}]", item, "un objeto")
            url = _optional_url(
                item, "url", f"media.{key}[{index}].url", ALLOWED_MEDIA_HOSTS
            )
            thumbnail_url = _optional_url(
                item,
                "thumbnail_url",
                f"media.{key}[{index}].thumbnail_url",
                ALLOWED_MEDIA_HOSTS,
            )
            url = url or thumbnail_url
            if not url:
                continue
            identity = (kind, url)
            if identity in seen:
                continue
            seen.add(identity)
            entry: dict[str, Any] = {"type": kind, "url": url}
            alt = _optional_str(item, "altText", f"media.{key}[{index}].altText")
            if alt is not None:
                entry["alt"] = alt
            for source_key in ("width", "height", "duration"):
                value = item.get(source_key)
                if value is not None:
                    if _number(value) is None:
                        raise _malformed(
                            f"media.{key}[{index}].{source_key}", value, "un número o null"
                        )
                    entry[source_key] = value
            output.append(entry)

    external = media.get("external")
    if external is not None:
        if not isinstance(external, dict):
            raise _malformed("media.external", external, "un objeto o null")
        # An external card legitimately points outside X: any HTTPS host is
        # allowed, but the scheme/host/credentials rules still apply.
        url = _optional_url(external, "url", "media.external.url")
        thumbnail_url = _optional_url(
            external, "thumbnail_url", "media.external.thumbnail_url"
        )
        if url:
            identity = ("external", url)
            if identity not in seen:
                seen.add(identity)
                output.append(
                    {"type": "external", "url": url, "thumbnail_url": thumbnail_url}
                )
    return output


def _normalise_text(status: dict[str, Any]) -> str:
    text = _optional_str(status, "text", "text")
    raw_text = status.get("raw_text")
    raw_value = None
    if raw_text is not None:
        if not isinstance(raw_text, dict):
            raise _malformed("raw_text", raw_text, "un objeto o null")
        raw_value = _optional_str(raw_text, "text", "raw_text.text")
    return text or raw_value or ""


def _normalise_fx_payload(payload: dict[str, Any], requested_id: str, canonical_url: str) -> dict[str, Any]:
    code = payload.get("code")
    if code not in (None, 200):
        raise ReadPostError(f"La fuente informó código {code}.")
    status = payload.get("status")
    if not isinstance(status, dict):
        raise ReadPostError("La fuente no devolvió el objeto de la publicación.")
    if status.get("type") == "tombstone":
        reason = status.get("reason") or "unavailable"
        raise ReadPostError(f"La publicación no está disponible: {reason}.")
    raw_id = status.get("id")
    if raw_id is None or not str(raw_id).isdigit():
        # The id is never optional and is never replaced by the requested
        # one: a missing or non-numeric id means the provider response is
        # incomplete or wrong, and that must stay visible.
        raise _malformed("id", raw_id, "un ID numérico")
    if str(raw_id) != requested_id:
        raise ReadPostError("La fuente devolvió un ID distinto al solicitado.")

    author = status.get("author") or {}
    if not isinstance(author, dict):
        author = {}
    counts = {
        "likes": _number(status.get("likes")),
        "reposts": _number(status.get("reposts")),
        "quotes": _number(status.get("quotes")),
        "replies": _number(status.get("replies")),
        "views": _number(status.get("views")),
        "bookmarks": _number(status.get("bookmarks")),
    }
    quote = status.get("quote")
    quote_data = None
    if isinstance(quote, dict) and quote.get("type") != "tombstone":
        quote_author = quote.get("author") or {}
        quote_data = {
            "id": quote.get("id"),
            "url": _optional_url(quote, "url", "quote.url", ALLOWED_X_HOSTS),
            "text": quote.get("text"),
            "author": {
                "handle": quote_author.get("screen_name") if isinstance(quote_author, dict) else None,
                "display_name": quote_author.get("name") if isinstance(quote_author, dict) else None,
            },
        }

    text = _normalise_text(status)
    links = []
    for match in re.findall(r"https?://[^\s<>()]+", text):
        clean_url = match.rstrip(".,!?;:。。，！？”’\"'")
        if clean_url and clean_url not in links:
            links.append(clean_url)

    return {
        "id": requested_id,
        "url": _optional_url(status, "url", "url", ALLOWED_X_HOSTS) or canonical_url,
        "text": text,
        "links": links,
        "created_at": status.get("created_at"),
        "created_timestamp": _number(status.get("created_timestamp")),
        "author": {
            "handle": author.get("screen_name"),
            "display_name": author.get("name"),
            "id": author.get("id"),
            "avatar_url": _optional_url(
                author, "avatar_url", "author.avatar_url", ALLOWED_MEDIA_HOSTS
            ),
        },
        "metrics": {key: value for key, value in counts.items() if value is not None},
        "media": _normalise_media(status),
        "quote": quote_data,
        "source": "fxembed_public_api",
        "partial": False,
    }


def _fetch_fxembed(post_id: str, canonical_url: str, fetch: Callable[[str, float], bytes], timeout: float, language: str | None) -> dict[str, Any]:
    query = {"about_account": "1"}
    if language:
        query["lang"] = language
    url = f"{FX_BASE}/status/{post_id}?{urllib.parse.urlencode(query)}"
    try:
        payload = json.loads(fetch(url, timeout).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ReadPostError("La respuesta de FxEmbed no era JSON válido.") from exc
    if not isinstance(payload, dict):
        raise ReadPostError("FxEmbed devolvió un formato inesperado.")
    return _normalise_fx_payload(payload, post_id, canonical_url)


def _fetch_oembed(canonical_url: str, post_id: str, fetch: Callable[[str, float], bytes], timeout: float) -> dict[str, Any]:
    query = urllib.parse.urlencode({"url": canonical_url, "omit_script": "true", "dnt": "true"})
    url = f"{OEMBED_URL}?{query}"
    try:
        payload = json.loads(fetch(url, timeout).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ReadPostError("La respuesta oEmbed de X no era JSON válido.") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("html"), str):
        raise ReadPostError("X oEmbed no devolvió el HTML de la publicación.")

    parser = _BlockquoteText()
    parser.feed(payload["html"])
    text = " ".join(" ".join(parser.parts).split())
    if not text:
        raise ReadPostError("X oEmbed no incluyó texto legible de la publicación.")

    author_url = payload.get("author_url") or ""
    author_handle = None
    author_match = re.search(r"(?:x|twitter)\.com/([A-Za-z0-9_]{1,15})/?$", author_url, re.I)
    if author_match:
        author_handle = author_match.group(1)

    # Remove a trailing attribution when the provider includes it in the blockquote text.
    # X oEmbed appends "— Author (@handle)" after the post text; the date that
    # follows it is inside the permalink anchor and never reaches this text.
    author_name = payload.get("author_name")
    if author_name:
        handle_suffix = rf"(?:\s*\(@{re.escape(author_handle)}\))?" if author_handle else ""
        text = re.sub(rf"\s*[—–-]\s*{re.escape(author_name)}{handle_suffix}\s*$", "", text).strip()

    links = parser.links
    return {
        "id": post_id,
        "url": canonical_url,
        "text": text,
        "created_at": None,
        "created_timestamp": None,
        "author": {
            "handle": author_handle,
            "display_name": author_name,
            "id": None,
            "avatar_url": None,
        },
        "metrics": {},
        "media": [],
        "quote": None,
        "links": links,
        "source": "x_oembed",
        "partial": True,
    }


def read_post(
    reference: str,
    *,
    timeout: float = 15.0,
    language: str | None = "es",
    fetch: Callable[[str, float], bytes] = _default_fetch,
) -> dict[str, Any]:
    """Read one public X post. Uses documented unauthenticated endpoints only."""
    if timeout <= 0:
        raise ValueError("timeout debe ser mayor que cero")
    post_id, canonical_url = parse_post_ref(reference)
    errors: list[str] = []

    # The third-party public endpoint is tried first because it returns structured data.
    try:
        return _fetch_fxembed(post_id, canonical_url, fetch, timeout, language)
    except (HttpRedirectError, MalformedPayloadError):
        # Neither a redirect nor a malformed structure is a provider outage:
        # never fall back, never follow it, never add another request.
        raise
    except (ReadPostError, OSError, ValueError) as exc:
        errors.append(f"FxEmbed: {exc}")

    # X's published oEmbed endpoint is a lower-fidelity fallback, not a full archive API.
    try:
        return _fetch_oembed(canonical_url, post_id, fetch, timeout)
    except HttpRedirectError:
        raise
    except (ReadPostError, OSError, ValueError) as exc:
        errors.append(f"X oEmbed: {exc}")

    raise ReadPostError("No se pudo leer la publicación. " + " | ".join(errors))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Lee una publicación pública de X sin iniciar sesión ni API key.")
    parser.add_argument("reference", help="URL de X/Twitter o ID numérico de la publicación")
    parser.add_argument("--timeout", type=float, default=15.0)
    parser.add_argument("--lang", default="es", help="Idioma para traducción inline si está disponible")
    parser.add_argument("--json", action="store_true", help="Imprimir JSON completo")
    args = parser.parse_args(argv)

    try:
        result = read_post(args.reference, timeout=args.timeout, language=args.lang)
    except (ReadPostError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        author = result["author"]
        handle = f"@{author['handle']}" if author.get("handle") else "autor no identificado"
        print(f"{author.get('display_name') or handle} ({handle})")
        print(result["url"])
        if result.get("created_at"):
            print(result["created_at"])
        print(f"Fuente: {result['source']}" + (" · resultado parcial" if result["partial"] else ""))
        print()
        print(result["text"])
        if result.get("metrics"):
            print("\nMétricas:", json.dumps(result["metrics"], ensure_ascii=False))
        for item in result.get("media", []):
            print(f"\n[{item['type']}] {item['url']}")
        for link in result.get("links", []):
            print(f"\n[enlace] {link}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
