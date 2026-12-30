import asyncio
import datetime

from app.modules.torbox_seed import background_tasks
from app.modules.torbox_seed.config import TorboxSeedSettings
from app.modules.torbox_seed.logic import TorboxTorrent, parse_torbox_torrent
from app.modules.torbox_seed.storage import (
    load_stuck,
    load_torrent_file,
    prune_torrent_files,
    save_stuck,
    save_torrent_file,
)
from app.modules.torbox_seed.stuck import (
    ACTION_READD,
    ACTION_REANNOUNCE,
    ALERT_STUCK,
    StuckEntry,
    StuckSettings,
    after_action,
    is_stuck_candidate,
    plan_stuck,
)

NOW = datetime.datetime(2026, 12, 30, 22, 0, tzinfo=datetime.timezone.utc)
SETTINGS = StuckSettings(wait=datetime.timedelta(minutes=15), max_attempts=3)
HASH = "a" * 40


def torrent(
    *,
    id: int = 1,
    hash: str = HASH,
    private: bool = True,
    progress: float = 0.0,
    state: str = "downloading",
    finished: bool = False,
    minutes_ago: float = 30,
) -> TorboxTorrent:
    return TorboxTorrent(
        id=id,
        hash=hash,
        name=f"Film {id}",
        private=private,
        active=True,
        download_finished=finished,
        download_state=state,
        created_at=NOW - datetime.timedelta(minutes=minutes_ago),
        progress=progress,
    )


def test_parse_reads_progress_seeds_and_peers():
    parsed = parse_torbox_torrent(
        {"id": 5, "progress": 0.25, "seeds": "3", "peers": None}
    )
    assert parsed.progress == 0.25
    assert parsed.seeds == 3
    assert parsed.peers == 0


def test_candidates():
    assert is_stuck_candidate(torrent())
    assert is_stuck_candidate(torrent(state="checkingResumeData"))
    assert not is_stuck_candidate(torrent(private=False))
    assert not is_stuck_candidate(torrent(progress=0.01))
    assert not is_stuck_candidate(torrent(finished=True))
    assert not is_stuck_candidate(torrent(state="queuedDL"))
    assert not is_stuck_candidate(torrent(state="paused"))


def test_young_torrent_is_left_alone():
    plan = plan_stuck([torrent(minutes_ago=10)], {}, NOW, SETTINGS)
    assert plan.actions == []


def test_first_attempt_is_reannounce_then_readd():
    t = torrent()
    plan = plan_stuck([t], {}, NOW, SETTINGS)
    assert plan.actions == [(t, ACTION_REANNOUNCE)]

    entry = after_action(None, t.name, NOW - datetime.timedelta(minutes=20))
    plan = plan_stuck([t], {HASH: entry}, NOW, SETTINGS)
    assert plan.actions == [(t, ACTION_READD)]


def test_waits_after_last_action():
    t = torrent()
    entry = after_action(None, t.name, NOW - datetime.timedelta(minutes=5))
    plan = plan_stuck([t], {HASH: entry}, NOW, SETTINGS)
    assert plan.actions == []
    assert plan.entries[HASH].attempts == 1


def test_readded_torrent_waits_from_its_new_creation():
    t = torrent(minutes_ago=5)
    entry = StuckEntry("Film 1", 2, NOW - datetime.timedelta(hours=1))
    plan = plan_stuck([t], {HASH: entry}, NOW, SETTINGS)
    assert plan.actions == []


def test_alert_after_max_attempts():
    t = torrent()
    entry = StuckEntry("Film 1", 3, NOW - datetime.timedelta(minutes=20))
    plan = plan_stuck([t], {HASH: entry}, NOW, SETTINGS)
    assert plan.actions == []
    assert [alert.kind for alert in plan.alerts] == [ALERT_STUCK]


def test_started_or_gone_torrent_is_forgotten():
    entry = StuckEntry("Film 1", 1, NOW - datetime.timedelta(minutes=20))
    plan = plan_stuck([torrent(progress=0.3)], {HASH: entry}, NOW, SETTINGS)
    assert plan.entries == {}
    plan = plan_stuck([], {HASH: entry}, NOW, SETTINGS)
    assert plan.entries == {}


def test_failed_readd_is_retried():
    entry = StuckEntry("Film 1", 2, NOW, pending_readd=True)
    plan = plan_stuck([], {HASH: entry}, NOW, SETTINGS)
    assert plan.readd_missing == {HASH: entry}


def test_storage_roundtrip(tmp_path):
    entries = {HASH: StuckEntry("Film 1", 2, NOW, pending_readd=True)}
    save_stuck(tmp_path / "stuck.json", entries)
    assert load_stuck(tmp_path / "stuck.json") == entries

    store = tmp_path / "store"
    assert save_torrent_file(store, HASH.upper(), b"d4:infoe")
    assert load_torrent_file(store, HASH) == b"d4:infoe"
    assert not save_torrent_file(store, "../rossz", b"x")
    assert load_torrent_file(store, "b" * 40) is None

    removed = prune_torrent_files(
        store, set(), NOW + datetime.timedelta(days=30), datetime.timedelta(days=3)
    )
    assert removed == 1


class FakeClient:
    def __init__(self, fail_create: bool = False):
        self.calls: list[tuple[str, object]] = []
        self.fail_create = fail_create

    async def reannounce(self, torrent_id: int) -> None:
        self.calls.append(("reannounce", torrent_id))

    async def delete_torrent(self, torrent_id: int) -> None:
        self.calls.append(("delete", torrent_id))

    async def create_torrent(self, *, torrent_file: bytes, filename: str):
        self.calls.append(("create", torrent_file))
        if self.fail_create:
            raise RuntimeError("TorBox-hiba")
        return {}, ""


def _run_rescue(monkeypatch, tmp_path, torrents, client, entries=None):
    store = tmp_path / "store"
    stuck_path = tmp_path / "stuck.json"
    monkeypatch.setattr(background_tasks, "_stuck_path", lambda: stuck_path)
    monkeypatch.setattr(background_tasks, "torrent_store_dir", lambda: store)
    monkeypatch.setattr(background_tasks, "_stored_torrent_bytes", lambda _: None)
    if entries:
        save_stuck(stuck_path, entries)
    save_torrent_file(store, HASH, b"torrent-bytes")
    settings = TorboxSeedSettings(api_key="x")
    alerts, messages = asyncio.run(
        background_tasks._rescue_stuck(client, torrents, {}, settings, NOW, False)
    )
    return alerts, messages, load_stuck(stuck_path)


def test_rescue_reannounces_first(monkeypatch, tmp_path):
    client = FakeClient()
    _, messages, entries = _run_rescue(monkeypatch, tmp_path, [torrent()], client)
    assert client.calls == [("reannounce", 1)]
    assert entries[HASH].attempts == 1
    assert messages


def test_rescue_deletes_and_readds(monkeypatch, tmp_path):
    client = FakeClient()
    earlier = {HASH: StuckEntry("Film 1", 1, NOW - datetime.timedelta(minutes=20))}
    _, _, entries = _run_rescue(monkeypatch, tmp_path, [torrent()], client, earlier)
    assert client.calls == [("delete", 1), ("create", b"torrent-bytes")]
    assert entries[HASH].attempts == 2
    assert not entries[HASH].pending_readd


def test_rescue_remembers_failed_readd(monkeypatch, tmp_path):
    client = FakeClient(fail_create=True)
    earlier = {HASH: StuckEntry("Film 1", 1, NOW - datetime.timedelta(minutes=20))}
    _, _, entries = _run_rescue(monkeypatch, tmp_path, [torrent()], client, earlier)
    assert entries[HASH].pending_readd
