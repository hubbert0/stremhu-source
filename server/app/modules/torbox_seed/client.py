from pathlib import Path
from typing import Any

import httpx

from app.common.logger import logger
from app.modules.torbox_seed.logic import TorboxTorrent, parse_torbox_torrent
from app.modules.torbox_seed.storage import save_torrent_file

TORBOX_API_URL = "https://api.torbox.app"


class TorboxApiError(Exception):
    pass


class TorboxClient:
    def __init__(
        self,
        api_key: str,
        base_url: str = TORBOX_API_URL,
        timeout: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
        torrent_store: Path | None = None,
    ):
        self._api_key = api_key
        self._base_url = base_url
        self._timeout = timeout
        self._transport = transport
        # Ha meg van adva, a feltöltött .torrent fájlok másolata ide kerül
        # (a beragadt letöltések újrafelvételéhez).
        self._torrent_store = torrent_store

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self._base_url,
            headers={"Authorization": f"Bearer {self._api_key}"},
            timeout=self._timeout,
            transport=self._transport,
        )

    @staticmethod
    def _unwrap(response: httpx.Response) -> Any:
        try:
            body = response.json()
        except ValueError as e:
            raise TorboxApiError(
                f"Érvénytelen TorBox-válasz (HTTP {response.status_code})"
            ) from e

        if response.status_code >= 400 or not body.get("success", False):
            detail = body.get("detail") or body.get("error") or "ismeretlen hiba"
            raise TorboxApiError(f"TorBox-hiba (HTTP {response.status_code}): {detail}")

        return body.get("data")

    async def list_torrents(self) -> list[TorboxTorrent]:
        async with self._client() as client:
            response = await client.get(
                "/v1/api/torrents/mylist",
                params={"bypass_cache": "true", "limit": 1000},
            )

        # Üres lista esetén a TorBox 404-et is adhat.
        if response.status_code == 404:
            return []

        data = self._unwrap(response)
        if not data:
            return []
        if isinstance(data, dict):
            data = [data]

        return [parse_torbox_torrent(item) for item in data]

    async def _control(self, torrent_id: int, operation: str) -> None:
        async with self._client() as client:
            response = await client.post(
                "/v1/api/torrents/controltorrent",
                json={"torrent_id": torrent_id, "operation": operation},
            )
        self._unwrap(response)

    async def stop_seeding(self, torrent_id: int) -> None:
        """Leállítja a seedelést. A fájl a TorBoxon marad, és lejátszható.

        (A TorBox már nem ismeri a „pause” műveletet; az elfogadottak:
        reannounce, delete, resume, stop_seeding.)"""
        await self._control(torrent_id, "stop_seeding")

    async def resume_torrent(self, torrent_id: int) -> None:
        await self._control(torrent_id, "resume")

    async def reannounce(self, torrent_id: int) -> None:
        """Újra bejelentkezik a trackernél (új seederlistát kér)."""
        await self._control(torrent_id, "reannounce")

    async def delete_torrent(self, torrent_id: int) -> None:
        await self._control(torrent_id, "delete")

    async def list_raw(self) -> list[dict[str, Any]]:
        """A torrentlista nyers formában (állapot, haladás, méret is)."""
        async with self._client() as client:
            response = await client.get(
                "/v1/api/torrents/mylist",
                params={"bypass_cache": "true", "limit": 1000},
            )
        if response.status_code == 404:
            return []
        data = self._unwrap(response)
        if not data:
            return []
        return [data] if isinstance(data, dict) else list(data)

    async def create_torrent(
        self,
        *,
        torrent_file: bytes | None = None,
        filename: str = "upload.torrent",
        magnet: str | None = None,
    ) -> tuple[dict[str, Any], str]:
        """Új torrent a TorBoxra (.torrent fájlból vagy magnetlinkből).

        A seedelésről a fiók alapbeállítása dönt (seed=1); a helykezelés a
        Hit'n'Run teljesülése után amúgy is leállítja."""
        # A TorBox multipart űrlapot vár, magnetlinknél is.
        parts: dict[str, tuple[str | None, bytes | str, str] | tuple[None, str]] = {
            "seed": (None, "1"),
            "allow_zip": (None, "false"),
        }
        if torrent_file is not None:
            parts["file"] = (filename, torrent_file, "application/x-bittorrent")
        elif magnet:
            parts["magnet"] = (None, magnet)
        else:
            raise TorboxApiError("Nincs megadva torrent.")
        async with self._client() as client:
            response = await client.post("/v1/api/torrents/createtorrent", files=parts)
        data = self._unwrap(response) or {}
        try:
            detail = str(response.json().get("detail") or "")
        except ValueError:
            detail = ""
        data = data if isinstance(data, dict) else {}
        if torrent_file is not None and self._torrent_store is not None:
            self._remember(torrent_file, str(data.get("hash") or ""))
        return data, detail

    def _remember(self, torrent_file: bytes, info_hash: str) -> None:
        """Eltárolja a .torrent fájlt (hiba esetén csak naplóz)."""
        if self._torrent_store is None:
            return
        try:
            if not info_hash:
                from app.common.torrent_info import parse_torrent_info

                info_hash = parse_torrent_info(torrent_file).info_hash
            save_torrent_file(self._torrent_store, info_hash, torrent_file)
        except Exception as error:
            logger.warning(
                "⚠️ TorBox: a .torrent fájl másolatát nem sikerült elmenteni (%s).",
                error,
            )

    async def request_download(self, torrent_id: int, file_id: int) -> str:
        """Közvetlen (CDN) letöltési link egy kész torrent egy fájljához."""
        async with self._client() as client:
            response = await client.get(
                "/v1/api/torrents/requestdl",
                params={
                    "token": self._api_key,
                    "torrent_id": torrent_id,
                    "file_id": file_id,
                    "redirect": "false",
                },
            )
        data = self._unwrap(response)
        if not isinstance(data, str) or not data.startswith("http"):
            raise TorboxApiError("A TorBox nem adott letöltési linket.")
        return data
