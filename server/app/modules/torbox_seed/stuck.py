"""Beragadt letöltések mentése – döntési logika, mellékhatás nélkül.

A TorBox néha egy privát (pl. nCore) torrentet nem indít el: 0%-on áll
(„CheckingResumeData”, vagy „Downloading” 0 seederrel), és a trackernél sem
jelentkezik be, pedig a torrentnek vannak seederei. Kézzel ilyenkor az segít,
ha töröljük és ugyanazzal a .torrent fájllal újra felvesszük.

Lépések torrentenként (a hash alapján követve, mert újrafelvételkor a TorBox
új azonosítót ad):
  1. Ha `wait` ideje 0%-on áll: újrabejelentés a trackernél (reannounce).
  2. Ha utána is `wait` ideig 0%-on áll: törlés és újrafelvétel.
  3. Legfeljebb `max_attempts` próba; utána értesítés, és nem nyúlunk hozzá.

Nem nyúlunk a sorban álló (szabad helyre váró), szüneteltetett, kész vagy
seedelő torrentekhez, és a nem privát torrentekhez sem (ott az újrafelvétel
nem segít, ha nincs seeder).
"""

import datetime
from dataclasses import dataclass, field, replace

from app.modules.torbox_seed.logic import Alert, TorboxTorrent, normalized_state

ACTION_REANNOUNCE = "reannounce"
ACTION_READD = "readd"

ALERT_STUCK = "stuck"

# Ezekben az állapotokban a 0% nem beragadást jelent.
_SKIP_PREFIXES = (
    "queued",
    "paused",
    "stopped",
    "expired",
    "cached",
    "completed",
    "uploading",
    "seeding",
)


@dataclass(frozen=True)
class StuckEntry:
    """Egy beragadt torrent mentési előzménye (hash szerint)."""

    name: str
    attempts: int
    last_action: datetime.datetime
    # Töröltük, de az újrafelvétel nem sikerült: a következő körben újra próbáljuk.
    pending_readd: bool = False


@dataclass(frozen=True)
class StuckSettings:
    wait: datetime.timedelta
    max_attempts: int


@dataclass
class StuckPlan:
    actions: list[tuple[TorboxTorrent, str]] = field(default_factory=list)
    # Hash → bejegyzés: töröltük, de még nincs újra a TorBoxon.
    readd_missing: dict[str, StuckEntry] = field(default_factory=dict)
    alerts: list[Alert] = field(default_factory=list)
    # A megtartott bejegyzések (ami elindult vagy eltűnt, kikerül).
    entries: dict[str, StuckEntry] = field(default_factory=dict)


def is_stuck_candidate(torrent: TorboxTorrent) -> bool:
    return (
        torrent.private
        and bool(torrent.hash)
        and not torrent.download_finished
        and torrent.progress <= 0
        and not normalized_state(torrent).startswith(_SKIP_PREFIXES)
    )


def next_action(attempts: int) -> str:
    return ACTION_REANNOUNCE if attempts == 0 else ACTION_READD


def plan_stuck(
    torrents: list[TorboxTorrent],
    entries: dict[str, StuckEntry],
    now: datetime.datetime,
    settings: StuckSettings,
) -> StuckPlan:
    plan = StuckPlan()
    on_torbox = {torrent.hash for torrent in torrents if torrent.hash}

    for info_hash, entry in entries.items():
        if info_hash not in on_torbox and entry.pending_readd:
            plan.entries[info_hash] = entry
            plan.readd_missing[info_hash] = entry

    for torrent in torrents:
        if not is_stuck_candidate(torrent):
            continue  # elindult / kész / sorban áll: az előzménye kikerül
        entry = entries.get(torrent.hash)
        if entry is not None:
            entry = replace(entry, pending_readd=False)
            plan.entries[torrent.hash] = entry

        if torrent.created_at is None:
            continue
        waited = now - torrent.created_at
        if entry is not None:
            waited = min(waited, now - entry.last_action)
        if waited < settings.wait:
            continue

        attempts = entry.attempts if entry is not None else 0
        if attempts >= settings.max_attempts:
            plan.alerts.append(
                Alert(
                    key=f"{ALERT_STUCK}:{torrent.hash}",
                    kind=ALERT_STUCK,
                    message=(
                        f"{attempts}× újraindítottam, de a TorBox így sem tölti "
                        f"(0%, állapot: {torrent.download_state or '?'}): "
                        f"{torrent.name}"
                    ),
                    torrent_id=torrent.id,
                )
            )
            continue

        plan.actions.append((torrent, next_action(attempts)))

    return plan


def after_action(
    entry: StuckEntry | None,
    torrent_name: str,
    now: datetime.datetime,
    *,
    pending_readd: bool = False,
) -> StuckEntry:
    """Az előzmény egy elvégzett (vagy félbemaradt) próba után."""
    attempts = entry.attempts if entry is not None else 0
    return StuckEntry(
        name=torrent_name,
        attempts=attempts + 1,
        last_action=now,
        pending_readd=pending_readd,
    )
