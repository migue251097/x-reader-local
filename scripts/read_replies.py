#!/usr/bin/env python3
"""Read replies to one public X post through FxEmbed's public API v2.

This module does not log in to X, read browser cookies, use developer API keys,
call private GraphQL endpoints, or automate the X website. It makes exactly one
GET to ``/2/conversation/{id}`` without following redirects or retrying, and
reuses the reference parser and post normalisation from ``read_post`` so the
root post and every reply use the same post schema, extended with
``replying_to``.

The endpoint returns a flat ``replies`` list that mixes direct replies, the
author's own thread continuations and nested sub-conversations, in endpoint
order. Every received element is kept in that order and classified; relations
are expressed with ``parent_id``, ``parent_in_response`` and ``kind`` instead
of rebuilding a nested tree that could lose elements.

Pagination is not implemented: the ``cursor.bottom`` value is preserved when
present, but how to send it back has not been verified, so ``has_more`` stays
``None``, ``next_page_supported`` stays ``False`` and the completeness of the
conversation is reported as ``"unknown"``.
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request
from typing import Any, Callable

try:
    from scripts.read_post import (
        ALLOWED_X_HOSTS,
        FX_BASE,
        MAX_RESPONSE_BYTES,
        USER_AGENT,
        ReadPostError,
        _normalise_fx_payload,
        _validate_url,
        parse_post_ref,
    )
    from scripts.read_thread import _same_author
except ImportError:  # Direct execution: python3 scripts/read_replies.py ...
    from read_post import (  # type: ignore[no-redef]
        ALLOWED_X_HOSTS,
        FX_BASE,
        MAX_RESPONSE_BYTES,
        USER_AGENT,
        ReadPostError,
        _normalise_fx_payload,
        _validate_url,
        parse_post_ref,
    )
    from read_thread import _same_author  # type: ignore[no-redef]

KIND_AUTHOR_THREAD_CONTINUATION = "author_thread_continuation"
KIND_DIRECT_REPLY = "direct_reply"
KIND_NESTED_REPLY = "nested_reply"
KIND_UNRESOLVED = "unresolved"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _fetch_conversation(url: str, timeout: float) -> bytes:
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
        raise ReadPostError(f"HTTP {exc.code} al consultar la fuente.") from exc
    except urllib.error.URLError as exc:
        raise ReadPostError(f"No se pudo conectar con la fuente: {exc.reason}") from exc
    except TimeoutError as exc:
        raise ReadPostError("La fuente agotó el tiempo de espera.") from exc


def _normalise_replying_to(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    normalised: dict[str, Any] = {}
    if raw.get("screen_name"):
        normalised["handle"] = raw["screen_name"]
    if raw.get("status"):
        normalised["status_id"] = str(raw["status"])
    if raw.get("url") is not None:
        normalised["url"] = _validate_url(
            raw["url"], "replying_to.url", ALLOWED_X_HOSTS
        )
    if raw.get("profile_url") is not None:
        normalised["profile_url"] = _validate_url(
            raw["profile_url"], "replying_to.profile_url", ALLOWED_X_HOSTS
        )
    return normalised or None


def _parent_id(raw_item: dict[str, Any]) -> str | None:
    replying_to = raw_item.get("replying_to")
    if isinstance(replying_to, dict) and replying_to.get("status"):
        return str(replying_to["status"])
    return None


def _item_canonical_url(item: dict[str, Any], item_id: str) -> str:
    author = item.get("author") or {}
    handle = author.get("screen_name") if isinstance(author, dict) else None
    if handle:
        return f"https://x.com/{handle}/status/{item_id}"
    return f"https://x.com/i/status/{item_id}"


def _normalise_item(item: dict[str, Any], item_id: str, canonical_url: str) -> dict[str, Any]:
    normalised = _normalise_fx_payload(
        {"code": 200, "status": item}, item_id, canonical_url
    )
    normalised["replying_to"] = _normalise_replying_to(item.get("replying_to"))
    return normalised


def read_replies(
    reference: str,
    *,
    timeout: float = 15.0,
    fetch: Callable[[str, float], bytes] = _fetch_conversation,
) -> dict[str, Any]:
    """Read the conversation replies to one public X post.

    Returns the normalised root post separately in ``status`` and every
    received reply, deduplicated by ID and in endpoint order, in ``items``.
    Each item adds ``position`` (original zero-based index in ``replies``),
    ``parent_id``, ``parent_in_response`` and ``kind`` to the post schema.
    The root post is never duplicated inside ``items``.
    """
    if timeout <= 0:
        raise ValueError("timeout debe ser mayor que cero")
    post_id, canonical_url = parse_post_ref(reference)

    url = f"{FX_BASE}/conversation/{post_id}"
    try:
        raw = fetch(url, timeout)
    except ReadPostError:
        raise
    except (OSError, ValueError) as exc:
        raise ReadPostError(f"No se pudo consultar la conversación: {exc}") from exc

    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ReadPostError("La respuesta de FxEmbed no era JSON válido.") from exc
    if not isinstance(payload, dict):
        raise ReadPostError("FxEmbed devolvió un formato inesperado.")
    code = payload.get("code")
    if code not in (None, 200):
        raise ReadPostError(f"La fuente informó código {code}.")

    replies_raw = payload.get("replies")
    if replies_raw is None:
        replies_items: list[Any] = []
    elif isinstance(replies_raw, list):
        replies_items = replies_raw
    else:
        raise ReadPostError("FxEmbed devolvió replies con un formato inesperado.")
    thread_raw = payload.get("thread")
    thread_items = thread_raw if isinstance(thread_raw, list) else []

    warnings: list[str] = []

    # Root post: status first, then thread, then replies. It stays separate
    # and is removed from items wherever else it appears.
    root_raw = payload.get("status")
    if not isinstance(root_raw, dict):
        root_raw = None
        for candidate in [*thread_items, *replies_items]:
            if isinstance(candidate, dict) and str(candidate.get("id") or "") == post_id:
                root_raw = candidate
                break
        if root_raw is None:
            raise ReadPostError(
                "La respuesta no incluyó la publicación raíz ni en status, thread ni replies."
            )
        warnings.append("La respuesta no incluyó status; la raíz se tomó de thread/replies.")
    if str(root_raw.get("id") or post_id) != post_id:
        raise ReadPostError("La fuente devolvió un ID distinto al solicitado.")
    status = _normalise_item(root_raw, post_id, canonical_url)
    author_id = status["author"].get("id")
    author_handle = status["author"].get("handle")

    # Deduplicate by ID, preserving endpoint order and original positions.
    kept: list[tuple[int, dict[str, Any], str]] = []
    seen: set[str] = {post_id}
    duplicates_removed = 0
    for position, item in enumerate(replies_items):
        if not isinstance(item, dict) or not item.get("id"):
            raise ReadPostError(
                f"El elemento {position} de replies no tiene un formato válido."
            )
        item_id = str(item["id"])
        if item_id in seen:
            duplicates_removed += 1
            continue
        seen.add(item_id)
        kept.append((position, item, item_id))

    received_ids = {post_id} | {item_id for _, _, item_id in kept}

    # Identify the author's thread chain iteratively from the root, so order
    # in the response does not matter. An author post whose parent is another
    # user's post never enters the chain.
    chain_ids: set[str] = {post_id}
    changed = True
    while changed:
        changed = False
        for _, item, item_id in kept:
            if item_id in chain_ids:
                continue
            if _parent_id(item) in chain_ids and _same_author(
                item.get("author"), author_id, author_handle
            ):
                chain_ids.add(item_id)
                changed = True

    def identity_known(author: Any) -> bool:
        return isinstance(author, dict) and bool(
            author.get("id") or author.get("screen_name")
        )

    root_identity_known = bool(author_id or author_handle)
    identity_unresolved = 0

    items: list[dict[str, Any]] = []
    summary = {
        KIND_AUTHOR_THREAD_CONTINUATION: 0,
        KIND_DIRECT_REPLY: 0,
        KIND_NESTED_REPLY: 0,
        KIND_UNRESOLVED: 0,
    }
    for position, item, item_id in kept:
        parent_id = _parent_id(item)
        parent_in_response = parent_id in received_ids if parent_id else False
        if item_id in chain_ids:
            kind = KIND_AUTHOR_THREAD_CONTINUATION
        elif parent_id == post_id:
            if root_identity_known and identity_known(item.get("author")):
                kind = KIND_DIRECT_REPLY
            else:
                # Without the root author's identity (or the item's), a
                # direct reply cannot be distinguished from an author
                # continuation: leave it unresolved instead of guessing.
                kind = KIND_UNRESOLVED
                identity_unresolved += 1
        elif parent_id and parent_in_response:
            # The structural relation is determinable regardless of author
            # identity, so nested replies keep their classification.
            kind = KIND_NESTED_REPLY
        else:
            kind = KIND_UNRESOLVED
        summary[kind] += 1

        normalised = _normalise_item(item, item_id, _item_canonical_url(item, item_id))
        normalised["position"] = position
        normalised["parent_id"] = parent_id
        normalised["parent_in_response"] = parent_in_response
        normalised["kind"] = kind
        items.append(normalised)

    if identity_unresolved:
        warnings.append(
            "La identidad del autor de la raíz o de algunos elementos no es "
            f"identificable; {identity_unresolved} elemento(s) quedaron como "
            "unresolved porque no se puede distinguir una respuesta directa "
            "de una continuación del autor."
        )

    cursor_raw = payload.get("cursor")
    cursor_bottom = cursor_raw.get("bottom") if isinstance(cursor_raw, dict) else None
    cursor_present = isinstance(cursor_bottom, str) and bool(cursor_bottom)

    return {
        "id": post_id,
        "url": canonical_url,
        "source": "fxembed_public_api",
        "status": status,
        "items": items,
        "count": len(items),
        "received_count": len(replies_items),
        "summary": summary,
        "duplicates_removed": duplicates_removed,
        "pagination": {
            "cursor_present": cursor_present,
            "cursor": cursor_bottom if cursor_present else None,
            "has_more": None,
            "next_page_supported": False,
        },
        "completeness": "unknown",
        "warnings": warnings,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Lee las respuestas de una publicación pública de X sin iniciar sesión ni API key."
    )
    parser.add_argument("reference", help="URL de X/Twitter o ID numérico de la publicación raíz")
    parser.add_argument("--timeout", type=float, default=15.0)
    parser.add_argument("--json", action="store_true", help="Imprimir JSON completo")
    args = parser.parse_args(argv)

    try:
        result = read_replies(args.reference, timeout=args.timeout)
    except (ReadPostError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        status = result["status"]
        author = status["author"]
        handle = f"@{author['handle']}" if author.get("handle") else "autor no identificado"
        print(f"{author.get('display_name') or handle} ({handle})")
        print(status["url"])
        print()
        print(status["text"])
        print(
            f"\n{result['count']} elemento(s) en la conversación · "
            f"fuente: {result['source']} · completitud: {result['completeness']}"
        )
        print("Resumen:", json.dumps(result["summary"], ensure_ascii=False))
        # The opaque cursor value only appears in --json output, never in
        # the human CLI, warnings or errors.
        print(
            "cursor_present:",
            str(result["pagination"]["cursor_present"]).lower(),
        )
        for warning in result["warnings"]:
            print(f"Aviso: {warning}")
        for item in result["items"]:
            item_author = item["author"]
            item_handle = (
                f"@{item_author['handle']}" if item_author.get("handle") else "autor no identificado"
            )
            print(f"\n[{item['position']}] {item['kind']} · {item_handle} · {item['url']}")
            print(item["text"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
