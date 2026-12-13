"""Een bestand met meerdere verbindingen tegelijk ophalen (het HyperDownload-idee).

De gewone downloader haalt één bestand met één verbinding binnen. Deze module
splitst een groot bestand in delen en haalt elk deel met een eigen verbinding op,
met per deel een eigen ``.deel``-bestand. Daardoor kan een download:

- sneller gaan, doordat de server (CloudFront bij WeTransfer, GitHub Releases,
  gewone web servers) meerdere bereiken tegelijk bedient;
- gepauzeerd en hervat worden zonder iets kwijt te raken: elk deel weet zelf
  hoeveel bytes het al heeft;
- tegen een verlopen ondertekende link: elk deel vraagt zo nodig een nieuwe link
  aan en gaat verder met een ``Range``-verzoek.

Kleine bestanden en servers die geen bereiken ondersteunen gaan gewoon door de
gewone downloader heen; dat gedrag blijft dus precies zoals het was.
"""

from __future__ import annotations

import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

import requests

from .downloader import (
    CHUNK_SIZE,
    PART_SUFFIX,
    DownloadCancelled,
    DownloadResult,
    download,
    finish_part,
    name_from_direct_link,
    name_from_headers,
    sanitize_filename,
    wait_while_paused,
)
from .wetransfer import TransferError, TransferInfo

SEGMENT_SUFFIX = ".deel"
MANIFEST_SUFFIX = ".delen.json"
MIN_PARALLEL_BYTES = 8 * 1024 * 1024
MIN_SEGMENT_BYTES = 2 * 1024 * 1024
DEFAULT_CONNECTIONS = 4


class RangeUnsupported(Exception):
    """De server negeerde het bereik; dan is de gewone downloader de juiste weg."""


@dataclass
class Probe:
    total: Optional[int] = None
    ranges: bool = False
    server_name: str = ""


def probe(direct_link: str, session: Optional[requests.Session] = None, cancel: Optional[Any] = None) -> Probe:
    """Vraag de eerste byte op: levert de grootte en of de server bereiken doet."""

    http = session or requests.Session()
    try:
        response = http.get(direct_link, stream=True, allow_redirects=True, headers={"Range": "bytes=0-0"}, timeout=(20, 60))
    except requests.RequestException as exc:
        raise TransferError("verbinding", f"Netwerkfout bij het openen van de download: {exc}") from exc
    with response:
        if response.status_code in (403, 404, 410):
            raise TransferError(
                "geen_toegang",
                "De downloadlink is verlopen.",
                "De app vraagt automatisch een nieuwe link aan.",
            )
        if response.status_code not in (200, 206):
            raise TransferError("onbekend", f"De server antwoordde met status {response.status_code}.")
        name = name_from_headers(response)
        if cancel is not None and cancel.is_set():
            raise DownloadCancelled()
        if response.status_code == 206:
            content_range = response.headers.get("content-range", "")
            total = None
            if "/" in content_range:
                tail = content_range.rsplit("/", 1)[-1].strip()
                total = int(tail) if tail.isdigit() else None
            return Probe(total=total, ranges=True, server_name=name)
        length = response.headers.get("content-length")
        return Probe(total=int(length) if length else None, ranges=False, server_name=name)


def _plan_path(directory: Path, base_name: str) -> Path:
    return directory / f"{base_name}{PART_SUFFIX}{MANIFEST_SUFFIX}"


def _segment_path(directory: Path, base_name: str, index: int) -> Path:
    return directory / f"{base_name}{PART_SUFFIX}{SEGMENT_SUFFIX}{index}"


def segment_bounds(total: int, parts: int) -> list[tuple[int, int]]:
    """Verdeel ``total`` bytes over ``parts`` bereiken, elk als (eerste, laatste)."""

    parts = max(1, min(parts, total))
    bounds = []
    for index in range(parts):
        first = total * index // parts
        last = total * (index + 1) // parts - 1
        bounds.append((first, last))
    return bounds


def parts_for(
    total: int,
    connections: int,
    min_parallel: int = MIN_PARALLEL_BYTES,
    min_segment: int = MIN_SEGMENT_BYTES,
) -> int:
    """Hoeveel delen dit bestand krijgt (1 betekent: gewoon, één verbinding)."""

    if total < min_parallel or connections <= 1:
        return 1
    return max(1, min(connections, total // max(1, min_segment)))


def cleanup_segments(directory: Path) -> int:
    """Ruim ``.deel``-bestanden en hun indelingen op die nergens meer bij horen."""

    removed = 0
    directory = Path(directory)
    if not directory.exists():
        return 0
    for pattern in (f"*{PART_SUFFIX}{SEGMENT_SUFFIX}*", f"*{PART_SUFFIX}{MANIFEST_SUFFIX}"):
        for path in directory.glob(pattern):
            path.unlink(missing_ok=True)
            removed += 1
    return removed


def download_parallel(
    info: TransferInfo,
    direct_link: str,
    directory: Path,
    refresh: Optional[Callable[[], str]] = None,
    on_progress: Optional[Callable[[int, Optional[int], float], None]] = None,
    cancel: Optional[Any] = None,
    pause: Optional[Any] = None,
    connections: int = DEFAULT_CONNECTIONS,
    session: Optional[requests.Session] = None,
    chunk_size: int = CHUNK_SIZE,
    name: str = "",
    max_attempts: int = 4,
    min_parallel: int = MIN_PARALLEL_BYTES,
    min_segment: int = MIN_SEGMENT_BYTES,
) -> DownloadResult:
    """Haal ``direct_link`` op, met meerdere verbindingen als dat kan.

    Valt terug op de gewone downloader zodra het bestand klein is, de server geen
    bereiken ondersteunt of er maar één verbinding gevraagd is.
    """

    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    http = session or requests.Session()

    base_name = (
        sanitize_filename(name)
        if (name or "").strip()
        else name_from_direct_link(direct_link)
        or sanitize_filename(info.recommended_filename, f"wetransfer-{info.link.transfer_id or 'bestand'}.zip")
    )

    def single(reason: str = "") -> DownloadResult:
        if reason:
            cleanup_segments(directory)
        return download(
            info,
            direct_link,
            directory,
            refresh=refresh,
            on_progress=on_progress,
            cancel=cancel,
            session=http,
            chunk_size=chunk_size,
            name=name or base_name,
            pause=pause,
            max_attempts=max_attempts,
        )

    if connections <= 1:
        return single()

    try:
        first = probe(direct_link, http, cancel)
    except DownloadCancelled:
        raise
    except TransferError as exc:
        if exc.code == "geen_toegang" and refresh:
            try:
                direct_link = refresh()
            except TransferError:
                raise exc
            first = probe(direct_link, http, cancel)
        else:
            return single()
    except requests.RequestException:
        return single()

    if first.server_name and first.server_name != base_name:
        base_name = first.server_name
    if not first.ranges or not first.total:
        return single()

    total = first.total
    parts = parts_for(total, connections, min_parallel, min_segment)
    if parts <= 1:
        return single()

    plan = _plan_path(directory, base_name)
    if plan.exists():
        try:
            saved = json.loads(plan.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            saved = {}
        if int(saved.get("total", -1)) == total and int(saved.get("parts", -1)) == parts:
            pass
        else:
            cleanup_segments(directory)
    plan.write_text(json.dumps({"total": total, "parts": parts, "name": base_name}), encoding="utf-8")

    bounds = segment_bounds(total, parts)
    started = time.monotonic()
    lock = threading.Lock()
    abort = threading.Event()
    link: dict[str, Any] = {"url": direct_link, "attempts": 0}
    errors: list[Exception] = []
    received = 0
    already = 0

    for index in range(parts):
        path = _segment_path(directory, base_name, index)
        size = path.stat().st_size if path.exists() else 0
        already += min(size, bounds[index][1] - bounds[index][0] + 1)

    speed = 0.0
    last_mark = time.monotonic()
    last_bytes = already

    def report(delta: int = 0) -> None:
        nonlocal speed, last_mark, last_bytes
        now = time.monotonic()
        if now - last_mark >= 0.4:
            speed = (received - last_bytes) / (now - last_mark)
            last_mark, last_bytes = now, received
        if on_progress:
            on_progress(received, total, speed)

    def fresh_link() -> str:
        """Eén keer een nieuwe link aanvragen, ook als er acht delen wachten."""

        if refresh is None:
            return link["url"]
        with lock:
            link["attempts"] += 1
            if link["attempts"] > max_attempts:
                raise TransferError(
                    "geen_toegang",
                    "De downloadlink van WeTransfer is verlopen.",
                    "De app vraagt automatisch een nieuwe link aan.",
                )
            link["url"] = refresh()
            return link["url"]

    def fetch(index: int) -> None:
        nonlocal received
        first_byte, last_byte = bounds[index]
        path = _segment_path(directory, base_name, index)
        needed = last_byte - first_byte + 1
        attempt = 0
        while attempt < max_attempts:
            if abort.is_set():
                return
            attempt += 1
            have = path.stat().st_size if path.exists() else 0
            if have >= needed:
                return
            headers = {"Range": f"bytes={first_byte + have}-{last_byte}"}
            try:
                response = http.get(link["url"], stream=True, allow_redirects=True, headers=headers, timeout=(20, 120))
            except requests.RequestException as exc:
                if attempt < max_attempts:
                    time.sleep(min(2.0, 0.5 * attempt))
                    continue
                raise TransferError(
                    "verbinding",
                    f"De verbinding viel weg tijdens het downloaden ({exc.__class__.__name__}).",
                    "De app gaat verder waar hij gebleven was.",
                ) from exc
            with response:
                if response.status_code in (403, 404, 410):
                    fresh_link()
                    continue
                if response.status_code == 416:
                    return  # dit deel is al compleet
                if response.status_code == 200 and (first_byte + have) > 0:
                    raise RangeUnsupported()
                if response.status_code not in (200, 206):
                    if attempt < max_attempts:
                        continue
                    raise TransferError("onbekend", f"Downloaden mislukt: server antwoordde met status {response.status_code}.")
                mode = "ab" if have else "wb"
                with path.open(mode) as handle:
                    for chunk in response.iter_content(chunk_size=chunk_size):
                        if abort.is_set() or (cancel is not None and cancel.is_set()):
                            raise DownloadCancelled()
                        wait_while_paused(pause, cancel)
                        if not chunk:
                            continue
                        handle.write(chunk)
                        have += len(chunk)
                        with lock:
                            received += len(chunk)
                            report()
                        if have >= needed:
                            return

    try:
        with ThreadPoolExecutor(max_workers=parts, thread_name_prefix="deel") as pool:
            futures = [pool.submit(fetch, index) for index in range(parts)]
            for future in futures:
                try:
                    future.result()
                except RangeUnsupported as exc:
                    errors.append(exc)
                    abort.set()
                except DownloadCancelled:
                    abort.set()
                    raise
                except Exception as exc:  # noqa: BLE001 - netjes doorgeven
                    errors.append(exc)
                    abort.set()
    except DownloadCancelled:
        raise

    if errors:
        cleanup_segments(directory)
        if isinstance(errors[0], RangeUnsupported):
            return single()
        raise errors[0]

    part_path = directory / f"{base_name}{PART_SUFFIX}"
    with part_path.open("wb") as target:
        for index in range(parts):
            piece = _segment_path(directory, base_name, index)
            if not piece.exists():
                raise TransferError("onvolledig", f"Deel {index + 1} van {parts} ontbreekt.")
            with piece.open("rb") as handle:
                while True:
                    block = handle.read(1024 * 1024)
                    if not block:
                        break
                    target.write(block)
    cleanup_segments(directory)
    if on_progress:
        on_progress(total, total, speed)
    return finish_part(
        part_path,
        directory,
        base_name,
        started=started,
        attempts=1,
        resumed_from=already,
        server_name=first.server_name,
        total=total,
    )
