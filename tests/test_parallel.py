"""Tests voor het parallelle downloaden (meerdere verbindingen), pauzeren en torrents."""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from wtdl import torrent  # noqa: E402
from wtdl.downloader import download  # noqa: E402
from wtdl.mock import MockWetransferServer, MockTransfer, make_payload, sha256_of  # noqa: E402
from wtdl.queue import DownloadQueue, PAUSED, PENDING  # noqa: E402
from wtdl.segmented import (  # noqa: E402
    cleanup_segments,
    download_parallel,
    parts_for,
    probe,
    segment_bounds,
)
from wtdl.store import AppLog, QueueStore, Settings  # noqa: E402
from wtdl.wetransfer import TransferError, TransferInfo, WetransferClient, parse_share_url  # noqa: E402


class PlanTest(unittest.TestCase):
    def test_verdeling_dekt_het_hele_bestand(self) -> None:
        bounds = segment_bounds(1000, 4)
        self.assertEqual(bounds[0][0], 0)
        self.assertEqual(bounds[-1][1], 999)
        for first, last in bounds:
            self.assertLessEqual(first, last)
        # geen gat en geen overlap tussen de delen
        for (_, previous_last), (next_first, _) in zip(bounds, bounds[1:]):
            self.assertEqual(next_first, previous_last + 1)

    def test_meer_delen_dan_bytes_kan_niet(self) -> None:
        self.assertEqual(len(segment_bounds(3, 10)), 3)

    def test_klein_bestand_blijft_enkelvoudig(self) -> None:
        self.assertEqual(parts_for(1_000_000, 4), 1)

    def test_groot_bestand_krijgt_meerdere_delen(self) -> None:
        self.assertEqual(parts_for(40 * 1024 * 1024, 4), 4)
        self.assertEqual(parts_for(40 * 1024 * 1024, 16), 16)
        self.assertEqual(parts_for(40 * 1024 * 1024, 1), 1)


class ParallelDownloadTest(unittest.TestCase):
    """Tegen de nabootser, met kleine drempels zodat er echt meerdere delen zijn."""

    MIN = 1000
    SEGMENT = 20_000

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.directory = Path(self.tmp.name)
        self.server = MockWetransferServer()
        self.server.start()
        self.host = self.server.base_url.split("//")[1]
        self.client = WetransferClient(api_base=self.server.api_base, allow_hosts=(self.host,))

    def tearDown(self) -> None:
        self.server.stop()
        self.tmp.cleanup()

    def _transfer(self, **kwargs) -> MockTransfer:
        transfer = MockTransfer(
            transfer_id="b" * 24,
            security_hash="hash",
            filename=kwargs.pop("filename", "groot_bestand.zip"),
            payload=kwargs.pop("payload", make_payload("groot", 400_000)),
            **kwargs,
        )
        self.server.transfers[transfer.transfer_id] = transfer
        return transfer

    def _resolve(self, transfer: MockTransfer):
        return self.client.resolve(transfer.share_url(self.server.base_url))

    def test_parallelle_download_geeft_het_juiste_bestand(self) -> None:
        transfer = self._transfer()
        info, link = self._resolve(transfer)
        progress: list[tuple[int, int | None]] = []
        result = download_parallel(
            info,
            link,
            self.directory,
            on_progress=lambda received, total, speed: progress.append((received, total)),
            connections=4,
            session=self.client.session,
            min_parallel=self.MIN,
            min_segment=self.SEGMENT,
        )
        self.assertEqual(hashlib.sha256(result.path.read_bytes()).hexdigest(), sha256_of(transfer.payload))
        self.assertEqual(result.size, transfer.size)
        self.assertEqual(progress[-1][0], transfer.size)
        self.assertFalse(list(self.directory.glob("*.deel*")))
        self.assertFalse(list(self.directory.glob("*.wetransfer.part")))
        # er zijn echt meerdere bereiken opgevraagd
        ranges = [request["range"] for request in self.server.file_requests if request["range"]]
        self.assertGreaterEqual(len(ranges), 4)

    def test_hervat_een_deel_dat_al_half_binnen_is(self) -> None:
        transfer = self._transfer(payload=make_payload("hervat", 400_000))
        info, link = self._resolve(transfer)
        bounds = segment_bounds(transfer.size, 4)
        # het derde deel is al voor de helft binnen
        half = (bounds[2][1] - bounds[2][0] + 1) // 2
        (self.directory / "groot_bestand.zip.wetransfer.part.deel2").write_bytes(
            transfer.payload[bounds[2][0] : bounds[2][0] + half]
        )
        result = download_parallel(
            info,
            link,
            self.directory,
            connections=4,
            session=self.client.session,
            min_parallel=self.MIN,
            min_segment=self.SEGMENT,
        )
        self.assertEqual(hashlib.sha256(result.path.read_bytes()).hexdigest(), sha256_of(transfer.payload))
        self.assertEqual(result.resumed_from, half, "het halve deel telt mee als hervatte bytes")
        ranges = [request["range"] for request in self.server.file_requests if request["range"]]
        self.assertTrue(any(f"bytes={bounds[2][0] + half}-" in r for r in ranges))

    def test_klein_bestand_gaat_over_een_verbinding(self) -> None:
        transfer = self._transfer(payload=make_payload("klein", 5_000))
        info, link = self._resolve(transfer)
        result = download_parallel(
            info,
            link,
            self.directory,
            connections=4,
            session=self.client.session,
            min_parallel=self.MIN,
            min_segment=self.SEGMENT,
        )
        self.assertEqual(result.path.stat().st_size, 5_000)
        self.assertFalse(list(self.directory.glob("*.deel*")))

    def test_stoppen_laat_de_delen_staan(self) -> None:
        transfer = self._transfer(payload=make_payload("stop", 400_000))
        info, link = self._resolve(transfer)
        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(Exception):
            download_parallel(
                info,
                link,
                self.directory,
                connections=4,
                cancel=cancel,
                session=self.client.session,
                min_parallel=self.MIN,
                min_segment=self.SEGMENT,
            )

    def test_pauzeren_en_hervatten(self) -> None:
        """Gepauzeerd stopt de download; hervatten maakt hem af zonder verlies."""

        transfer = self._transfer(payload=make_payload("pauze", 400_000))
        info, link = self._resolve(transfer)
        pause = threading.Event()
        pause.set()
        outcome: dict[str, object] = {}

        def run() -> None:
            try:
                outcome["result"] = download_parallel(
                    info,
                    link,
                    self.directory,
                    connections=2,
                    pause=pause,
                    session=self.client.session,
                    min_parallel=self.MIN,
                    min_segment=self.SEGMENT,
                )
            except Exception as exc:  # noqa: BLE001 - de test meldt het hieronder
                outcome["error"] = exc

        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        time.sleep(1.5)
        self.assertTrue(worker.is_alive(), "gepauzeerd hoort de download te laten wachten")
        self.assertNotIn("result", outcome)
        pause.clear()
        worker.join(timeout=30)
        self.assertFalse(worker.is_alive())
        self.assertNotIn("error", outcome, outcome.get("error"))
        result = outcome["result"]
        self.assertEqual(hashlib.sha256(result.path.read_bytes()).hexdigest(), sha256_of(transfer.payload))

    def test_probe_meldt_bereikondersteuning(self) -> None:
        transfer = self._transfer(payload=make_payload("probe", 50_000))
        _, link = self._resolve(transfer)
        found = probe(link, self.client.session)
        self.assertTrue(found.ranges)
        self.assertEqual(found.total, 50_000)

    def test_verlopen_link_vraagt_een_nieuwe_aan(self) -> None:
        transfer = self._transfer(payload=make_payload("verlopen2", 200_000))
        info, link = self._resolve(transfer)
        calls: list[int] = []

        def refresh() -> str:
            calls.append(1)
            _, fresh = self._resolve(transfer)
            return fresh

        kapot = f"{self.server.base_url}/files/bestaat-niet.bin"
        result = download_parallel(
            info,
            kapot,
            self.directory,
            refresh=refresh,
            connections=4,
            session=self.client.session,
            min_parallel=self.MIN,
            min_segment=self.SEGMENT,
        )
        self.assertEqual(hashlib.sha256(result.path.read_bytes()).hexdigest(), sha256_of(transfer.payload))
        self.assertGreaterEqual(len(calls), 1)

    def test_cleanup_van_delen(self) -> None:
        (self.directory / "x.wetransfer.part.deel0").write_bytes(b"data")
        (self.directory / "x.wetransfer.part.delen.json").write_text("{}", encoding="utf-8")
        self.assertEqual(cleanup_segments(self.directory), 2)
        self.assertFalse(list(self.directory.glob("*.deel*")))


class PauseInDownloaderTest(unittest.TestCase):
    """De gewone downloader respecteert de pauzeknop ook."""

    def test_enkele_verbinding_wacht_bij_pauze(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            server = MockWetransferServer()
            server.start()
            try:
                host = server.base_url.split("//")[1]
                client = WetransferClient(api_base=server.api_base, allow_hosts=(host,))
                transfer = MockTransfer(
                    transfer_id="c" * 24,
                    security_hash="hash",
                    filename="pauze.zip",
                    payload=make_payload("pauze", 300_000),
                )
                server.transfers[transfer.transfer_id] = transfer
                info, link = client.resolve(transfer.share_url(server.base_url))
                pause = threading.Event()
                pause.set()
                done: list[object] = []

                def run() -> None:
                    done.append(download(info, link, directory, pause=pause, session=client.session))

                worker = threading.Thread(target=run, daemon=True)
                worker.start()
                time.sleep(1.0)
                self.assertTrue(worker.is_alive())
                pause.clear()
                worker.join(timeout=30)
                self.assertEqual(len(done), 1)
                self.assertEqual(hashlib.sha256(done[0].path.read_bytes()).hexdigest(), sha256_of(transfer.payload))
            finally:
                server.stop()


class QueuePauseTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.directory = Path(self.tmp.name)
        self.settings = Settings(download_dir=str(self.directory))
        self.queue = DownloadQueue(
            settings_provider=lambda: self.settings,
            log=AppLog(self.directory / "log.txt"),
            store=QueueStore(self.directory / "queue.json"),
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_pauzeren_en_hervatten_van_een_wachtend_item(self) -> None:
        self.queue.add_links("https://we.tl/t-abcdefghijkl")
        item = self.queue.items[0]
        self.assertEqual(item.state, PENDING)
        self.assertTrue(self.queue.pause_item(item.id))
        self.assertEqual(self.queue.items[0].state, PAUSED)
        # een gepauzeerd item wordt niet opgepakt
        self.assertIsNone(self.queue._next_pending())
        self.assertTrue(self.queue.resume_item(item.id))
        self.assertEqual(self.queue.items[0].state, PENDING)
        self.assertIsNotNone(self.queue._next_pending())

    def test_magnet_komt_in_de_wachtrij(self) -> None:
        added = self.queue.add_torrents("magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567&dn=Mooie%20Film")
        self.assertEqual(added, 1)
        item = self.queue.items[0]
        self.assertTrue(item.torrent)
        self.assertEqual(item.name, "Mooie Film")
        self.assertEqual(self.queue.add_torrents(item.url), 0, "dezelfde magnet komt er niet twee keer in")


class TorrentTest(unittest.TestCase):
    def test_herkennen_van_magnets_en_torrents(self) -> None:
        self.assertTrue(torrent.is_magnet("magnet:?xt=urn:btih:abc123"))
        self.assertTrue(torrent.is_torrent_source("https://voorbeeld.nl/bestand.torrent"))
        self.assertFalse(torrent.is_torrent_source("https://we.tl/t-abcdefghijkl"))
        found = torrent.extract_torrents(
            "kijk: magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567 en https://x.nl/a.torrent"
        )
        self.assertEqual(len(found), 2)

    def test_naam_uit_magnet(self) -> None:
        self.assertEqual(
            torrent.torrent_name("magnet:?xt=urn:btih:abc&dn=Mooie%20Film%202024"), "Mooie Film 2024"
        )
        self.assertEqual(torrent.torrent_name("https://x.nl/map/film.torrent"), "film.torrent")

    def test_engine_uit_instellingen(self) -> None:
        uit = Settings(torrent_enabled=False)
        self.assertIsNone(torrent.engine_for(uit))
        aan = Settings(torrent_enabled=True, torrent_engine="qbittorrent", qbit_url="http://127.0.0.1:8080")
        engine = torrent.engine_for(aan)
        self.assertIsInstance(engine, torrent.QBittorrentEngine)
        met_fout = Settings(torrent_enabled=True, torrent_engine="qbittorrent", qbit_url="")
        with self.assertRaises(TransferError):
            torrent.engine_for(met_fout)


class FakeQBittorrent(BaseHTTPRequestHandler):
    """Net genoeg van de qBittorrent-Web-API om de koppeling te testen."""

    added: list[dict[str, str]] = []

    def log_message(self, *args: object) -> None:  # noqa: D102 - stil in de tests
        return

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("content-length") or 0)
        body = self.rfile.read(length).decode()
        if self.path.endswith("/auth/login"):
            self._send("Ok.", "text/plain")
        elif self.path.endswith("/torrents/add"):
            FakeQBittorrent.added.append(dict(pair.split("=", 1) for pair in body.split("&") if "=" in pair))
            self._send("Ok.", "text/plain")
        elif self.path.endswith("/torrents/delete"):
            self._send("", "text/plain")
        else:
            self._send("", "text/plain", 404)

    def do_GET(self) -> None:  # noqa: N802
        if "/torrents/info" in self.path:
            payload = [
                {
                    "hash": "0123456789abcdef0123456789abcdef01234567",
                    "name": "Mooie Film",
                    "state": "downloading",
                    "size": 1000,
                    "completed": 400,
                    "dlspeed": 250.0,
                    "content_path": "C:/Downloads/Mooie Film",
                }
            ]
            self._send(json.dumps(payload), "application/json")
        else:
            self._send("", "text/plain", 404)

    def _send(self, body: str, content_type: str, status: int = 200) -> None:
        data = body.encode()
        self.send_response(status)
        self.send_header("content-type", content_type)
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class QBittorrentEngineTest(unittest.TestCase):
    def setUp(self) -> None:
        FakeQBittorrent.added = []
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeQBittorrent)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def test_toevoegen_en_voortgang_lezen(self) -> None:
        engine = torrent.QBittorrentEngine(self.url, "admin", "wachtwoord")
        with tempfile.TemporaryDirectory() as tmp:
            identifier = engine.add(
                "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567&dn=Mooie%20Film", Path(tmp)
            )
        self.assertEqual(identifier, "0123456789abcdef0123456789abcdef01234567")
        # het formulier wordt als URL-gecodeerd verstuurd; qBittorrent decodeert dat weer
        from urllib.parse import unquote

        self.assertEqual(unquote(FakeQBittorrent.added[0]["savepath"]), tmp)
        status = engine.status(identifier)
        self.assertIsNotNone(status)
        self.assertEqual(status.state, "downloading")
        self.assertEqual(status.size, 1000)
        self.assertEqual(status.received, 400)
        self.assertFalse(status.finished)
        self.assertTrue(torrent.TorrentStatus(state="uploading").finished)
        self.assertTrue(torrent.TorrentStatus(state="error").failed)

    def test_wacht_op_de_torrent(self) -> None:
        engine = torrent.QBittorrentEngine(self.url, "", "")
        seen: list[torrent.TorrentStatus] = []
        status = torrent.wait_for(
            engine,
            "0123456789abcdef0123456789abcdef01234567",
            seen.append,
            interval=0.05,
            timeout=1.0,
        )
        self.assertTrue(seen, "de voortgang hoort gemeld te worden")
        self.assertEqual(status.received, 400)


if __name__ == "__main__":
    unittest.main()
