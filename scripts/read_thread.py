#!/usr/bin/env python3
"""Read one public X thread through FxEmbed's documented public API v2.

This module does not log in to X, read browser cookies, use developer API keys,
call private GraphQL endpoints, or automate the X website. It reuses the
reference parser, unauthenticated fetch and post normalisation from
``read_post`` so every post in the thread uses exactly the same schema as a
single-post read.

A post is returned as part of the thread only if it is by the original
author and its ``replying_to.status`` chain connects it to the root or to an
already identified continuation; author match alone is never enough. Posts
by other users, same-author posts demonstrably outside that chain, and
same-author posts whose relation cannot be verified are excluded and counted
separately instead of being presented as part of the author's thread.

``integrity`` describes only the processing of the elements received:
``complete`` means nothing was skipped, repaired or filtered while
normalising them. It never claims the provider returned the whole thread.
Whether the source delivered every post is unverified, so ``completeness``
is always ``"unknown"``; a ``cursor.bottom`` value, when present, is
preserved opaquely without paginating, and its absence proves nothing.
"""
from __future__ import annotations

import argparse
import json
import sys
from typing import Any, Callable

try:
    from scripts.read_post import (
        FX_BASE,
        ReadPostError,
        _default_fetch,
        _normalise_fx_payload,
        parse_post_ref,
    )
except ImportError:  # Direct execution: python3 scripts/read_thread.py ...
    from read_post import (  # type: ignore[no-redef]
        FX_BASE,
        ReadPostError,
        _default_fetch,
        _normalise_fx_payload,
        parse_post_ref,
    )


def _same_author(raw_author: Any, author_id: Any, author_handle: Any) -> bool:
    """True only when the item author verifiably is the thread author."""
    if not isinstance(raw_author, dict):
        return False
    item_id = raw_author.get("id")
    if item_id is not None and author_id is not None:
        return str(item_id) == str(author_id)
    item_handle = raw_author.get("screen_name")
    if item_handle and author_handle:
        return str(item_handle).lower() == str(author_handle).lower()
    return False


def _item_canonical_url(item: dict[str, Any], item_id: str) -> str:
    author = item.get("author") or {}
    handle = author.get("screen_name") if isinstance(author, dict) else None
    if handle:
        return f"https://x.com/{handle}/status/{item_id}"
    return f"https://x.com/i/status/{item_id}"


def read_thread(
    reference: str,
    *,
    timeout: float = 15.0,
    fetch: Callable[[str, float], bytes] = _default_fetch,
) -> dict[str, Any]:
    """Read one public X thread. Uses the unauthenticated FxEmbed endpoint only.

    Returns an envelope with the thread posts in the order the endpoint
    returned them, deduplicated by ID and including the requested post. The
    envelope identifies the source and the integrity of the result:
    ``integrity`` is ``"complete"`` only when the response needed no repair
    or filtering; otherwise it is ``"partial"``, ``partial`` is true and
    ``warnings`` explains what was missing, skipped or excluded.
    """
    if timeout <= 0:
        raise ValueError("timeout debe ser mayor que cero")
    post_id, canonical_url = parse_post_ref(reference)

    url = f"{FX_BASE}/thread/{post_id}"
    try:
        raw = fetch(url, timeout)
    except ReadPostError:
        raise
    except (OSError, ValueError) as exc:
        raise ReadPostError(f"No se pudo consultar el hilo: {exc}") from exc

    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ReadPostError("La respuesta de FxEmbed no era JSON válido.") from exc
    if not isinstance(payload, dict):
        raise ReadPostError("FxEmbed devolvió un formato inesperado.")
    code = payload.get("code")
    if code not in (None, 200):
        raise ReadPostError(f"La fuente informó código {code}.")

    thread_raw = payload.get("thread")
    if thread_raw is None:
        thread_items: list[Any] = []
    elif isinstance(thread_raw, list):
        thread_items = thread_raw
    else:
        raise ReadPostError("FxEmbed devolvió thread con un formato inesperado.")

    warnings: list[str] = []
    original: dict[str, Any] | None = None
    author_id: Any = None
    author_handle: Any = None

    status_raw = payload.get("status")
    if isinstance(status_raw, dict):
        if str(status_raw.get("id") or post_id) != post_id:
            raise ReadPostError("La fuente devolvió un ID distinto al solicitado.")
        original = _normalise_fx_payload(payload, post_id, canonical_url)
        author_id = original["author"].get("id")
        author_handle = original["author"].get("handle")
    else:
        warnings.append("La respuesta no incluyó status; el hilo se reconstruyó solo desde thread.")
        for item in thread_items:
            if isinstance(item, dict) and str(item.get("id") or "") == post_id:
                item_author = item.get("author") or {}
                if isinstance(item_author, dict):
                    author_id = item_author.get("id")
                    author_handle = item_author.get("screen_name")
                break
        if author_id is None and not author_handle:
            raise ReadPostError(
                "La respuesta no incluyó la publicación original ni en status ni en thread."
            )

    def parent_id_of(item: dict[str, Any]) -> str | None:
        replying_to = item.get("replying_to")
        if isinstance(replying_to, dict) and replying_to.get("status"):
            return str(replying_to["status"])
        return None

    # First pass: deduplicate and separate the root and same-author
    # candidates from other authors' posts, preserving endpoint order.
    received_ids = {
        str(item["id"])
        for item in thread_items
        if isinstance(item, dict) and item.get("id")
    } | {post_id}
    candidates: list[tuple[int, dict[str, Any], str]] = []
    # Every encountered ID is remembered, whoever its author is, so a
    # repeated ID always counts once as a removed duplicate and never
    # inflates the exclusion counters.
    encountered_ids: set[str] = set()
    root_position: int | None = None
    root_item: dict[str, Any] | None = None
    duplicates_removed = 0
    excluded_other_authors = 0
    skipped_posts = 0
    skipped_without_warning = 0

    for position, item in enumerate(thread_items):
        if not isinstance(item, dict) or not item.get("id"):
            skipped_posts += 1
            skipped_without_warning += 1
            continue
        item_id = str(item["id"])
        if item_id == post_id:
            if root_position is not None:
                duplicates_removed += 1
            else:
                root_position = position
                root_item = item
            continue
        if item_id in encountered_ids:
            duplicates_removed += 1
            continue
        encountered_ids.add(item_id)
        if not _same_author(item.get("author"), author_id, author_handle):
            excluded_other_authors += 1
            continue
        candidates.append((position, item, item_id))

    # Chain identification: a candidate belongs to the thread only if its
    # replying_to.status connects it to the root or to an already identified
    # continuation. Author match alone is never enough, and relations are
    # never inferred from text, timing or proximity.
    chain_ids: set[str] = {post_id}
    changed = True
    while changed:
        changed = False
        for _, item, item_id in candidates:
            if item_id in chain_ids:
                continue
            if parent_id_of(item) in chain_ids:
                chain_ids.add(item_id)
                changed = True

    excluded_outside_chain = 0
    excluded_unverifiable = 0
    included: list[tuple[int, dict[str, Any], str]] = []
    for position, item, item_id in candidates:
        if item_id in chain_ids:
            included.append((position, item, item_id))
            continue
        parent_id = parent_id_of(item)
        if parent_id is not None and parent_id in received_ids:
            # The parent is present and demonstrably outside the chain.
            excluded_outside_chain += 1
        else:
            # No identifiable parent, or the parent is absent from the
            # response: the connection cannot be verified either way.
            excluded_unverifiable += 1

    # Normalise the root and the confirmed continuations in original order.
    ordered: list[tuple[int, dict[str, Any] | None, str]] = [
        (position, item, item_id) for position, item, item_id in included
    ]
    if root_position is not None:
        ordered.append((root_position, root_item, post_id))
        ordered.sort(key=lambda entry: entry[0])

    posts: list[dict[str, Any]] = []
    seen: set[str] = set()
    for _, item, item_id in ordered:
        if item_id == post_id and original is not None:
            posts.append(original)
            seen.add(item_id)
            continue
        assert item is not None
        try:
            normalised = _normalise_fx_payload(
                {"code": 200, "status": item}, item_id, _item_canonical_url(item, item_id)
            )
        except ReadPostError as exc:
            skipped_posts += 1
            warnings.append(f"Publicación {item_id} omitida: {exc}")
            continue
        posts.append(normalised)
        seen.add(item_id)

    if post_id not in seen:
        if original is None:
            raise ReadPostError(
                "La respuesta no incluyó la publicación original ni en status ni en thread."
            )
        posts.insert(0, original)
        seen.add(post_id)
        if thread_items:
            warnings.append(
                "thread no incluyó la publicación original; se incluyó desde status al principio."
            )

    if not thread_items:
        warnings.append("thread vacío o ausente; se devuelve solo la publicación de status.")
    if duplicates_removed:
        warnings.append(f"Se eliminaron {duplicates_removed} publicación(es) duplicada(s) por ID.")
    if excluded_other_authors:
        warnings.append(
            f"Se excluyeron {excluded_other_authors} respuesta(s) de otros autores; "
            "no forman parte del hilo del autor original."
        )
    if excluded_outside_chain:
        warnings.append(
            f"Se excluyeron {excluded_outside_chain} publicación(es) del autor original "
            "cuya cadena de respuestas no conecta con el hilo solicitado."
        )
    if excluded_unverifiable:
        warnings.append(
            f"Se excluyeron {excluded_unverifiable} publicación(es) del autor original "
            "sin relación verificable con la cadena del hilo; no se puede confirmar "
            "si eran continuaciones legítimas."
        )
    if skipped_without_warning:
        # Always recorded, even when other warnings already exist: each
        # relevant cause keeps its own warning.
        warnings.append(
            f"Se omitieron {skipped_without_warning} elemento(s) de thread sin formato válido."
        )

    cursor_raw = payload.get("cursor")
    cursor_bottom = cursor_raw.get("bottom") if isinstance(cursor_raw, dict) else None
    cursor_present = isinstance(cursor_bottom, str) and bool(cursor_bottom)

    # integrity/partial reflect processing problems only; a cursor alone
    # never marks the result partial, and completeness stays unverified.
    partial = bool(warnings)
    return {
        "id": post_id,
        "url": canonical_url,
        "source": "fxembed_public_api",
        "partial": partial,
        "integrity": "partial" if partial else "complete",
        "count": len(posts),
        "requested_post_included": post_id in seen,
        "duplicates_removed": duplicates_removed,
        "excluded_other_authors": excluded_other_authors,
        "excluded_outside_chain": excluded_outside_chain,
        "excluded_unverifiable": excluded_unverifiable,
        "skipped_posts": skipped_posts,
        "warnings": warnings,
        "pagination": {
            "cursor_present": cursor_present,
            "cursor": cursor_bottom if cursor_present else None,
            "has_more": None,
            "next_page_supported": False,
        },
        "completeness": "unknown",
        "posts": posts,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Lee un hilo público de X sin iniciar sesión ni API key.")
    parser.add_argument("reference", help="URL de X/Twitter o ID numérico de una publicación del hilo")
    parser.add_argument("--timeout", type=float, default=15.0)
    parser.add_argument("--json", action="store_true", help="Imprimir JSON completo")
    args = parser.parse_args(argv)

    try:
        result = read_thread(args.reference, timeout=args.timeout)
    except (ReadPostError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"Hilo de {result['count']} publicación(es) · fuente: {result['source']} · integridad: {result['integrity']} · completitud: {result['completeness']}")
        for warning in result["warnings"]:
            print(f"Aviso: {warning}")
        for index, post in enumerate(result["posts"], 1):
            author = post["author"]
            handle = f"@{author['handle']}" if author.get("handle") else "autor no identificado"
            print(f"\n{index}. {author.get('display_name') or handle} ({handle})")
            print(post["url"])
            if post.get("created_at"):
                print(post["created_at"])
            print()
            print(post["text"])
            if post.get("metrics"):
                print("\nMétricas:", json.dumps(post["metrics"], ensure_ascii=False))
            for item in post.get("media", []):
                print(f"\n[{item['type']}] {item['url']}")
            for link in post.get("links", []):
                print(f"\n[enlace] {link}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
