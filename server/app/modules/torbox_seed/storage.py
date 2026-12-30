"""Állapot- és jelentésfájlok (JSON) a data/system mappában."""

import datetime
import json
import re
from pathlib import Path
from typing import Any

from app.modules.torbox_seed.alerts import AlertRecord
from app.modules.torbox_seed.logic import StateEntry, parse_datetime
from app.modules.torbox_seed.stuck import StuckEntry

STATE_FILE_NAME = "torbox_seed_state.json"
STATUS_FILE_NAME = "torbox_seed_status.json"
ALERTS_FILE_NAME = "torbox_seed_alerts.json"
STUCK_FILE_NAME = "torbox_seed_stuck.json"
TORRENT_STORE_DIR_NAME = "torbox_torrents"

_HASH_RE = re.compile(r"^[0-9a-f]{40}$")


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return None


def load_state(path: Path) -> dict[int, StateEntry]:
    raw = _read_json(path)
    if not isinstance(raw, dict):
        return {}

    state: dict[int, StateEntry] = {}
    for key, value in raw.items():
        at = parse_datetime(value.get("at")) if isinstance(value, dict) else None
        reason = value.get("reason") if isinstance(value, dict) else None
        if at is None or not isinstance(reason, str):
            continue
        try:
            state[int(key)] = StateEntry(reason=reason, at=at)
        except ValueError:
            continue
    return state


def save_state(path: Path, state: dict[int, StateEntry]) -> None:
    data = {
        str(torrent_id): {"reason": entry.reason, "at": entry.at.isoformat()}
        for torrent_id, entry in state.items()
    }
    _write_json(path, data)


def load_alert_records(path: Path) -> dict[str, AlertRecord]:
    raw = _read_json(path)
    if not isinstance(raw, dict):
        return {}

    records: dict[str, AlertRecord] = {}
    for key, value in raw.items():
        if not isinstance(value, dict):
            continue
        first_seen = parse_datetime(value.get("first_seen"))
        if first_seen is None:
            continue
        records[str(key)] = AlertRecord(
            first_seen=first_seen,
            last_sent=parse_datetime(value.get("last_sent")),
        )
    return records


def save_alert_records(path: Path, records: dict[str, AlertRecord]) -> None:
    data = {
        key: {
            "first_seen": record.first_seen.isoformat(),
            "last_sent": record.last_sent.isoformat() if record.last_sent else None,
        }
        for key, record in records.items()
    }
    _write_json(path, data)


def load_stuck(path: Path) -> dict[str, StuckEntry]:
    raw = _read_json(path)
    if not isinstance(raw, dict):
        return {}

    entries: dict[str, StuckEntry] = {}
    for key, value in raw.items():
        if not isinstance(value, dict):
            continue
        last_action = parse_datetime(value.get("last_action"))
        attempts = value.get("attempts")
        if last_action is None or not isinstance(attempts, int):
            continue
        entries[str(key).lower()] = StuckEntry(
            name=str(value.get("name") or ""),
            attempts=attempts,
            last_action=last_action,
            pending_readd=bool(value.get("pending_readd")),
        )
    return entries


def save_stuck(path: Path, entries: dict[str, StuckEntry]) -> None:
    data = {
        info_hash: {
            "name": entry.name,
            "attempts": entry.attempts,
            "last_action": entry.last_action.isoformat(),
            "pending_readd": entry.pending_readd,
        }
        for info_hash, entry in entries.items()
    }
    _write_json(path, data)


# ------------------------------------------------------------ .torrent tár
# A TorBoxra feltöltött .torrent fájlok másolata, hogy egy beragadt letöltést
# ugyanazzal a fájllal (a privát tracker passkeyjével) újra fel lehessen venni.


def torrent_store_dir() -> Path:
    from app.config import config

    return config.system_dir / TORRENT_STORE_DIR_NAME


def _torrent_path(directory: Path, info_hash: str) -> Path | None:
    info_hash = info_hash.strip().lower()
    if not _HASH_RE.match(info_hash):
        return None
    return directory / f"{info_hash}.torrent"


def save_torrent_file(directory: Path, info_hash: str, data: bytes) -> bool:
    path = _torrent_path(directory, info_hash)
    if path is None or not data:
        return False
    directory.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(data)
    tmp.replace(path)
    return True


def load_torrent_file(directory: Path, info_hash: str) -> bytes | None:
    path = _torrent_path(directory, info_hash)
    if path is None:
        return None
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def prune_torrent_files(
    directory: Path,
    keep: set[str],
    now: datetime.datetime,
    max_age: datetime.timedelta,
) -> int:
    """Törli a régi, már a TorBoxon sem lévő torrentek fájljait."""
    removed = 0
    try:
        paths = list(directory.glob("*.torrent"))
    except OSError:
        return 0
    for path in paths:
        if path.stem in keep:
            continue
        try:
            modified = datetime.datetime.fromtimestamp(
                path.stat().st_mtime, tz=datetime.timezone.utc
            )
            if now - modified >= max_age:
                path.unlink()
                removed += 1
        except OSError:
            continue
    return removed


def save_status(path: Path, status: dict[str, Any]) -> None:
    _write_json(path, status)


def load_status(path: Path) -> dict[str, Any] | None:
    raw = _read_json(path)
    return raw if isinstance(raw, dict) else None


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def utc_now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)
