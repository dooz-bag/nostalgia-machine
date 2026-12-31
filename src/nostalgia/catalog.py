"""The media catalog (SQLite).

Everything the scheduler needs to know about the library lives here, and nothing
else does. The catalog is *derived* state: deleting ``data/catalog.sqlite`` and
re-running ``scan`` rebuilds it exactly, apart from the human confirmations in
``asset_tags``, which are therefore kept in their own table and preserved across
rescans.
"""

from __future__ import annotations

import json
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Iterator, Sequence

import re

from .assets import Asset, flag_from_row
from .naming import is_media_name, parse_episode, season_from_dir
from .probe import (
    MediaInfo,
    ProbeError,
    find_ffprobe,
    probe,
    sidecar_duration_ms,
    write_sidecar,
)
from .rotation import EpisodeRef
from .sidecars import (
    RESERVED_BUMP_FOLDERS,
    SIDECAR_SUFFIX,
    SidecarError,
    subject_from_folder,
)
from .sidecars import read as read_tags


class _DirIndex:
    """Which files exist, answered by listing each directory once.

    ``assets()`` used to ask ``Path.is_file()`` twice per row -- once for the
    sidecar, once for the conformed copy. On a bind-mounted media tree each of
    those is a ``stat`` that costs about a millisecond, so the commercials page
    spent 2.2s of its 2.4s in 2196 of them.

    The rows span only a handful of directories (14 for the ad library, one for
    the conformed copies), so listing each directory once with ``scandir`` answers
    every question for the price of a few reads. A directory that cannot be listed
    is treated as empty, which is the same answer ``is_file()`` would have given.
    """

    def __init__(self) -> None:
        self._names: dict[str, frozenset[str]] = {}

    def has(self, path: Path) -> bool:
        directory = str(path.parent)
        names = self._names.get(directory)
        if names is None:
            try:
                with os.scandir(directory) as entries:
                    names = frozenset(entry.name for entry in entries)
            except OSError:
                names = frozenset()
            self._names[directory] = names
        return path.name in names


def _conformed_playback(row, index: _DirIndex | None = None) -> tuple[str | None, int]:
    """``(path, duration_ms)`` of what actually airs for this row.

    Falls back to the original unless the conformed copy is recorded *and* still on
    disk, so a deleted ``media/derived/`` degrades to the old behaviour instead of
    pointing the streamer at a file that is not there.
    """
    try:
        conformed = row["conformed_path"]
        length = row["conformed_duration_ms"]
    except (IndexError, KeyError):
        return None, row["duration_ms"]
    if conformed and length:
        exists = index.has(Path(conformed)) if index else Path(conformed).is_file()
        if exists:
            return str(conformed), int(length)
    return None, row["duration_ms"]


def _bug_from_row(row) -> bool | None:
    """Read ``burned_in_mark`` defensively.

    An old catalog that has not been migrated yet has no such column, and reading
    it by name would raise on every query. ``None`` ("not examined") is also the
    correct answer in that case.
    """
    try:
        value = row["burned_in_mark"]
    except (IndexError, KeyError):
        return None
    return None if value is None else bool(value)


def _cache_matches(row, path: Path, stat: os.stat_result, force: bool) -> bool:
    """Whether a previous ffprobe result still describes this exact file."""
    return bool(
        not force
        and row is not None
        and row["probed_by"] == "ffprobe"
        and row["path"] == str(path)
        and row["size_bytes"] == stat.st_size
        and row["mtime_ns"] == stat.st_mtime_ns
    )


def _cached_info(row) -> MediaInfo:
    return MediaInfo(
        duration_ms=row["duration_ms"],
        format_name=row["format_name"],
        video_codec=row["video_codec"],
        width=row["width"],
        height=row["height"],
        audio_codec=row["audio_codec"],
        audio_channels=row["audio_channels"],
        source=row["probed_by"],
    )


def _migrate(connection: sqlite3.Connection) -> None:
    """Bring an existing catalog up to the current schema, in place.

    Refusing to open an old catalog would force a full rescan after every upgrade,
    and a rescan of this library takes minutes. Only additive changes are handled
    here -- anything that would need a rewrite is a reason to bump the version and
    say so instead of guessing.
    """
    columns = {
        row["name"] for row in connection.execute("PRAGMA table_info(media)")
    }
    changed = False
    if "burned_in_mark" not in columns:
        connection.execute("ALTER TABLE media ADD COLUMN burned_in_mark INTEGER")
        # Deliberately left NULL for existing rows: "not examined" must not be
        # confused with "examined and absent", or every episode in a catalog that
        # predates this column would be treated as needing a mark.
        changed = True
    if "disabled" not in columns:
        # DEFAULT 0, not NULL: an existing library has nothing disabled, and a
        # NULL would have to be handled at every read site.
        connection.execute(
            "ALTER TABLE media ADD COLUMN disabled INTEGER NOT NULL DEFAULT 0"
        )
        changed = True
    if "contains_multiple_spots" not in columns:
        # NULL for existing rows: "not examined", so a catalog that predates the
        # check keeps airing everything until `nostalgia scan --detect-spots` runs.
        connection.execute(
            "ALTER TABLE media ADD COLUMN contains_multiple_spots INTEGER"
        )
        changed = True
    for name, ddl in (
        ("conformed_path", "TEXT"),
        ("conformed_duration_ms", "INTEGER"),
        ("conformed_sig", "TEXT"),
    ):
        # NULL for existing rows: nothing has been conformed yet, so the original
        # airs exactly as before until `nostalgia conform` runs.
        if name not in columns:
            connection.execute(f"ALTER TABLE media ADD COLUMN {name} {ddl}")
            changed = True

    # Only write the version when it actually differs. `INSERT OR REPLACE` writes
    # even when the value is unchanged, and this runs on *every* connection -- so
    # it bumped the file's mtime on every open. The web page keys its plan cache on
    # that mtime, so the cache never hit and every request rebuilt the whole day's
    # plan: ~19s per page load instead of instant.
    row = connection.execute(
        "SELECT value FROM meta WHERE key = 'schema_version'"
    ).fetchone()
    if changed or row is None or row["value"] != str(SCHEMA_VERSION):
        connection.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )
        connection.commit()


SCHEMA_VERSION = 4
"""Bumped for ``media.burned_in_mark``, ``disabled``, ``contains_multiple_spots`` and
the ``conformed_*`` trio (a conformed copy that airs *instead of* the original).

An existing catalog is *migrated in place* rather than refused: the new column is
added by ``ALTER TABLE`` and left NULL, which reads as "not examined yet" and
means an un-rescanned library behaves exactly as it did before the column existed.
"""

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS media (
    key        TEXT PRIMARY KEY,
    kind       TEXT NOT NULL,
    path       TEXT NOT NULL,
    folder     TEXT NOT NULL,
    show_id    TEXT,
    season     INTEGER,
    episode    INTEGER,
    title      TEXT NOT NULL DEFAULT '',
    duration_ms INTEGER NOT NULL,
    format_name TEXT,
    video_codec TEXT,
    width      INTEGER,
    height     INTEGER,
    audio_codec TEXT,
    audio_channels INTEGER,
    size_bytes INTEGER,
    mtime_ns   INTEGER,
    probed_by  TEXT NOT NULL DEFAULT 'ffprobe',
    -- 1 when the picture already carries a corner bug of its own. Nullable on
    -- purpose: NULL means "not examined", which is different from "examined and
    -- not present", and only the latter may be marked by the channel.
    burned_in_mark INTEGER,
    -- 1 when the file was marked bad on the web page. Kept in the catalog rather
    -- than in a sidecar because it is a judgement about the print, not about the
    -- media: the file must stay catalogued (and keep its tags and history) while
    -- being excluded from planning.
    disabled INTEGER NOT NULL DEFAULT 0,
    -- 1 when the file holds several commercials back to back. A recorded break
    -- masquerading as one spot is the main reason playback lurches: the pod
    -- arithmetic sees a single 70-second "commercial" and has to cut it.
    contains_multiple_spots INTEGER,
    -- A conformed copy (one picture shape, one loudness, exact frames) that airs
    -- in place of the original. The original row keeps its tags, history and
    -- on/off switch; only what is *played* changes. NULL until `conform` has run.
    conformed_path TEXT,
    conformed_duration_ms INTEGER,
    conformed_sig TEXT
);
CREATE INDEX IF NOT EXISTS media_kind  ON media(kind);
CREATE INDEX IF NOT EXISTS media_show  ON media(show_id, season, episode);

CREATE TABLE IF NOT EXISTS asset_tags (
    key        TEXT PRIMARY KEY,
    subject    TEXT,
    position   TEXT,
    era_from   INTEGER,
    era_to     INTEGER,
    family     TEXT,
    tag_source TEXT NOT NULL DEFAULT 'folder',
    confidence REAL NOT NULL DEFAULT 1.0,
    brand      TEXT,
    confirmed  INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS airings (
    item_id    TEXT PRIMARY KEY,
    asset_key  TEXT NOT NULL,
    kind       TEXT NOT NULL,
    start_ms   INTEGER NOT NULL,
    end_ms     INTEGER NOT NULL,
    day        TEXT NOT NULL,
    slot_index INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS airings_asset ON airings(asset_key, start_ms);
CREATE INDEX IF NOT EXISTS airings_day   ON airings(day);

CREATE TABLE IF NOT EXISTS playback_events (
    channel            TEXT NOT NULL,
    item_id            TEXT NOT NULL,
    asset_key          TEXT NOT NULL,
    kind               TEXT NOT NULL,
    scheduled_start_ms INTEGER NOT NULL,
    first_requested_ms INTEGER NOT NULL,
    last_requested_ms  INTEGER NOT NULL,
    segment_requests   INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (channel, item_id)
);
CREATE INDEX IF NOT EXISTS playback_events_kind_time
    ON playback_events(kind, first_requested_ms);

CREATE TABLE IF NOT EXISTS state (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS scan_issues (
    path   TEXT PRIMARY KEY,
    reason TEXT NOT NULL
);
"""


def _scan_workers() -> int:
    """How many ffprobe processes to run at once.

    Bounded rather than unbounded: a scan of 7,000 files should not spawn 7,000
    processes, and ffprobe is fast enough that CPU count is the useful ceiling.
    ``NOSTALGIA_SCAN_WORKERS`` overrides it for a slow disk or a shared machine.
    """
    override = os.environ.get("NOSTALGIA_SCAN_WORKERS")
    if override and override.isdigit() and int(override) > 0:
        return int(override)
    return max(4, min(16, (os.cpu_count() or 4)))


@dataclass
class ScanReport:
    scanned: int = 0
    probed: int = 0
    from_sidecar: int = 0
    skipped_existing: int = 0
    issues: list[tuple[str, str]] = field(default_factory=list)
    per_kind: dict[str, int] = field(default_factory=dict)
    marked: int = 0
    """Episodes found to carry their own corner bug."""
    mark_pending: int = 0
    """Episodes whose corner has not been examined yet."""
    multi_spot: int = 0
    """Commercials flagged as probably holding several spots (advisory)."""
    multi_spot_keys: list[str] = field(default_factory=list)

    def note(self, path: Path, reason: str) -> None:
        self.issues.append((str(path), reason))

    @property
    def total(self) -> int:
        return sum(self.per_kind.values())


class Catalog:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._connection: sqlite3.Connection | None = None

    # -- lifecycle ---------------------------------------------------------

    def connect(self) -> sqlite3.Connection:
        if self._connection is None:
            # timeout: the scheduler container writes this file on a loop while a
            # human may run `doctor`/`review` alongside it. Without a timeout,
            # SQLite gives up after 5s with "database is locked" and the second
            # process dies for no good reason.
            connection = sqlite3.connect(self.path, timeout=30.0)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA journal_mode=WAL")
            # WAL lets one writer and many readers coexist, but a writer still
            # blocks another writer, so wait rather than fail.
            connection.execute("PRAGMA busy_timeout=30000")
            connection.execute("PRAGMA foreign_keys=ON")
            # Only write the schema when it is actually missing. `executescript`
            # implicitly COMMITs and takes a write lock, so running it on every
            # connection made even a read-only command (`doctor`, `review`) contend
            # with the scheduler's emit loop and fail with "database is locked".
            if not self._schema_present(connection):
                connection.executescript(_SCHEMA)
                connection.execute(
                    "INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', ?)",
                    (str(SCHEMA_VERSION),),
                )
            else:
                _migrate(connection)
            self._connection = connection
        return self._connection

    @staticmethod
    def _schema_present(connection: sqlite3.Connection) -> bool:
        row = connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='meta'"
        ).fetchone()
        return row is not None



    def close(self) -> None:
        if self._connection is not None:
            self._connection.commit()
            self._connection.close()
            self._connection = None

    def __enter__(self) -> "Catalog":
        self.connect()
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        connection = self.connect()
        try:
            yield connection
        except Exception:
            connection.rollback()
            raise
        else:
            connection.commit()

    # -- scanning ----------------------------------------------------------

    def scan(
        self,
        *,
        media_root: Path,
        show_folders: dict[str, Path],
        bump_root: Path | None,
        ad_root: Path | None,
        ident_root: Path | None,
        extra_root: Path | None = None,
        ffprobe_path: str | None = None,
        force: bool = False,
        write_sidecars: bool = False,
        derived_root: Path | None = None,
        detect_burned_in: bool = False,
        ffmpeg_path: str | None = None,
        detect_spots: bool = False,
        longest_pod_ms: int = 90_000,
    ) -> ScanReport:
        """Walk every media root and (re)build the ``media`` table.

        *derived_root* holds composited copies keyed by asset key
        (``watermark/aqua-teen-hunger-force_s01e001.mkv``). When one exists it is
        catalogued *instead of* the original, so the marked copy is what airs
        without anything downstream needing to know about watermarks.

        *detect_burned_in* examines each episode's bottom-right corner once and
        records the verdict, which is what lets the overlay path leave an episode
        that already carries its own bug alone. It costs several ffmpeg seeks per
        episode, so it is done here -- once per file, cached in the catalog --
        rather than on every plan build.
        """
        report = ScanReport()
        ffprobe = find_ffprobe(ffprobe_path)
        existing = {
            row["key"]: row
            for row in self.connect().execute(
                "SELECT key, path, size_bytes, mtime_ns, probed_by, duration_ms, "
                "format_name, video_codec, width, height, audio_codec, audio_channels, "
                "burned_in_mark FROM media"
            )
        }

        rows: list[tuple] = []
        scanned_roots: set[str] = set()
        # Probe in parallel. ffprobe is a process per file and a library of a few
        # thousand bumps made a scan take 37s, essentially all of it spawn cost.
        # Threads are the right tool: each call blocks on a subprocess, so there is
        # no GIL contention, and the workers touch no shared state.
        with ThreadPoolExecutor(max_workers=_scan_workers()) as pool:
            for show_id, folder in sorted(show_folders.items()):
                if not Path(folder).is_dir():
                    report.note(Path(folder), f"show folder for {show_id!r} is missing")
                    continue
                scanned_roots.add(str(Path(folder)))
                rows.extend(
                    self._scan_show(
                        show_id,
                        Path(folder),
                        ffprobe,
                        report,
                        write_sidecars,
                        pool,
                        existing=existing,
                        force=force,
                        derived_root=derived_root,
                        detect_burned_in=detect_burned_in,
                        ffmpeg_path=ffmpeg_path,
                    )
                )

            # `extras` is flat like the others, but nested one level for grouping
            # (media/extras/music-videos/, media/extras/dvd-extras/) is just as
            # valid -- a subfolder there is a label, not a subject.
            for root, kind in (
                (bump_root, "bump"),
                (ad_root, "ad"),
                (ident_root, "ident"),
                (extra_root, "extra"),
            ):
                if root and Path(root).is_dir():
                    scanned_roots.add(str(Path(root)))
                    rows.extend(
                        self._scan_flat(
                            Path(root), kind, ffprobe, report, write_sidecars, pool,
                            existing=existing, force=force,
                            # `generated` is owned by register_generated, which keys
                            # cards relative to that folder. Walking it here too
                            # catalogued every card twice under two different keys,
                            # so the planner saw each one as two separate assets.
                            skip_dirs=frozenset({"generated"}) if kind == "bump" else frozenset(),
                        )
                    )

        with self.transaction() as connection:
            if rows:
                connection.executemany(
                    """
                    INSERT INTO media (key, kind, path, folder, show_id, season, episode,
                                       title, duration_ms, format_name, video_codec, width,
                                       height, audio_codec, audio_channels, size_bytes,
                                       mtime_ns, probed_by, burned_in_mark)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(key) DO UPDATE SET
                        path=excluded.path, folder=excluded.folder,
                        show_id=excluded.show_id, season=excluded.season,
                        episode=excluded.episode, title=excluded.title,
                        duration_ms=excluded.duration_ms,
                        format_name=excluded.format_name,
                        video_codec=excluded.video_codec, width=excluded.width,
                        height=excluded.height, audio_codec=excluded.audio_codec,
                        audio_channels=excluded.audio_channels,
                        size_bytes=excluded.size_bytes, mtime_ns=excluded.mtime_ns,
                        probed_by=excluded.probed_by,
                        burned_in_mark=COALESCE(
                            excluded.burned_in_mark, media.burned_in_mark
                        )
                    """,
                    rows,
                )
            self._delete_stale(
                connection,
                {row[0] for row in rows},
                scanned_roots,
                {path for path, _reason in report.issues},
            )
            self._sync_sidecar_tags(connection)
            connection.execute("DELETE FROM scan_issues")
            connection.executemany(
                "INSERT OR REPLACE INTO scan_issues(path, reason) VALUES (?,?)",
                report.issues,
            )
        for row in rows:
            report.per_kind[row[1]] = report.per_kind.get(row[1], 0) + 1
            report.scanned += 1
        if detect_spots:
            self._flag_multi_spots(report, longest_pod_ms=longest_pod_ms)
        return report

    def _flag_multi_spots(self, report: ScanReport, *, longest_pod_ms: int) -> None:
        """Mark commercials too long to play whole in the longest pod.

        Advisory only: this writes ``contains_multiple_spots`` and never touches
        ``disabled``. Duration is the one discriminator that is arithmetic rather
        than a guess -- scene-cut counts and silence detection were both tried and
        neither separates a recorded break from a long single spot -- but it is
        still only a hint, because a real 45 s spot in a 30/60/90 channel is long,
        not broken. The page offers these as candidates; a person decides.
        """
        from .ads import multi_spot_candidates

        pool = self.assets(("ad",), include_disabled=True)
        candidates = multi_spot_candidates(pool, longest_pod_ms=longest_pod_ms)
        if not candidates:
            return
        with self.transaction() as connection:
            connection.executemany(
                "UPDATE media SET contains_multiple_spots = 1 WHERE key = ?",
                [(asset.key,) for asset in candidates],
            )
        report.multi_spot = len(candidates)
        report.multi_spot_keys = [asset.key for asset in candidates]

    def _sync_sidecar_tags(self, connection: sqlite3.Connection) -> None:
        """Copy confirmed sidecar tags into ``asset_tags``.

        The sidecar is the durable record -- it survives a wiped catalog and
        travels with the media -- but the review queue filters on the database
        flag, so a sidecar written by an importer (or restored alongside the media)
        would leave the file looking untagged forever. Syncing during scan keeps
        one on-disk source of truth *and* a fast query.
        """
        existing = {
            row["key"]: row["confirmed"]
            for row in connection.execute("SELECT key, confirmed FROM asset_tags")
        }
        pending: list[tuple] = []
        for key, kind, path in connection.execute(
            "SELECT key, kind, path FROM media WHERE kind = 'bump'"
        ).fetchall():
            if existing.get(key):
                continue
            media = Path(path)
            # Cheap existence check before parsing JSON: a scan touches every
            # bump, and most have no sidecar at all.
            if not Path(str(media) + SIDECAR_SUFFIX).is_file():
                continue
            try:
                sidecar = read_tags(media)
            except SidecarError:
                continue
            if sidecar is None or not sidecar.confirmed:
                continue
            pending.append(
                (
                    key,
                    sidecar.subject,
                    sidecar.position,
                    sidecar.era,
                    sidecar.era_to,
                    sidecar.family,
                    sidecar.source,
                    sidecar.confidence,
                )
            )

        for row in pending:
            key = row[0]
            connection.execute(
                """
                INSERT INTO asset_tags
                    (key, subject, position, era_from, era_to, family, tag_source,
                     confidence, confirmed)
                VALUES (?,?,?,?,?,?,?,?,1)
                ON CONFLICT(key) DO UPDATE SET
                    subject=excluded.subject, position=excluded.position,
                    era_from=excluded.era_from, era_to=excluded.era_to,
                    family=excluded.family, tag_source=excluded.tag_source,
                    confidence=excluded.confidence, confirmed=1
                """,
                (
                    key,
                    sidecar.subject,
                    sidecar.position,
                    sidecar.era,
                    sidecar.era_to,
                    sidecar.family,
                    sidecar.source,
                    sidecar.confidence,
                ),
            )

    def _scan_show(
        self,
        show_id: str,
        folder: Path,
        ffprobe: str | None,
        report: ScanReport,
        write_sidecars: bool,
        pool: "ThreadPoolExecutor | None" = None,
        derived_root: Path | None = None,
        detect_burned_in: bool = False,
        ffmpeg_path: str | None = None,
        *,
        existing: dict | None = None,
        force: bool = False,
    ) -> list[tuple]:
        rows: list[tuple] = []
        candidates = list(_walk_media(folder))

        # A composited copy replaces the original for that episode. Resolved
        # before probing so only the file that will actually air is measured.
        chosen: list[tuple[Path, Path, str, bool, os.stat_result]] = []
        for path in candidates:
            parsed = parse_episode(path.name, season_dir=path.parent.name)
            key = f"{show_id}:s{parsed.season:02d}e{parsed.episode:03d}" if parsed else None
            derived = _derived_for(derived_root, key) if key else None
            media_path = derived or path
            chosen.append(
                (media_path, path, key or "", derived is not None, media_path.stat())
            )

        futures = {}
        if pool is not None and ffprobe:
            for media_path, _original, key, _is_derived, stat in chosen:
                cached = (existing or {}).get(key)
                if (
                    not _cache_matches(cached, media_path, stat, force)
                    and not sidecar_duration_ms(media_path)
                ):
                    futures[media_path] = pool.submit(probe, media_path, ffprobe)

        for path, original, key, is_derived, stat in chosen:
            # Identity always comes from the *original* name, so a derived file's
            # own naming can never change which episode it is.
            parsed = parse_episode(original.name, season_dir=original.parent.name)
            if parsed is None:
                report.note(original, "cannot determine season/episode from the filename")
                continue
            cached = (existing or {}).get(key)
            if _cache_matches(cached, path, stat, force):
                info, probed_by = _cached_info(cached), cached["probed_by"]
                report.skipped_existing += 1
            else:
                info, probed_by = self._info(
                    path, stat.st_mtime_ns, ffprobe, report, write_sidecars,
                    futures.get(path),
                )
            if info is None:
                continue
            marked = None
            # Only an *original* is worth examining: a composited copy carries the
            # mark this channel drew, so detecting it there would report our own
            # work as the show's.
            if detect_burned_in and not is_derived:
                old_mark = _bug_from_row(cached) if cached is not None else None
                if old_mark is not None and not force:
                    marked = old_mark
                    if marked:
                        report.marked += 1
                else:
                    marked = self._detect_mark(path, ffmpeg_path)
                    if marked:
                        report.marked += 1
                if marked is None:
                    report.mark_pending += 1
            rows.append(
                (
                    key,
                    "episode",
                    str(path),
                    str(folder),
                    show_id,
                    parsed.season,
                    parsed.episode,
                    parsed.title,
                    info.duration_ms,
                    info.format_name,
                    info.video_codec,
                    info.width,
                    info.height,
                    info.audio_codec,
                    info.audio_channels,
                    stat.st_size,
                    stat.st_mtime_ns,
                    probed_by,
                    None if marked is None else int(marked),
                )
            )
        return rows

    @staticmethod
    def _detect_mark(path: Path, ffmpeg_path: str | None) -> bool | None:
        """Whether *path* already carries a corner bug, or ``None`` if unknown.

        A failure to detect is reported as unknown rather than as "no mark": the
        two lead to opposite decisions, and guessing "no mark" would stamp a
        second bug onto an episode that already had one.
        """
        from .watermark import has_burned_in_mark

        try:
            return has_burned_in_mark(path, ffmpeg=ffmpeg_path)
        except Exception:  # noqa: BLE001 - detection must never fail a scan
            return None

    def _scan_flat(
        self,
        root: Path,
        kind: str,
        ffprobe: str | None,
        report: ScanReport,
        write_sidecars: bool,
        pool: "ThreadPoolExecutor | None" = None,
        *,
        existing: dict | None = None,
        force: bool = False,
        skip_dirs: frozenset[str] = frozenset(),
    ) -> list[tuple]:
        rows: list[tuple] = []
        # Submit every probe first, then collect. Calling .result() straight after
        # .submit() would serialise the pool back to one-at-a-time, which is the
        # mistake that made the first attempt at this change pointless.
        paths = list(_walk_media(root, skip_dirs=skip_dirs))
        stats = {path: path.stat() for path in paths}
        futures = {}
        if pool is not None and ffprobe:
            for path in paths:
                # Sidecar-only files need no subprocess at all.
                key = f"{kind}:{path.relative_to(root).as_posix()}"
                cached = (existing or {}).get(key)
                if (
                    not _cache_matches(cached, path, stats[path], force)
                    and not sidecar_duration_ms(path)
                ):
                    futures[path] = pool.submit(probe, path, ffprobe)

        for path in paths:
            stat = stats[path]
            relative = path.relative_to(root)
            key = f"{kind}:{relative.as_posix()}"
            cached = (existing or {}).get(key)
            if _cache_matches(cached, path, stat, force):
                info, probed_by = _cached_info(cached), cached["probed_by"]
                report.skipped_existing += 1
            else:
                info, probed_by = self._info(
                    path, stat.st_mtime_ns, ffprobe, report, write_sidecars,
                    futures.get(path),
                )
            if info is None:
                continue
            subject_folder = relative.parts[0] if len(relative.parts) > 1 else None
            rows.append(
                (
                    key,
                    kind,
                    str(path),
                    str(root),
                    subject_folder,
                    None,
                    None,
                    path.stem,
                    info.duration_ms,
                    info.format_name,
                    info.video_codec,
                    info.width,
                    info.height,
                    info.audio_codec,
                    info.audio_channels,
                    stat.st_size,
                    stat.st_mtime_ns,
                    probed_by,
                    # Bumps, commercials and idents are never bugged by the network
                    # and never carry a corner mark of their own, so there is
                    # nothing to detect and a definite 0 rather than "unknown".
                    0,
                )
            )
        return rows

    def _info(
        self,
        path: Path,
        mtime_ns: int,
        ffprobe: str | None,
        report: ScanReport,
        write_sidecars: bool,
        future=None,
    ) -> tuple[MediaInfo | None, str]:
        sidecar = sidecar_duration_ms(path)
        if sidecar and not ffprobe:
            report.from_sidecar += 1
            return MediaInfo(duration_ms=sidecar, source="sidecar"), "sidecar"
        if not ffprobe:
            report.note(path, "no duration: install ffmpeg or add a .json sidecar")
            return None, "missing"
        try:
            info = future.result() if future is not None else probe(path, ffprobe)
        except ProbeError as exc:
            if sidecar:
                report.from_sidecar += 1
                return MediaInfo(duration_ms=sidecar, source="sidecar"), "sidecar"
            report.note(path, str(exc))
            return None, "error"
        report.probed += 1
        if write_sidecars:
            try:
                write_sidecar(path, info)
            except OSError:
                pass
        return info, "ffprobe"

    def register_generated(self, folder: Path, *, ffprobe_path: str | None = None) -> int:
        """Catalogue cards in the generated-bump folder without a full rescan.

        ``nostalgia bumps`` writes cards, ``nostalgia emit`` reads them; requiring
        a manual ``scan`` between the two would be a trap, so the build registers
        them here. Idempotent, and a no-op when the folder is empty or missing.
        """
        folder = Path(folder)
        report = ScanReport()
        ffprobe = find_ffprobe(ffprobe_path)
        existing = {
            row["key"]: row
            for row in self.connect().execute(
                "SELECT key, path, size_bytes, mtime_ns, probed_by, duration_ms, "
                "format_name, video_codec, width, height, audio_codec, audio_channels, "
                "burned_in_mark FROM media"
            )
        }
        rows = (
            self._scan_flat(
                folder, "bump", ffprobe, report, False, existing=existing
            )
            if folder.is_dir()
            else []
        )

        with self.transaction() as connection:
            if rows:
                connection.executemany(
                    """
                    INSERT INTO media (key, kind, path, folder, show_id, season, episode,
                                       title, duration_ms, format_name, video_codec, width,
                                       height, audio_codec, audio_channels, size_bytes,
                                       mtime_ns, probed_by, burned_in_mark)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(key) DO UPDATE SET
                        duration_ms=excluded.duration_ms, mtime_ns=excluded.mtime_ns,
                        size_bytes=excluded.size_bytes, probed_by=excluded.probed_by,
                        -- Refreshed only when this scan actually looked; a NULL means
                        -- "not examined", and overwriting a known verdict with NULL
                        -- would silently un-mark an episode.
                        burned_in_mark=COALESCE(excluded.burned_in_mark, media.burned_in_mark)
                    """,
                    rows,
                )
            self._delete_stale(
                connection,
                {row[0] for row in rows},
                {str(folder)},
                {path for path, _reason in report.issues},
            )
        return len(rows)

    def _delete_stale(
        self,
        connection: sqlite3.Connection,
        keep: set[str],
        folders: set[str],
        preserve_paths: set[str] | None = None,
    ) -> None:
        if not folders:
            return
        placeholders = ",".join("?" for _ in folders)
        preserve_paths = preserve_paths or set()
        existing = {
            row["key"]: row["path"]
            for row in connection.execute(
                f"SELECT key, path FROM media WHERE folder IN ({placeholders})",
                tuple(folders),
            )
        }
        stale = {
            key
            for key, path in existing.items()
            if key not in keep and path not in preserve_paths
        }
        if stale:
            connection.executemany("DELETE FROM media WHERE key = ?", [(key,) for key in stale])

    # -- queries -----------------------------------------------------------

    def episodes(self, show_id: str | None = None) -> list[EpisodeRef]:
        query = "SELECT * FROM media WHERE kind='episode'"
        params: tuple = ()
        if show_id:
            query += " AND show_id = ?"
            params = (show_id,)
        query += " ORDER BY show_id, season, episode"
        return [
            EpisodeRef(
                key=row["key"],
                show_id=row["show_id"],
                season=row["season"] or 0,
                episode=row["episode"] or 0,
                path=row["path"],
                duration_ms=row["duration_ms"],
                title=row["title"] or "",
                order_key=f"{row['season'] or 0:04d}{row['episode'] or 0:04d}",
                carries_bug=_bug_from_row(row),
            )
            for row in self.connect().execute(query, params)
        ]

    def assets(
        self,
        kinds: Sequence[str] = ("bump", "ad", "ident"),
        *,
        include_disabled: bool = False,
    ) -> list[Asset]:
        """Catalogued assets, with tags resolved from sidecar then sidebar DB.

        Resolution order is deliberate: a sidecar next to the file is the most
        specific statement of intent (it is what the review queue and
        ``nostalgia tag`` write), then a manual tag in the database, then the
        folder convention.

        Disabled assets are filtered out here rather than in the planner: this is
        the only door into the pool, so one predicate covers bumps, spots and
        idents, and a click on the web page takes effect at the very next plan
        without a rescan. ``include_disabled`` exists for the history page, which
        has to list what was switched off.
        """
        placeholders = ",".join("?" for _ in kinds)
        query = f"""
            SELECT m.*, t.subject AS tag_subject, t.position, t.era_from, t.era_to,
                   t.family, t.tag_source, t.confidence, t.brand, t.confirmed
            FROM media m
            LEFT JOIN asset_tags t ON t.key = m.key
            WHERE m.kind IN ({placeholders})
            ORDER BY m.kind, m.key
        """
        out: list[Asset] = []
        index = _DirIndex()
        for row in self.connect().execute(query, tuple(kinds)):
            asset = self._asset_from_row(row, index)
            if asset is None:
                continue
            if asset.disabled and not include_disabled:
                continue
            out.append(asset)
        return out

    # -- enabling / disabling an asset ------------------------------------

    def set_disabled(self, key: str, disabled: bool) -> bool:
        """Mark one asset air-worthy or not. Returns False if *key* is unknown."""
        with self.transaction() as connection:
            cursor = connection.execute(
                "UPDATE media SET disabled = ? WHERE key = ?",
                (1 if disabled else 0, key),
            )
        return cursor.rowcount > 0

    def set_disabled_many(self, keys: Sequence[str], disabled: bool) -> int:
        """Switch many assets on or off in one transaction. Returns how many changed."""
        value = 1 if disabled else 0
        with self.transaction() as connection:
            connection.executemany(
                "UPDATE media SET disabled = ? WHERE key = ?", [(value, key) for key in keys]
            )
            changed = connection.execute("SELECT changes()").fetchone()[0]
        return int(changed)

    # -- conformed copies --------------------------------------------------

    def set_conformed(self, key: str, path: Path | str, duration_ms: int, signature: str) -> bool:
        """Record that *key* now has a conformed copy that airs in its place."""
        with self.transaction() as connection:
            cursor = connection.execute(
                "UPDATE media SET conformed_path = ?, conformed_duration_ms = ?, "
                "conformed_sig = ? WHERE key = ?",
                (str(path), int(duration_ms), signature, key),
            )
        return cursor.rowcount > 0

    def clear_conformed(self, key: str) -> None:
        with self.transaction() as connection:
            connection.execute(
                "UPDATE media SET conformed_path = NULL, conformed_duration_ms = NULL, "
                "conformed_sig = NULL WHERE key = ?",
                (key,),
            )

    def conform_queue(self, kinds: Sequence[str], signature: str) -> list[dict]:
        """Files that still need conforming for *signature*, disabled ones last-skipped.

        A file is up to date only when its recorded signature matches *and* the
        conformed copy is still on disk -- deleting ``media/derived/`` must simply
        queue everything again rather than leave the catalog pointing at nothing.
        """
        placeholders = ",".join("?" for _ in kinds)
        rows = self.connect().execute(
            f"SELECT key, kind, path, conformed_path, conformed_sig FROM media "
            f"WHERE kind IN ({placeholders}) AND disabled = 0 ORDER BY kind, key",
            tuple(kinds),
        ).fetchall()
        return [
            {"key": row["key"], "kind": row["kind"], "path": row["path"]}
            for row in rows
            if not (
                row["conformed_sig"] == signature
                and row["conformed_path"]
                and Path(row["conformed_path"]).is_file()
            )
        ]

    def conform_stats(self, signature: str | None = None) -> dict[str, dict[str, int]]:
        """Per kind: how many enabled files exist and how many are conformed."""
        out: dict[str, dict[str, int]] = {}
        rows = self.connect().execute(
            "SELECT kind, COUNT(*) AS total, "
            "SUM(CASE WHEN conformed_path IS NOT NULL THEN 1 ELSE 0 END) AS done, "
            "SUM(CASE WHEN conformed_path IS NOT NULL AND conformed_sig != ? THEN 1 ELSE 0 END) AS stale "
            "FROM media WHERE kind IN ('ad','bump','ident','extra') AND disabled = 0 GROUP BY kind",
            (signature or "",),
        )
        for row in rows:
            out[row["kind"]] = {
                "total": int(row["total"] or 0),
                "conformed": int(row["done"] or 0),
                "stale": int(row["stale"] or 0) if signature else 0,
            }
        return out

    def set_multi_spot(self, key: str, multi: bool | None) -> bool:
        """Record whether a file holds several commercials back to back."""
        value = None if multi is None else (1 if multi else 0)
        with self.transaction() as connection:
            cursor = connection.execute(
                "UPDATE media SET contains_multiple_spots = ? WHERE key = ?",
                (value, key),
            )
        return cursor.rowcount > 0

    def _asset_from_row(
        self, row: sqlite3.Row, index: _DirIndex | None = None
    ) -> Asset | None:
        path = Path(row["path"])
        try:
            sidecar = read_tags(path, index=index)
        except SidecarError as exc:
            self._note_issue(path, str(exc))
            sidecar = None

        folder_subject = subject_from_folder(row["show_id"]) if row["kind"] == "bump" else row["show_id"]
        tag_hit = row["confirmed"] if row["confirmed"] is not None else 0

        if sidecar is not None:
            subject = sidecar.subject
            position = sidecar.position
            era_from = sidecar.era
            era_to = sidecar.era_to
            family = sidecar.family
            source = sidecar.source
            confidence = sidecar.confidence
            brand = sidecar.brand
        elif tag_hit:
            subject = row["tag_subject"]
            position = row["position"]
            era_from = row["era_from"]
            era_to = row["era_to"]
            family = row["family"]
            source = row["tag_source"] or "manual"
            confidence = row["confidence"] if row["confidence"] is not None else 1.0
            brand = row["brand"]
        else:
            subject = folder_subject
            position = _position_from_name(path.stem)
            era_from = _era_from_path(path)
            era_to = era_from
            family = None
            source = "folder" if subject else "unknown"
            confidence = 1.0 if subject else 0.0
            brand = None

        get = row.__getitem__ if not hasattr(row, "get") else row.get
        air_path, duration_ms = _conformed_playback(row, index)
        return Asset(
            key=row["key"],
            path=str(path),
            kind=row["kind"],
            # A conformed copy has its own, exact length, and the planner has to
            # sum *that* -- the original's duration is no longer what airs.
            duration_ms=duration_ms,
            air_path=air_path,
            subject=subject,
            position=position,
            era_from=era_from,
            era_to=era_to,
            family=family,
            tag_source=source,
            confidence=confidence,
            brand=brand,
            disabled=flag_from_row(get, "disabled") is True,
            contains_multiple_spots=flag_from_row(get, "contains_multiple_spots"),
        )

    def _note_issue(self, path: Path, reason: str) -> None:
        with self.transaction() as connection:
            connection.execute(
                "INSERT OR REPLACE INTO scan_issues(path, reason) VALUES (?,?)",
                (str(path), reason),
            )

    def media_info(self, key: str) -> sqlite3.Row | None:
        return self.connect().execute("SELECT * FROM media WHERE key = ?", (key,)).fetchone()

    def scan_issues(self) -> list[sqlite3.Row]:
        return list(self.connect().execute("SELECT * FROM scan_issues ORDER BY path"))

    # -- tags --------------------------------------------------------------

    def set_tag(
        self,
        key: str,
        *,
        subject: str | None,
        position: str | None = None,
        era_from: int | None = None,
        era_to: int | None = None,
        family: str | None = None,
        tag_source: str = "manual",
        confidence: float = 1.0,
        brand: str | None = None,
        confirmed: bool = True,
    ) -> None:
        with self.transaction() as connection:
            connection.execute(
                """
                INSERT INTO asset_tags (key, subject, position, era_from, era_to, family,
                                        tag_source, confidence, brand, confirmed)
                VALUES (?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(key) DO UPDATE SET
                    subject=excluded.subject, position=excluded.position,
                    era_from=excluded.era_from, era_to=excluded.era_to,
                    family=excluded.family, tag_source=excluded.tag_source,
                    confidence=excluded.confidence, brand=excluded.brand,
                    confirmed=excluded.confirmed
                """,
                (
                    key,
                    subject,
                    position,
                    era_from,
                    era_to,
                    family,
                    tag_source,
                    confidence,
                    brand,
                    int(confirmed),
                ),
            )

    def tags_pending_review(self) -> list[dict]:
        """Bumps whose subject is not yet confirmed by a human.

        The *guess* is resolved the same way the planner resolves it (sidecar,
        then folder, then filename), so the queue shows what the scheduler would
        actually do rather than an empty field.

        Bumps in a reserved folder are excluded. ``media/bumps/neutral/`` is a
        deliberate statement that a card names no show, so asking a human to assign
        one is busywork -- and a bulk-imported archive contributes hundreds of
        them, burying the few that genuinely need a decision.
        """
        rows = list(
            self.connect().execute(
                """
                SELECT m.key, m.path, m.duration_ms, m.show_id AS folder_subject,
                       t.subject AS tag_subject, t.position, t.tag_source,
                       t.confidence, t.era_from, t.confirmed
                FROM media m LEFT JOIN asset_tags t ON t.key = m.key
                WHERE m.kind = 'bump' AND COALESCE(t.confirmed, 0) = 0
                ORDER BY m.key
                """
            )
        )
        out: list[dict] = []
        for row in rows:
            path = Path(row["path"])
            # A card deliberately filed as neutral needs no subject. Checked here
            # rather than in SQL because "reserved" is a Python-side convention.
            if row["folder_subject"] in RESERVED_BUMP_FOLDERS:
                continue
            guess = None
            source = "unknown"
            confidence = 0.0
            try:
                sidecar = read_tags(path)
            except SidecarError:
                sidecar = None
            if sidecar is not None:
                guess = sidecar.subject
                source = sidecar.source
                confidence = sidecar.confidence
            elif row["tag_subject"] is not None:
                guess = row["tag_subject"]
                source = row["tag_source"] or "manual"
                confidence = row["confidence"] or 1.0
            else:
                guess = subject_from_folder(row["folder_subject"])
                if guess:
                    source = "folder"
                    confidence = 0.5
            out.append(
                {
                    "key": row["key"],
                    "path": row["path"],
                    "duration_ms": row["duration_ms"],
                    "subject": guess,
                    "position": (sidecar.position if sidecar else row["position"]),
                    "tag_source": source,
                    "confidence": confidence,
                    "era_from": (sidecar.era if sidecar else row["era_from"]),
                }
            )
        return out

    # -- airings / cooldowns ----------------------------------------------

    def record_airing(
        self,
        *,
        item_id: str,
        asset_key: str,
        kind: str,
        start_ms: int,
        end_ms: int,
        day: str,
        slot_index: int,
    ) -> None:
        with self.transaction() as connection:
            connection.execute(
                """
                INSERT INTO airings (item_id, asset_key, kind, start_ms, end_ms, day, slot_index)
                VALUES (?,?,?,?,?,?,?)
                ON CONFLICT(item_id) DO UPDATE SET
                    start_ms=excluded.start_ms, end_ms=excluded.end_ms,
                    day=excluded.day, slot_index=excluded.slot_index
                """,
                (item_id, asset_key, kind, start_ms, end_ms, day, slot_index),
            )

    def record_day_airings(
        self, day, items: Sequence, *, elapsed_before_ms: int | None = None
    ) -> int:
        """Record a day's airings, treating anything already aired as history.

        Called after a day plans. The two things that read this table both need it
        to be *true*:

        * the history page, which is how a bad spot gets found at all; and
        * ``last_aired``, which seeds the cooldowns -- and cooldowns are only
          meaningful for what has already aired. A slot that airs at 41:00 (i.e.
          tomorrow afternoon, on a broadcast day that starts at 06:00) must not
          count as history while planning 02:00, or the planner would exclude
          spots for a reason that has not happened yet.

        So this is deliberately *not* "insert everything the plan contains". The
        caller decides which items are behind the plan's own start line.

        ``elapsed_before_ms`` splits the day at "now". Items that have finished by
        it have played: they are inserted if the table has never seen them, but an
        item already recorded is left exactly as it is. Items still on screen and
        items after it are not history yet and are replaced wholesale, which is
        what makes "rebuild" mean rebuilt.

        "Finished" is measured on ``end_ms``, not ``start_ms``. The item on air
        has started but has not finished: treating it as history made the next
        rebuild exclude the episode being watched, put the show's next episode in
        its slot, and the streamer -- which re-reads the playout at the next item
        boundary -- jumped to it mid-show.

        Without that split a rebuild could rewrite what had already aired, and it
        did: deleting the whole day and re-inserting the fresh plan let a mid-day
        rebuild move a show's last-aired episode *backwards*. The next day was
        then planned from that stale walk position and replayed an episode the
        channel had aired a few hours earlier -- the repeat that looks like the
        scheduler ignoring its own no-repeat guarantee.

        Episodes keep that append-only rule. Spots and bumps do not: a rebuild
        replaces their elapsed rows with its own, because rebuilding *is* how a
        corrected schedule is recorded and letting every rebuild add another copy
        inflated the day to tens of thousands of rows, which poisoned
        ``last_aired`` and the commercial cooldowns.
        """
        day_text = day.isoformat() if hasattr(day, "isoformat") else str(day)
        rows = [
            (
                item.item_id,
                item.asset_key,
                item.kind,
                item.start_ms,
                item.end_ms,
                day_text,
                item.slot_index,
            )
            for item in items
        ]
        # Without a cutoff the caller is recording a day that has not started, so
        # every row is new. With one, only rows that have *finished* by it have
        # played; the item on air is not history until its end time passes.
        elapsed = (
            rows
            if elapsed_before_ms is None
            else [row for row in rows if row[4] <= elapsed_before_ms]
        )
        with self.transaction() as connection:
            if elapsed_before_ms is None:
                connection.execute("DELETE FROM airings WHERE day = ?", (day_text,))
            else:
                # Drop the part of the day that has not finished: a previous plan
                # may have put something there that this one no longer schedules,
                # and the item currently on air is re-derived from the new plan.
                # The part that has finished is history and is not touched.
                connection.execute(
                    "DELETE FROM airings WHERE day = ? AND end_ms > ?",
                    (day_text, elapsed_before_ms),
                )
                # Spots and bumps are the exception: for them the latest plan *is*
                # the record of what aired, so the elapsed rows are replaced rather
                # than accumulated. Every rebuild used to insert its own copy of
                # the elapsed ads -- item ids carry a millisecond offset, so they
                # never collided -- and one night of rebuilds left ~36,000 rows for
                # a single day. ``last_aired`` takes MAX(start_ms), so those phantom
                # copies put nearly the whole pool on cooldown, the planner fell
                # back to its relaxed picker, and the same few spots repeated all
                # evening. Episodes stay append-only so the rotation walk can never
                # move backwards.
                connection.execute(
                    "DELETE FROM airings WHERE day = ? AND kind != 'episode' "
                    "AND end_ms <= ?",
                    (day_text, elapsed_before_ms),
                )
            if elapsed:
                # Keep whatever history is already there; a rebuild is not a time
                # machine. The first build of a day still records its earlier
                # slots, because nothing exists to conflict with yet.
                connection.executemany(
                    """
                    INSERT OR IGNORE INTO airings (item_id, asset_key, kind, start_ms,
                                                   end_ms, day, slot_index)
                    VALUES (?,?,?,?,?,?,?)
                    """,
                    elapsed,
                )
        return len(rows)

    def record_episode_airings(self, day, items: Sequence) -> int:
        """Insert finished episode airings without deleting anything.

        Used to backfill the tail of a day whose last emit happened before
        midnight: the playout file it left behind is the only record of what
        the evening played. ``INSERT OR IGNORE`` keeps whatever is already
        recorded, and nothing else in the day is touched -- unlike
        :meth:`record_day_airings`, which replaces the spots and bumps.
        """
        day_text = day.isoformat() if hasattr(day, "isoformat") else str(day)
        rows = [
            (
                item.item_id,
                item.asset_key,
                "episode",
                item.start_ms,
                item.end_ms,
                day_text,
                getattr(item, "slot_index", 0),
            )
            for item in items
        ]
        if not rows:
            return 0
        with self.transaction() as connection:
            connection.executemany(
                """
                INSERT OR IGNORE INTO airings (item_id, asset_key, kind, start_ms,
                                               end_ms, day, slot_index)
                VALUES (?,?,?,?,?,?,?)
                """,
                rows,
            )
        return len(rows)

    def commercial_airings(self, *, limit: int = 300, since_ms: int | None = None) -> list[dict]:
        """Recent commercial airings, newest first, with the file they came from.

        Joined to ``media`` rather than looked up per row: the page shows a
        filename and a duration for every entry, and a row whose file has since
        been deleted still has to render (with a blank path) rather than vanish.
        """
        query = """
            SELECT a.asset_key, a.start_ms, a.end_ms, a.day, a.slot_index,
                   m.path, m.duration_ms, m.disabled, m.contains_multiple_spots
            FROM airings a
            LEFT JOIN media m ON m.key = a.asset_key
            WHERE a.kind = 'ad'
        """
        params: list = []
        if since_ms is not None:
            query += " AND a.start_ms >= ?"
            params.append(since_ms)
        query += " ORDER BY a.start_ms DESC LIMIT ?"
        params.append(int(limit))
        out: list[dict] = []
        for row in self.connect().execute(query, tuple(params)):
            out.append(
                {
                    "key": row["asset_key"],
                    "path": row["path"] or "",
                    "name": Path(row["path"]).name if row["path"] else row["asset_key"],
                    "duration_ms": int(row["duration_ms"] or (row["end_ms"] - row["start_ms"])),
                    "aired_ms": row["start_ms"],
                    "played_ms": row["end_ms"] - row["start_ms"],
                    "day": row["day"],
                    "slot_index": row["slot_index"],
                    "disabled": flag_from_row(row.__getitem__, "disabled") is True,
                    "multi_spot": flag_from_row(row.__getitem__, "contains_multiple_spots") is True,
                }
            )
        return out

    def commercial_stats(self) -> dict:
        """Counts the commercials page needs for its header."""
        row = self.connect().execute(
            """
            SELECT COUNT(*) AS total,
                   SUM(CASE WHEN disabled = 1 THEN 1 ELSE 0 END) AS off,
                   SUM(CASE WHEN contains_multiple_spots = 1 THEN 1 ELSE 0 END) AS multi
            FROM media WHERE kind = 'ad'
            """
        ).fetchone()
        return {
            "total": int(row["total"] or 0),
            "disabled": int(row["off"] or 0),
            "multi_spot": int(row["multi"] or 0),
        }

    def airing_counts(
        self,
        kind: str,
        *,
        since_ms: int | None,
        before_ms: int,
        limit: int = 100,
    ) -> dict[str, object]:
        """Per-media airing totals for the website's rotation report.

        Airings are scheduler records, not player telemetry. ``before_ms`` keeps
        future schedule entries out of the counters, and ``since_ms=None`` means
        all recorded history.
        """
        if kind not in {"ad", "episode"}:
            raise ValueError(f"unsupported airing kind: {kind!r}")

        conditions = ["a.kind = ?", "a.start_ms <= ?"]
        params: list[object] = [kind, before_ms]
        if since_ms is not None:
            conditions.append("a.start_ms >= ?")
            params.append(since_ms)
        where = " AND ".join(conditions)
        connection = self.connect()
        totals = connection.execute(
            f"""
            SELECT COUNT(*) AS total_airings,
                   COUNT(DISTINCT a.asset_key) AS distinct_assets
            FROM airings a
            WHERE {where}
            """,
            tuple(params),
        ).fetchone()
        rows = connection.execute(
            f"""
            SELECT a.asset_key, COUNT(*) AS airing_count,
                   MAX(a.start_ms) AS last_aired_ms,
                   m.path, m.title, m.show_id, m.season, m.episode
            FROM airings a
            LEFT JOIN media m ON m.key = a.asset_key
            WHERE {where}
            GROUP BY a.asset_key, m.path, m.title, m.show_id, m.season, m.episode
            ORDER BY airing_count DESC, last_aired_ms DESC, a.asset_key
            LIMIT ?
            """,
            (*params, max(1, int(limit))),
        )
        return {
            "total_airings": int(totals["total_airings"] or 0),
            "distinct_assets": int(totals["distinct_assets"] or 0),
            "items": [
                {
                    "key": row["asset_key"],
                    "airings": int(row["airing_count"]),
                    "last_aired_ms": int(row["last_aired_ms"]),
                    "path": row["path"] or "",
                    "title": row["title"] or "",
                    "show_id": row["show_id"] or "",
                    "season": int(row["season"] or 0),
                    "episode": int(row["episode"] or 0),
                }
                for row in rows
            ],
        }

    def airing_counts_by_key(
        self,
        kind: str,
        *,
        since_ms: int | None,
        before_ms: int,
    ) -> dict[str, int]:
        """Scheduled airing totals for *every* asset of *kind*, keyed by asset.

        The rotation report shows observed starts for a bounded list of items and
        needs each one's scheduled count for comparison. Reading that from
        :meth:`airing_counts` would only cover its own top-N page, so an item that
        aired rarely would compare against a misleading zero.
        """
        if kind not in {"ad", "episode"}:
            raise ValueError(f"unsupported airing kind: {kind!r}")

        conditions = ["kind = ?", "start_ms <= ?"]
        params: list[object] = [kind, before_ms]
        if since_ms is not None:
            conditions.append("start_ms >= ?")
            params.append(since_ms)
        rows = self.connect().execute(
            f"""
            SELECT asset_key, COUNT(*) AS airing_count
            FROM airings
            WHERE {' AND '.join(conditions)}
            GROUP BY asset_key
            """,
            tuple(params),
        )
        return {row["asset_key"]: int(row["airing_count"]) for row in rows}

    def last_aired(self, kinds: Sequence[str] = ("bump", "ad")) -> dict[str, int]:
        placeholders = ",".join("?" for _ in kinds)
        rows = self.connect().execute(
            f"SELECT asset_key, MAX(start_ms) AS last FROM airings "
            f"WHERE kind IN ({placeholders}) GROUP BY asset_key",
            tuple(kinds),
        )
        return {row["asset_key"]: row["last"] for row in rows}

    def last_episode_airings(
        self, *, before_ms: int
    ) -> dict[str, tuple[str, int]]:
        """Latest aired episode key per show before a broadcast-day boundary."""
        query = (
            "SELECT asset_key, start_ms FROM airings "
            "WHERE kind = 'episode' AND start_ms < ? ORDER BY start_ms DESC"
        )

        latest: dict[str, tuple[str, int]] = {}
        for row in self.connect().execute(query, (before_ms,)):
            key = row["asset_key"]
            show_id, separator, episode_code = key.partition(":")
            if separator and episode_code.startswith("s"):
                latest.setdefault(show_id, (key, int(row["start_ms"])))
        return latest

    def episodes_aired_between(self, start_ms: int, end_ms: int) -> set[str]:
        """Episode keys whose airing had finished by ``end_ms``.

        Used to stop a rebuilt plan replaying an episode the channel already ran
        earlier the same broadcast day. The planner resumes each show's walk from
        the last aired episode, which is only a position *within one walk order*;
        when the order changes -- `sequential` to `by_season` is the usual case --
        that recorded episode maps to a different index, so the walk restarts from
        a spot the day has already covered and airs those episodes again.

        Only a programme with no airing still running counts. Counting one from
        its start time marked the episode being watched as history, so the rebuild
        handed the remainder of its slot to the next episode and the streamer --
        which re-reads the playout at the next item boundary -- jumped to it
        mid-show. An episode split around a commercial break has several rows, and
        its first half finishing does not make the episode aired, so a key with
        any unfinished row is left out.
        """
        rows = self.connect().execute(
            "SELECT DISTINCT asset_key FROM airings "
            "WHERE kind = 'episode' AND start_ms >= ? AND end_ms <= ? "
            "AND asset_key NOT IN ("
            "  SELECT asset_key FROM airings "
            "  WHERE kind = 'episode' AND end_ms > ?"
            ")",
            (start_ms, end_ms, end_ms),
        )
        return {row["asset_key"] for row in rows}

    def clear_day(self, day: str) -> None:
        with self.transaction() as connection:
            connection.execute("DELETE FROM airings WHERE day = ?", (day,))

    def clear_airings(self) -> None:
        with self.transaction() as connection:
            connection.execute("DELETE FROM airings")

    # -- state (rotation cursors, channel state) --------------------------

    def get_state(self, key: str, default: str | None = None) -> str | None:
        row = self.connect().execute("SELECT value FROM state WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

    def set_state(self, key: str, value: str) -> None:
        with self.transaction() as connection:
            connection.execute(
                "INSERT INTO state(key, value) VALUES (?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )

    def get_json_state(self, key: str) -> dict | None:
        raw = self.get_state(key)
        if not raw:
            return None
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return None

    def set_json_state(self, key: str, value: object) -> None:
        self.set_state(key, json.dumps(value, sort_keys=True))

    def plan_stamp(self) -> tuple:
        """A cheap fingerprint of everything that can change a *plan*.

        The web page caches a day's plan and needs to know when to throw it away.
        Hashing the catalog file's mtime was the obvious signal, but the file is
        also written by playback telemetry every few seconds, so the cache never
        hit and every page load rebuilt the whole day: ~19s instead of instant.

        This reads the tables a plan is actually built from -- the library, its
        tags, and the airing history that seeds cooldowns -- and ignores the ones
        that only record what happened (``playback_events``, ``state``,
        ``scan_issues``). It is a handful of aggregate queries, far cheaper than
        the rebuild it avoids.
        """
        connection = self.connect()
        # `SUM(mtime_ns)` overflows a 64-bit integer on a library this size, so the
        # mtime contributes as a max plus a bounded residue sum: together they
        # change when any file is re-probed, without the overflow.
        media = connection.execute(
            "SELECT COUNT(*), COALESCE(MAX(mtime_ns), 0), "
            "COALESCE(SUM(mtime_ns % 1000003), 0), "
            "COALESCE(SUM(size_bytes), 0), COALESCE(SUM(disabled), 0), "
            "COALESCE(SUM(contains_multiple_spots), 0), "
            "COALESCE(SUM(LENGTH(conformed_sig)), 0) FROM media"
        ).fetchone()
        tags = connection.execute(
            "SELECT COUNT(*), COALESCE(SUM(LENGTH(subject)), 0), "
            "COALESCE(SUM(LENGTH(position)), 0) FROM asset_tags"
        ).fetchone()
        airings = connection.execute(
            "SELECT COUNT(*), COALESCE(MAX(start_ms), 0) FROM airings"
        ).fetchone()
        return (tuple(media), tuple(tags), tuple(airings))


BUMP_POSITION_RE = re.compile(
    r"(?:^|[^a-z])(into|out|next|after|any|bumper|return|stay)(?:[^a-z]|$)", re.IGNORECASE
)
"""Filename conventions people actually use, e.g. ``athf-into-03.mp4``."""

_BUMP_POSITION_ALIASES = {
    "into": "INTO",
    "out": "OUT",
    "next": "NEXT",
    "after": "AFTER",
    "any": "ANY",
    "bumper": "ANY",
    "return": "OUT",
    "stay": "INTO",
}


def _position_from_name(stem: str) -> str | None:
    match = BUMP_POSITION_RE.search(stem)
    if not match:
        return None
    return _BUMP_POSITION_ALIASES.get(match.group(1).lower())


def _era_from_path(path: Path) -> int | None:
    """Last year folder found in the path's directories (year folders win).

    Only a directory named exactly as a year counts. A show folder such as
    ``sealab-2021`` contains a year-shaped token but is not an era, and treating
    it as one put every card for that show outside the channel's era window.
    """
    for part in reversed(path.parts[:-1]):
        if re.fullmatch(r"(19[5-9]\d|20[0-4]\d)", part):
            return int(part)
    return None


def derived_key(asset_key: str) -> str:
    """Filename stem for an asset's composited copy (``show:s01e001`` -> a file)."""
    return asset_key.replace(":", "_")


def _derived_for(root: Path | None, asset_key: str) -> Path | None:
    """The composited copy for *asset_key*, if one has been made."""
    if root is None:
        return None
    stem = derived_key(asset_key)
    for suffix in (".mkv", ".mp4"):
        candidate = root / f"{stem}{suffix}"
        if candidate.is_file():
            return candidate
    return None


def _walk_media(root: Path, *, skip_dirs: frozenset[str] = frozenset()) -> Iterator[Path]:
    for path in sorted(root.rglob("*")):
        if skip_dirs and any(part in skip_dirs for part in path.relative_to(root).parts[:-1]):
            continue
        if is_media_name(path.name):
            yield path


def build_show_folders(media_root: Path, show_ids: Iterable[str]) -> dict[str, Path]:
    base = Path(media_root) / "shows"
    return {show_id: base / show_id for show_id in show_ids}


def catalog_path(data_dir: Path) -> Path:
    return Path(data_dir) / "catalog.sqlite"


def summarise_by_show(catalog: Catalog) -> dict[str, int]:
    rows = catalog.connect().execute(
        "SELECT show_id, COUNT(*) AS n FROM media WHERE kind='episode' GROUP BY show_id"
    )
    return {row["show_id"]: row["n"] for row in rows}


def show_folder_for(media_root: Path, folder: str) -> Path:
    path = Path(folder)
    return path if path.is_absolute() else Path(media_root) / path


__all__ = [
    "Catalog",
    "SCHEMA_VERSION",
    "ScanReport",
    "build_show_folders",
    "catalog_path",
    "show_folder_for",
    "summarise_by_show",
]
