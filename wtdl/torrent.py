"""Magnet-links en .torrent-bestanden aan een torrent-programma overdragen.

Een torrent heeft een eigen programma nodig dat de stukjes bij andere computers
ophaalt; dat bouwen we niet zelf. Deze module praat met wat er al is:

- **qBittorrent** met de Web UI aan (Instellingen > Web UI): de app zet de magnet
  of het .torrent-adres erin en leest de voortgang terug, zodat de download in
  dezelfde wachtrij en op dezelfde pagina te zien is.
- **aria2c** als dat op de computer staat (bijvoorbeeld via Scoop of Chocolatey):
  de app start het en laat het zijn werk doen.

Is er geen van beide, dan zegt de app dat eerlijk in plaats van te doen alsof.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

import requests

from .wetransfer import TransferError

MAGNET_RE = re.compile(r"magnet:\?xt=urn:btih:[A-Za-z0-9]+[^\s\"'<>]*", re.IGNORECASE)
TORRENT_RE = re.compile(r"https?://[^\s\"'<>]+\.torrent\b", re.IGNORECASE)


def is_magnet(text: str) -> bool:
    return bool(MAGNET_RE.search(text or ""))


def is_torrent_source(text: str) -> bool:
    return bool(is_magnet(text) or TORRENT_RE.search(text or ""))


def extract_torrents(text: str) -> list[str]:
    """Alle magnet-links en .torrent-adressen uit een lap tekst, zonder dubbelen."""

    found: list[str] = []
    for pattern in (MAGNET_RE, TORRENT_RE):
        for match in pattern.findall(text or ""):
            if match not in found:
                found.append(match)
    return found


def torrent_name(source: str) -> str:
    """Een leesbare naam voor in de wachtrij."""

    if is_magnet(source):
        match = re.search(r"dn=([^&]+)", source)
        if match:
            from urllib.parse import unquote_plus

            return unquote_plus(match.group(1))[:80]
        hash_match = re.search(r"btih:([A-Za-z0-9]+)", source)
        return f"torrent {hash_match.group(1)[:12]}" if hash_match else "torrent"
    return source.rsplit("/", 1)[-1][:80]


@dataclass
class TorrentStatus:
    """Wat het torrent-programma over deze download zegt."""

    state: str = ""          # downloading, stalledDL, uploading, pausedDL, error, ...
    name: str = ""
    size: int = 0
    received: int = 0
    speed: float = 0.0
    path: str = ""

    @property
    def finished(self) -> bool:
        return self.state in {
            "uploading",
            "stalledUP",
            "pausedUP",
            "queuedUP",
            "forcedUP",
            "checkingUP",
            "completed",
        }

    @property
    def failed(self) -> bool:
        return self.state in {"error", "missingFiles", "unknown"}


class TorrentEngine:
    """Wat een torrent-programma moet kunnen voor deze app."""

    label = "torrent"

    def available(self) -> bool:  # pragma: no cover - door de kinderen ingevuld
        raise NotImplementedError

    def add(self, source: str, save_path: Path) -> str:  # pragma: no cover
        raise NotImplementedError

    def status(self, torrent_id: str) -> Optional[TorrentStatus]:  # pragma: no cover
        return None

    def cancel(self, torrent_id: str) -> None:  # pragma: no cover
        return None


class QBittorrentEngine(TorrentEngine):
    """qBittorrent met de Web UI; de gewone keuze op een pc die al torrents doet."""

    label = "qBittorrent"

    def __init__(self, base_url: str, username: str = "", password: str = "", timeout: float = 10.0) -> None:
        self.base_url = (base_url or "").rstrip("/")
        self.username = username
        self.password = password
        self.timeout = timeout
        self.session = requests.Session()
        self._logged_in = False

    def available(self) -> bool:
        return bool(self.base_url)

    def _login(self) -> None:
        if self._logged_in:
            return
        try:
            response = self.session.post(
                f"{self.base_url}/api/v2/auth/login",
                data={"username": self.username, "password": self.password},
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise TransferError(
                "torrent",
                f"qBittorrent is niet bereikbaar op {self.base_url}.",
                f"Controleer het adres en of de Web UI aanstaat ({exc.__class__.__name__}).",
            ) from exc
        if response.status_code == 403:
            raise TransferError("torrent", "qBittorrent weigert dit adres.", "Zet je eigen IP-adres op de lijst in qBittorrent.")
        if response.status_code != 200 or "Ok" not in response.text:
            raise TransferError(
                "torrent",
                "Inloggen bij qBittorrent mislukte.",
                "Controleer de gebruikersnaam en het wachtwoord van de Web UI.",
            )
        self._logged_in = True

    def add(self, source: str, save_path: Path) -> str:
        self._login()
        data: dict[str, Any] = {"savepath": str(save_path), "category": "wetransfer-ophalen"}
        if is_magnet(source):
            data["urls"] = source
        else:
            data["urls"] = source
        try:
            response = self.session.post(
                f"{self.base_url}/api/v2/torrents/add",
                data=data,
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise TransferError("torrent", f"Toevoegen aan qBittorrent mislukte: {exc}") from exc
        if response.status_code != 200:
            raise TransferError("torrent", f"qBittorrent antwoordde met status {response.status_code}.")
        return self._hash_for(source)

    def _hash_for(self, source: str) -> str:
        match = re.search(r"btih:([A-Za-z0-9]+)", source or "", re.IGNORECASE)
        return match.group(1).lower() if match else ""

    def status(self, torrent_id: str) -> Optional[TorrentStatus]:
        self._login()
        params = {"hashes": torrent_id} if torrent_id else {}
        try:
            response = self.session.get(
                f"{self.base_url}/api/v2/torrents/info", params=params, timeout=self.timeout
            )
        except requests.RequestException:
            return None
        if response.status_code != 200:
            return None
        try:
            entries = response.json()
        except ValueError:
            return None
        if not entries:
            return None
        entry = entries[0]
        return TorrentStatus(
            state=str(entry.get("state", "")),
            name=str(entry.get("name", "")),
            size=int(entry.get("size") or entry.get("total_size") or 0),
            received=int(entry.get("completed") or entry.get("downloaded") or 0),
            speed=float(entry.get("dlspeed") or 0.0),
            path=str(entry.get("content_path") or entry.get("save_path") or ""),
        )

    def cancel(self, torrent_id: str) -> None:
        self._login()
        try:
            self.session.post(
                f"{self.base_url}/api/v2/torrents/delete",
                data={"hashes": torrent_id, "deleteFiles": "false"},
                timeout=self.timeout,
            )
        except requests.RequestException:
            pass


class Aria2Engine(TorrentEngine):
    """aria2c, als dat op de computer staat."""

    label = "aria2c"

    def __init__(self, executable: str = "aria2c") -> None:
        self.executable = executable
        self.processes: dict[str, subprocess.Popen[Any]] = {}
        self._lock = threading.Lock()

    def available(self) -> bool:
        return bool(shutil.which(self.executable))

    def add(self, source: str, save_path: Path) -> str:
        if not self.available():
            raise TransferError("torrent", "aria2c staat niet op deze computer.")
        save_path.mkdir(parents=True, exist_ok=True)
        command = [self.executable, "--seed-time=0", f"--dir={save_path}", source]
        creation = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        process = subprocess.Popen(  # noqa: S603 - eigen opdrachtregel, geen shell
            command,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creation,
        )
        identifier = f"aria2-{process.pid}"
        with self._lock:
            self.processes[identifier] = process
        return identifier

    def status(self, torrent_id: str) -> Optional[TorrentStatus]:
        with self._lock:
            process = self.processes.get(torrent_id)
        if process is None:
            return None
        code = process.poll()
        if code is None:
            return TorrentStatus(state="downloading", name=torrent_id)
        self.processes.pop(torrent_id, None)
        if code == 0:
            return TorrentStatus(state="completed", name=torrent_id)
        return TorrentStatus(state="error", name=torrent_id)


def engine_for(settings: Any) -> Optional[TorrentEngine]:
    """Het torrent-programma dat deze instellingen aanwijzen, of niets."""

    if not getattr(settings, "torrent_enabled", False):
        return None
    choice = str(getattr(settings, "torrent_engine", "auto") or "auto").lower()
    if choice in ("auto", "qbittorrent", "qbit"):
        base = str(getattr(settings, "qbit_url", "") or "").strip()
        if base:
            return QBittorrentEngine(
                base,
                str(getattr(settings, "qbit_user", "") or ""),
                str(getattr(settings, "qbit_password", "") or ""),
            )
        if choice == "qbittorrent":
            raise TransferError(
                "torrent",
                "Er is geen adres van qBittorrent ingevuld.",
                "Vul het adres van de Web UI in, bijvoorbeeld http://192.168.1.100:8080.",
            )
    if choice in ("auto", "aria2", "aria2c"):
        aria = Aria2Engine()
        if aria.available():
            return aria
        if choice in ("aria2", "aria2c"):
            raise TransferError(
                "torrent",
                "aria2c staat niet op deze computer.",
                "Installeer aria2 (bijvoorbeeld met Scoop) of gebruik qBittorrent.",
            )
    raise TransferError(
        "torrent",
        "Er is geen torrent-programma ingesteld.",
        "Zet in de instellingen qBittorrent aan (met de Web UI) of installeer aria2.",
    )


def wait_for(engine: TorrentEngine, torrent_id: str, on_update: Any, cancel: Any = None, pause: Any = None,
             interval: float = 2.0, timeout: float = 24 * 3600) -> TorrentStatus:
    """Volg een torrent tot hij klaar is en meld de voortgang onderweg."""

    deadline = time.monotonic() + timeout
    last = TorrentStatus()
    while time.monotonic() < deadline:
        if cancel is not None and cancel.is_set():
            return last
        if pause is not None and pause.is_set():
            time.sleep(interval)
            continue
        status = engine.status(torrent_id)
        if status is not None:
            last = status
            on_update(status)
            if status.finished or status.failed:
                return status
        elif isinstance(engine, Aria2Engine):
            return last
        time.sleep(interval)
    return last
