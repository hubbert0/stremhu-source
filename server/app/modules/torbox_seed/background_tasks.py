import asyncio
import datetime
from dataclasses import replace
from pathlib import Path

from fastapi import HTTPException

from app.common.database import db_session, isolated_db_session
from app.common.logger import logger
from app.config import config
from app.modules.indexer_definitions.dependencies import (
    get_indexer_definitions_service,
)
from app.modules.torbox_seed.alerts import (
    due_alerts,
    mark_sent,
    notifiable_alerts,
    send_ntfy,
)
from app.modules.torbox_seed.client import TorboxClient
from app.modules.torbox_seed.config import TorboxSeedSettings, get_torbox_seed_settings
from app.modules.torbox_seed.logic import (
    Alert,
    HnrList,
    PlannerSettings,
    StateEntry,
    TorboxTorrent,
    TrackerTorrentRef,
    plan_actions,
    prune_state,
)
from app.modules.torbox_seed.report import REASON_LABELS, build_status
from app.modules.torbox_seed.storage import (
    ALERTS_FILE_NAME,
    STATE_FILE_NAME,
    STATUS_FILE_NAME,
    STUCK_FILE_NAME,
    load_alert_records,
    load_state,
    load_stuck,
    load_torrent_file,
    prune_torrent_files,
    save_alert_records,
    save_state,
    save_status,
    save_stuck,
    save_torrent_file,
    torrent_store_dir,
    utc_now,
)
from app.modules.torbox_seed.stuck import (
    ACTION_REANNOUNCE,
    StuckSettings,
    after_action,
    plan_stuck,
)
from app.modules.torrent_files.models import TorrentFileModel
from app.modules.torrent_files.repository import TorrentFilesRepository
from app.modules.torrent_files.schemas import TorrentFileIdentifier
from app.modules.torrent_source_provider.dependencies import (
    create_torrent_source_provider_service,
)

# indexer_id -> (lekérés ideje, {nem teljesített torrent-azonosító: hátralévő idő})
_HnrEntries = dict[str, datetime.timedelta | None]
_hnr_cache: dict[str, tuple[datetime.datetime, _HnrEntries]] = {}

# (indexer_id, torrent_id) -> mikor derült ki, hogy a tracker oldalán nincs ilyen
# torrent (törölték). Ezeket egy napig nem próbáljuk újra azonosítani.
_absent_ids: dict[tuple[str, str], datetime.datetime] = {}
_ABSENT_TTL = datetime.timedelta(hours=24)

# Ha egy általunk leállított torrent ennyi idő után is helyet foglal, szólunk.
_STOP_GRACE = datetime.timedelta(minutes=15)

_RefMaps = tuple[dict[str, TrackerTorrentRef], dict[str, TrackerTorrentRef]]

# A .torrent-tárból ennyi idő után törlődik, ami már nincs a TorBoxon.
_TORRENT_STORE_MAX_AGE = datetime.timedelta(days=3)


def _normalize_name(name: str) -> str:
    return name.strip().lower()


def _find_refs(info_hashes: set[str]) -> dict[str, TrackerTorrentRef]:
    """A TorBox-hashekhez megkeresi a tracker-azonosítókat, és frissíti a
    használati időt, hogy a gyorsítótár-takarítás ne törölje őket, amíg a
    torrent a TorBoxon van."""
    refs: dict[str, TrackerTorrentRef] = {}

    with isolated_db_session() as db:
        repository = TorrentFilesRepository(db)
        for info_hash in info_hashes:
            torrent_file = repository.find_by_info_hash(info_hash)
            if torrent_file is None:
                continue
            refs[info_hash] = TrackerTorrentRef(
                indexer_id=torrent_file.indexer_id,
                torrent_id=torrent_file.torrent_id,
            )

        if refs:
            repository.touch(
                [
                    TorrentFileIdentifier(
                        indexer_id=ref.indexer_id,
                        torrent_id=ref.torrent_id,
                    )
                    for ref in refs.values()
                ]
            )

    return refs


async def _fetch_hnr_entries(
    indexer_ids: tuple[str, ...],
    now: datetime.datetime,
    cache_ttl: datetime.timedelta,
) -> dict[str, _HnrEntries]:
    """Lekéri a trackerek Hit'n'Run „nem teljesített” listáit (gyorsítótárral),
    a hátralévő seedidővel együtt, ha az oldal mutatja.
    Ha egy tracker listája nem érhető el, az kimarad: ott nem nyúlunk semmihez."""
    definitions_service = get_indexer_definitions_service()
    result: dict[str, _HnrEntries] = {}

    for indexer_id in indexer_ids:
        cached = _hnr_cache.get(indexer_id)
        if cached and now - cached[0] < cache_ttl:
            result[indexer_id] = cached[1]
            continue
        try:
            definition = definitions_service.get_by_id(indexer_id)
            entries = {
                str(torrent_id): remaining
                for torrent_id, remaining in (
                    await definition.find_hit_and_run_entries()
                ).items()
            }
            _hnr_cache[indexer_id] = (now, entries)
            result[indexer_id] = entries
        except Exception:
            logger.warning(
                "⚠️ TorBox: a(z) %s Hit'n'Run listája nem érhető el, "
                "az ehhez tartozó és az ismeretlen torrentekhez most nem nyúlok.",
                indexer_id,
            )

    return result


def _add_to_maps(
    maps: _RefMaps, torrent_file: TorrentFileModel, ref: TrackerTorrentRef
) -> None:
    by_hash, by_name = maps
    by_hash[torrent_file.info_hash.lower()] = ref
    try:
        by_name[_normalize_name(torrent_file.info.name)] = ref
    except Exception:
        pass


def _lookup_known(indexer_id: str, ids: set[str]) -> tuple[_RefMaps, list[str]]:
    """A Hit'n'Run-lista azon elemei, amelyek .torrent fájlja már megvan."""
    maps: _RefMaps = ({}, {})
    missing: list[str] = []
    found: list[TorrentFileIdentifier] = []

    with isolated_db_session() as db:
        repository = TorrentFilesRepository(db)
        for torrent_id in sorted(ids):
            torrent_file = repository.find_by_id(indexer_id, torrent_id)
            if torrent_file is None:
                missing.append(torrent_id)
                continue
            _add_to_maps(maps, torrent_file, TrackerTorrentRef(indexer_id, torrent_id))
            found.append(
                TorrentFileIdentifier(indexer_id=indexer_id, torrent_id=torrent_id)
            )
        if found:
            repository.touch(found)

    return maps, missing


async def _resolve_hnr_ids(
    indexer_id: str,
    ids: set[str],
    limit: int,
    now: datetime.datetime,
) -> tuple[_RefMaps, int]:
    """A Hit'n'Run-lista elemeihez kikeresi a torrent hash-ét és nevét.

    Ami még nincs meg, annak a .torrent fájlját letölti (ellenőrzésenként
    legfeljebb `limit` darabot). Visszaadja a talált hozzárendeléseket, és hogy
    hány elemet nem sikerült még azonosítani."""
    maps, missing = await asyncio.to_thread(_lookup_known, indexer_id, ids)

    for key, at in list(_absent_ids.items()):
        if now - at >= _ABSENT_TTL:
            _absent_ids.pop(key, None)
    missing = [
        torrent_id
        for torrent_id in missing
        if (indexer_id, torrent_id) not in _absent_ids
    ]

    unresolved = 0
    if missing:
        with db_session() as db:
            provider = create_torrent_source_provider_service(db)
            for index, torrent_id in enumerate(missing):
                if index >= limit:
                    unresolved += len(missing) - index
                    break
                try:
                    source = await provider.find_one_by_indexer(indexer_id, torrent_id)
                except HTTPException as error:
                    if error.status_code == 404:
                        _absent_ids[(indexer_id, torrent_id)] = now
                    else:
                        unresolved += 1
                    continue
                except Exception:
                    logger.warning(
                        "⚠️ TorBox: a(z) %s #%s torrentet nem sikerült azonosítani.",
                        indexer_id,
                        torrent_id,
                    )
                    unresolved += 1
                    continue
                if source is None:
                    _absent_ids[(indexer_id, torrent_id)] = now
                    continue
                _add_to_maps(
                    maps, source.torrent_file, TrackerTorrentRef(indexer_id, torrent_id)
                )

    return maps, unresolved


def _match_refs(
    torrents: list[TorboxTorrent],
    refs: dict[str, TrackerTorrentRef],
    maps: _RefMaps,
) -> None:
    by_hash, by_name = maps
    for torrent in torrents:
        if torrent.hash in refs:
            continue
        ref = by_hash.get(torrent.hash) or by_name.get(_normalize_name(torrent.name))
        if ref is not None:
            refs[torrent.hash] = ref


def _stuck_path() -> Path:
    return config.system_dir / STUCK_FILE_NAME


def _stored_torrent_bytes(info_hash: str) -> bytes | None:
    with isolated_db_session() as db:
        torrent_file = TorrentFilesRepository(db).find_by_info_hash(info_hash)
        return bytes(torrent_file.torrent_bytes) if torrent_file else None


async def _torrent_bytes(
    torrent: TorboxTorrent, ref: TrackerTorrentRef | None, store: Path
) -> bytes | None:
    """A torrent .torrent fájlja: a saját tárból, a StremHU adatbázisából, vagy
    (ha tudjuk, melyik tracker melyik torrentje) újra letöltve a trackerről."""
    data = load_torrent_file(store, torrent.hash)
    if data:
        return data
    data = await asyncio.to_thread(_stored_torrent_bytes, torrent.hash)
    if not data and ref is not None:
        try:
            definition = get_indexer_definitions_service().get_by_id(ref.indexer_id)
            found = await definition.find_torrent_by_id(ref.torrent_id)
            if found is not None:
                data = await definition.download_torrent(found.download_url)
        except Exception as error:
            logger.warning(
                "⚠️ TorBox: a .torrent fájlt nem sikerült letölteni (%s #%s): %s",
                ref.indexer_id,
                ref.torrent_id,
                error,
            )
    if data:
        save_torrent_file(store, torrent.hash, data)
    return data or None


async def _rescue_stuck(
    client: TorboxClient,
    torrents: list[TorboxTorrent],
    refs: dict[str, TrackerTorrentRef],
    settings: TorboxSeedSettings,
    now: datetime.datetime,
    dry_run: bool,
) -> tuple[list[Alert], list[str]]:
    """Beragadt (0%-on álló) privát letöltések újrabejelentése, majd törlése és
    újrafelvétele. Visszaadja a figyelmeztetéseket és a jelentés sorait."""
    if not settings.stuck_restart:
        return [], []

    path = _stuck_path()
    store = torrent_store_dir()
    max_attempts = settings.stuck_max_attempts
    plan = plan_stuck(
        torrents,
        load_stuck(path),
        now,
        StuckSettings(
            wait=datetime.timedelta(minutes=settings.stuck_minutes),
            max_attempts=max_attempts,
        ),
    )
    entries = dict(plan.entries)
    messages: list[str] = []

    def note(message: str) -> None:
        messages.append(message)
        logger.info("🔁 TorBox: %s", message)

    # Korábban töröltük, de az újrafelvétel nem sikerült: most újra próbáljuk.
    for info_hash, entry in plan.readd_missing.items():
        data = load_torrent_file(store, info_hash)
        if data is None:
            entries.pop(info_hash, None)
            note(f"Nem tudom újra felvenni (nincs meg a .torrent fájl): {entry.name}")
            continue
        if dry_run:
            continue
        try:
            await client.create_torrent(
                torrent_file=data, filename=f"{info_hash}.torrent"
            )
            entries[info_hash] = replace(entry, pending_readd=False)
            note(f"Újra felvéve a TorBoxra: {entry.name}")
        except Exception as error:
            note(f"Az újrafelvétel most sem sikerült: {entry.name} ({error})")

    for torrent, action in plan.actions:
        entry = entries.get(torrent.hash)
        attempt = (entry.attempts if entry is not None else 0) + 1
        label = f"{torrent.name} ({attempt}/{max_attempts}. próba)"
        if dry_run:
            logger.info(
                "🧪 TorBox (próbaüzem) – beragadt letöltés, ezt tenném (%s): %s",
                action,
                label,
            )
            continue

        data = None
        if action != ACTION_REANNOUNCE:
            data = await _torrent_bytes(torrent, refs.get(torrent.hash), store)

        if data is None:
            # Első próba, vagy nincs meg a .torrent fájl: újrabejelentés.
            try:
                await client.reannounce(torrent.id)
                note(f"0%-on állt, újra bejelentkeztettem a trackernél: {label}")
            except Exception as error:
                note(f"Az újrabejelentés nem sikerült: {label} ({error})")
            entries[torrent.hash] = after_action(entry, torrent.name, now)
            continue

        try:
            await client.delete_torrent(torrent.id)
        except Exception as error:
            note(f"A beragadt letöltést nem sikerült törölni: {label} ({error})")
            entries[torrent.hash] = after_action(entry, torrent.name, now)
            continue
        try:
            await client.create_torrent(
                torrent_file=data, filename=f"{torrent.hash}.torrent"
            )
            entries[torrent.hash] = after_action(entry, torrent.name, now)
            note(f"0%-on állt, töröltem és újra felvettem: {label}")
        except Exception as error:
            entries[torrent.hash] = after_action(
                entry, torrent.name, now, pending_readd=True
            )
            note(
                "Töröltem, de az újrafelvétel nem sikerült, a következő körben "
                f"újra próbálom: {label} ({error})"
            )

    if not dry_run:
        save_stuck(path, entries)
    prune_torrent_files(
        store,
        {torrent.hash for torrent in torrents} | set(entries),
        now,
        _TORRENT_STORE_MAX_AGE,
    )
    return plan.alerts, messages


def _planner_settings(settings: TorboxSeedSettings) -> PlannerSettings:
    return PlannerSettings(
        slot_limit=settings.slot_limit,
        min_free_slots=settings.min_free_slots,
        min_seed=datetime.timedelta(hours=settings.min_seed_hours),
        seed_trackers=settings.seed_tracker_list,
        emergency_stop=settings.emergency_stop,
    )


async def run_torbox_seed_cleanup() -> None:
    settings = get_torbox_seed_settings()
    if not settings.enabled or settings.api_key is None:
        return

    state_path = config.system_dir / STATE_FILE_NAME
    status_path = config.system_dir / STATUS_FILE_NAME
    alerts_path = config.system_dir / ALERTS_FILE_NAME
    planner_settings = _planner_settings(settings)
    dry_run = settings.cleanup_dry_run

    try:
        now = utc_now()
        client = TorboxClient(settings.api_key, torrent_store=torrent_store_dir())
        torrents = await client.list_torrents()

        hashes = {torrent.hash for torrent in torrents if torrent.hash}
        refs = await asyncio.to_thread(_find_refs, hashes)

        hnr_entries = await _fetch_hnr_entries(
            planner_settings.seed_trackers,
            now,
            datetime.timedelta(minutes=settings.hnr_cache_minutes),
        )
        hnr_lists: dict[str, HnrList] = {}
        for indexer_id, entries in hnr_entries.items():
            ids = set(entries)
            maps, unresolved = await _resolve_hnr_ids(
                indexer_id, ids, settings.hnr_resolve_limit, now
            )
            _match_refs(torrents, refs, maps)
            hnr_lists[indexer_id] = HnrList(
                pending_ids=frozenset(ids),
                complete=unresolved == 0,
                remaining={
                    torrent_id: remaining
                    for torrent_id, remaining in entries.items()
                    if remaining is not None
                },
            )
            if unresolved:
                logger.info(
                    "ℹ️ TorBox: a(z) %s Hit'n'Run-listájából még %d torrent "
                    "azonosítatlan; az ismeretlen torrentekhez addig nem nyúlok.",
                    indexer_id,
                    unresolved,
                )

        state = prune_state(load_state(state_path), torrents)
        plan = plan_actions(
            torrents=torrents,
            refs_by_hash=refs,
            hnr_lists=hnr_lists,
            state=state,
            now=now,
            settings=planner_settings,
        )

        warnings: list[str] = []
        stopped_now: set[int] = set()
        for torrent, reason in plan.stop:
            label = f"{torrent.name} – {REASON_LABELS[reason]}"
            if dry_run:
                logger.info(
                    "🧪 TorBox (próbaüzem) – leállítanám a seedelést: %s", label
                )
                continue
            try:
                await client.stop_seeding(torrent.id)
                stopped_now.add(torrent.id)
                if torrent.id not in state:
                    state[torrent.id] = StateEntry(reason=reason, at=now)
                logger.info("⏹️ TorBox: seedelés leállítva: %s", label)
            except Exception as error:
                logger.warning(
                    "❌ TorBox: nem sikerült leállítani: %s (%s)", label, error
                )
                warnings.append(
                    f"Nem sikerült leállítani a seedelést: {torrent.name} ({error})"
                )

        for status in plan.statuses:
            entry = status.entry
            if (
                entry is not None
                and status.occupies_slot
                and now - entry.at >= _STOP_GRACE
                and status.torrent.id in stopped_now
            ):
                warnings.append(
                    "A TorBox a leállított torrentet még mindig aktívnak jelzi "
                    f"(foglalja a helyet): {status.torrent.name}"
                )

        if not dry_run:
            save_state(state_path, state)

        # A vészleállításról csak akkor szólunk, ha tényleg megtörtént.
        alerts = notifiable_alerts(plan, stopped_now)

        rescues: list[str] = []
        try:
            stuck_alerts, rescues = await _rescue_stuck(
                client, torrents, refs, settings, now, dry_run
            )
            alerts += stuck_alerts
        except Exception:
            logger.exception("‼️ Hiba a beragadt TorBox-letöltések mentésekor.")

        records = load_alert_records(alerts_path)
        due, records = due_alerts(
            alerts,
            records,
            now,
            datetime.timedelta(hours=settings.alert_repeat_hours),
        )
        topic = (settings.ntfy_topic or "").strip()
        if due and topic:
            if await send_ntfy(settings.ntfy_url, topic, due):
                records = mark_sent(records, due, now)
                logger.info(
                    "📣 TorBox: értesítés elküldve (%d figyelmeztetés).", len(due)
                )
        save_alert_records(alerts_path, records)

        for alert in alerts:
            logger.warning("⚠️ TorBox: %s", alert.message)
        for warning in warnings:
            logger.warning("⚠️ TorBox: %s", warning)

        save_status(
            status_path,
            build_status(
                plan,
                state,
                planner_settings,
                now,
                dry_run,
                [alert.message for alert in alerts] + warnings,
                rescues,
            ),
        )

        logger.info(
            "✅ TorBox-ellenőrzés: %d torrent, %d foglalt hely → %d szabad%s; "
            "seed leállítva: %d.",
            len(torrents),
            plan.occupied_before,
            plan.free_after,
            " (próbaüzem)" if dry_run else "",
            len(plan.stop),
        )
    except Exception:
        logger.exception("‼️ Hiba történt a TorBox-seedkezelés során.")
