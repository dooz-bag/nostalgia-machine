"""The end-to-end build: scan → plan → emit.

Both the CLI and the web UI call into here, so there is exactly one code path that
can produce a playout file. Anything that "just changes one thing" goes through
:func:`build` again, which is what keeps regeneration reproducible.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable

from .catalog import Catalog, ScanReport
from .deploy import (
    LAST_NAME,
    Deploy,
    Roots,
    fingerprint,
    intervals,
    live_day_for,
    plan_switch,
    save_request,
)
from .config import ChannelRef, DayConfig, RootConfig, load_channels, load_config
from .emit import (
    EmitPaths,
    lineup_entry,
    prune_playouts,
    set_channel_timezone,
    set_path_mapping,
    write_channel_config,
    write_guide,
    write_lineup,
    write_playout,
)
from .grid import GridError, build_day, day_bounds_ms, is_dst_transition_day
from .mergebreaks import MergedRun, merge_plan, prune_merged
from .plan import Plan, PlanContext, PlanError, PlannedItem, build_plan
from .paths import Paths
from .playback import schedule_rows, write_schedule_map
from .skip import (
    OverrideFile,
    load_overrides,
    mark_used,
    pending_for,
    prune,
)
from .rotation import cycle_length


class BuildError(RuntimeError):
    pass


@dataclass
class BuildResult:
    plans: list[Plan] = field(default_factory=list)
    playout_files: list[Path] = field(default_factory=list)
    xmltv_files: list[Path] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    fallbacks: int = 0
    fallback_reasons: list[str] = field(default_factory=list)
    lineup: Path | None = None
    merged_runs: int = 0
    """Break runs written as one file, and ``merged_items`` how many items they hold."""
    merged_items: int = 0
    pending: bool = False
    """True when this build was staged rather than written live."""


def watermark_card_path(paths: Paths) -> Path:
    """Folder holding the rendered mark card.

    Deliberately under ``media/`` rather than ``data/``: the streamer only mounts
    the media tree, so a card in ``data/`` is written by the scheduler and then
    invisible to the process that has to composite it -- which showed up as
    ``/app/data/watermark.png: No such file or directory`` and every episode
    silently replaced by black. It is not catalogued because the scanner only
    walks the shows/bumps/commercials/idents roots.
    """
    return paths.derived_root


def _overlay_layer(config: RootConfig, paths: Paths) -> dict | None:
    """Build the playout ``graphics`` layer, or ``None`` when not in overlay mode.

    The card is rendered lazily and cached under ``media/derived/``, which is the
    one tree the streamer is guaranteed to have mounted.
    """
    from .watermark import WatermarkError, card_asset, graphics_layer, look_from_config

    if config.watermark.mode != "overlay":
        return None
    look = look_from_config(config.watermark)
    try:
        card = card_asset(
            look,
            width=config.encoding.width,
            height=config.encoding.height,
            ffmpeg=config.channel.ffmpeg_path,
            # The *folder*, not its parent: taking `.parent` wrote the card into
            # the media root, which is read-only in the container.
            cache_dir=watermark_card_path(paths),
        )
    except WatermarkError:
        return None
    return graphics_layer(
        look,
        path=str(paths.saw(card)).replace("\\", "/"),
    )


#: Strings the streamer binary must contain for an overlay layer to be honoured.
#: These are the serde field names from ``GraphicsLayer`` in ersatztv-playout; if
#: a future build drops the field, the layer is ignored *silently* and the mark
#: just stops appearing -- so it is worth detecting rather than discovering later.
OVERLAY_BINARY_MARKERS = ("within_source_content", "opacity_percent", "bottom_right")


def streamer_supports_overlay(*, binary: Path | None = None, container: str | None = None) -> bool | None:
    """Whether the streamer knows about graphics layers.

    Checks a host binary when there is one, else greps the binary inside a running
    container -- which is the normal case here, because ErsatzTV only runs as a
    container on Windows.

    Returns ``None`` when it cannot be determined (no binary, unreadable, container
    not running), so the caller warns rather than claiming a false pass.
    """
    if container:
        return _container_supports_overlay(container)
    if binary is None or not binary.is_file():
        return None
    try:
        blob = binary.read_bytes()
    except OSError:
        return None
    return all(marker.encode() in blob for marker in OVERLAY_BINARY_MARKERS)


def _container_supports_overlay(container: str) -> bool | None:
    import subprocess

    found = 0
    for marker in OVERLAY_BINARY_MARKERS:
        try:
            result = subprocess.run(
                # `docker exec` has no -T (that is `compose exec`); -i is not
                # needed for a non-interactive grep.
                ["docker", "exec", container, "sh", "-c",
                 f'grep -qc "{marker}" /app/ersatztv-channel 2>/dev/null'],
                capture_output=True, text=True, timeout=20, check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if result.returncode == 0:
            found += 1
    if found == 0:
        # Either the support is absent or the container is not reachable. Both
        # mean "cannot confirm", which is a warning, not a pass.
        return None
    return found == len(OVERLAY_BINARY_MARKERS)


def _watermark_findings(config: RootConfig, paths: Paths) -> list[tuple[str, str, str]]:
    """Report whether the configured watermark mode can actually work."""
    findings: list[tuple[str, str, str]] = []
    config_wm = config.watermark
    if config_wm.mode == "none":
        return findings

    from .watermark import WANTED_FONT, resolve_mark_font

    resolved = resolve_mark_font(config_wm.font)
    if resolved is None:
        findings.append(
            (
                "error",
                "watermark",
                f"no usable font for {config_wm.font!r}; the mark cannot be rendered",
            )
        )
    elif config_wm.font == WANTED_FONT and resolved.name.lower() != WANTED_FONT.lower().replace(
        " ", ""
    ):
        # Not an error: the chain deliberately falls back. Saying which face is
        # actually in use is what lets the owner notice a boxy-looking mark.
        findings.append(
            (
                "ok",
                "watermark",
                f"{WANTED_FONT} not installed; using {resolved.name} "
                f"condensed by {config_wm.condense:g}",
            )
        )
    else:
        findings.append(("ok", "watermark", f"font {resolved.name}"))

    if not any(show.enable for show in config.shows.values()):
        findings.append(("warn", "watermark", "no shows are enabled; nothing to mark"))

    if config_wm.mode == "overlay":
        binary = _streamer_binary(paths)
        # Inside the scheduler container the Docker CLI is not available, so the
        # generic "cannot confirm" warning is the honest answer there.
        container = os.environ.get("NOSTALGIA_STREAMER_CONTAINER")
        supported = streamer_supports_overlay(binary=binary, container=container)
        if supported is True:
            findings.append(
                ("ok", "watermark", "streamer composited per item (overlay mode)")
            )
        elif supported is False:
            findings.append(
                (
                    "error",
                    "watermark",
                    "overlay mode, but this streamer build has no graphics support; "
                    "the mark will be silently ignored -- use mode: burn",
                )
            )
        else:
            findings.append(
                (
                    "warn",
                    "watermark",
                    "overlay mode; cannot inspect the streamer binary to confirm it "
                    "honours graphics layers (burn mode does not depend on it)",
                )
            )
    else:
        card = watermark_card_path(paths)
        cached = list(card.glob("*.mkv")) if card.is_dir() else []
        if cached:
            findings.append(
                ("ok", "watermark", f"burn mode; {len(cached)} composited episode(s) cached")
            )
        else:
            findings.append(
                (
                    "warn",
                    "watermark",
                    "burn mode; no composited episodes yet -- run 'nostalgia watermark --apply'",
                )
            )
    return findings


def _streamer_binary(paths: Paths) -> Path | None:
    """The ErsatzTV executable, host-side (Docker or native), if we can find it."""
    candidates = [paths.root / "ersatztv" / "ersatztv.exe", paths.root / "ersatztv" / "ersatztv"]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def break_budget_summary(config: RootConfig, catalog: Catalog) -> dict:
    """How much of the day is break, and how much of that is actual commercials.

    The two figures differ and are easy to conflate. ``break`` is arithmetic
    (``slot - episode``, which is what templates divide); ``ad`` is what a real
    plan actually spends on spots, the rest going to bumps. Reporting only the
    first invites the reading "27% of my channel is commercials!" when the spots
    are in fact ~14 min/hour and the remainder is [adult swim]'s own continuity,
    which was a signature rather than overhead.

    The ad figures cost one day's planning, which is fine for a diagnostic and is
    the only way to be exact: pod filling is a subset-sum over real ragged
    durations, not a multiplication.
    """
    from .grid import build_day
    from .rotation import build_rings, select as _select
    from .schedule import PlayCounts, assign_day

    day = config.channel.on_air_date or date.today()
    while day.weekday() >= 5:
        day += timedelta(days=1)

    day_config = day_config_for(config, day)
    slots = build_day(day, day_config, config.channel.grid)
    schedule = assign_day(slots, day_config, config, day)

    orders = {show_id: show.order for show_id, show in config.shows.items()}
    rings = build_rings(catalog.episodes(), orders, seed_salt=config.channel.name)
    if not rings:
        return {}

    break_ms = 0
    episode_ms = 0
    counts = PlayCounts(config)
    for assigned in schedule.slots:
        ring = rings.get(assigned.show_id)
        if ring is None or not ring.episodes:
            continue
        try:
            episode = _select(
                ring,
                day=day,
                anchor=config.channel.grid.anchor,
                slots_per_day=max(1, assigned.of_same_show),
                slot_in_day=assigned.slot_in_day,
                cumulative=counts.plays_before(assigned.show_id, config.channel.grid.anchor),
            )
        except Exception:  # noqa: BLE001 - a summary must never fail a build
            continue
        episode_ms += episode.duration_ms
        break_ms += max(0, assigned.slot.length_ms - episode.duration_ms)

    day_ms = sum(slot.length_ms for slot in slots)
    if not day_ms:
        return {}
    hours = day_ms / 3_600_000

    summary = {
        "day": day,
        "slots": len(slots),
        "episode_minutes": episode_ms / 60_000,
        "break_minutes": break_ms / 60_000,
        "break_percent": break_ms / day_ms * 100,
        "break_per_hour": break_ms / 60_000 / hours,
    }

    # Ad-only figures need a real plan: pod filling is a subset-sum over ragged
    # durations, so it cannot be derived arithmetically.
    try:
        from .plan import PlanContext, build_plan

        context = PlanContext.load(config, catalog)
        plan = build_plan(day, day_config, context, allow_generated=False)
    except Exception:  # noqa: BLE001 - the arithmetic figures still stand alone
        return summary

    for kind in ("ad", "bump"):
        total = sum(item.duration_ms for item in plan.items if item.kind == kind)
        summary[f"{kind}_minutes"] = total / 60_000
        summary[f"{kind}_per_hour"] = total / 60_000 / hours
    return summary


def conform_tools(explicit: str | None = None) -> tuple[str | None, str | None]:
    """``(ffmpeg, ffprobe)`` for the conform and merge steps."""
    from .conform import find_tools

    return find_tools(explicit)


def conform_params(config: RootConfig):
    """The conform recipe this config asks for.

    Built from the *encoding* settings, so the library is conformed to the same
    frame the streamer outputs. A mismatch would leave the streamer rescaling every
    spot, which is the work conforming exists to remove.
    """
    from .conform import ConformParams

    return ConformParams(
        width=config.encoding.width,
        height=config.encoding.height,
        dip_ms=config.ads.dip_ms,
    )


@dataclass
class ConformReport:
    done: int = 0
    skipped: int = 0
    failed: list[tuple[str, str]] = field(default_factory=list)
    silent: list[str] = field(default_factory=list)


def conform_library(
    config: RootConfig,
    catalog: Catalog,
    paths: Paths,
    *,
    kinds: tuple[str, ...] = ("ad", "bump"),
    jobs: int = 3,
    limit: int | None = None,
    force: bool = False,
    disable_silent: bool = True,
    on_result=None,
) -> ConformReport:
    """Conform every file that is not already up to date, and record the copies.

    Resumable by construction: a file is skipped when its recorded recipe matches and
    the copy is on disk, so an interrupted run picks up where it stopped and a config
    change (the dip length, the frame size) re-conforms exactly what it affects.
    """
    from .conform import conform_many

    params = conform_params(config)
    ffmpeg, ffprobe = conform_tools(config.channel.ffmpeg_path)
    if not ffmpeg or not ffprobe:
        raise BuildError("conform needs ffmpeg and ffprobe on PATH (or channel.ffmpeg_path)")

    signature = params.signature()
    if force:
        queue = [
            {"key": a.key, "kind": a.kind, "path": a.path}
            for a in catalog.assets(kinds)
        ]
    else:
        queue = catalog.conform_queue(kinds, signature)
    if limit:
        queue = queue[:limit]

    report = ConformReport(skipped=0)
    if not queue:
        return report

    def record(result, done, total):
        if result.ok and result.path is not None:
            catalog.set_conformed(result.key, result.path, result.duration_ms, result.signature)
            report.done += 1
        elif result.silent:
            report.silent.append(result.key)
            catalog.clear_conformed(result.key)
            if disable_silent:
                catalog.set_disabled(result.key, True)
        else:
            report.failed.append((result.key, result.note))
        if on_result:
            on_result(result, done, total)

    conform_many(
        queue,
        out_root=paths.conformed_root,
        params=params,
        ffmpeg=ffmpeg,
        ffprobe=ffprobe,
        workers=jobs,
        on_result=record,
    )
    return report


def _is_video(path: Path) -> bool:
    from .probe import VIDEO_EXTENSIONS

    return path.is_file() and path.suffix.lower() in VIDEO_EXTENSIONS


def _now_ms() -> int:
    """Wall clock in epoch ms, in one place so tests can freeze it."""
    return int(time.time() * 1000)


def day_config_for(config: RootConfig, day: date) -> DayConfig:
    """Pick the day file that covers *day*."""
    weekday = day.strftime("%a").lower()[:3]
    for entry in config.days:
        if weekday in entry.days:
            return entry
    if config.days:
        return config.days[0]
    raise BuildError("no day configuration found")


def scan(
    config: RootConfig,
    catalog: Catalog,
    paths: Paths,
    *,
    ffprobe_path: str | None = None,
    force: bool = False,
    write_sidecars: bool = False,
    detect_burned_in: bool | None = None,
    detect_spots: bool = False,
) -> ScanReport:
    """Scan every configured media root into the catalog.

    ``detect_burned_in`` defaults to the config's ``skip_when_burned_in`` but only
    when the watermark is actually in use: examining every episode costs several
    ffmpeg seeks each, and it is pointless when no mark will ever be drawn. An
    explicit value overrides the guess, so ``scan --detect-marks`` works even with
    the watermark currently off.
    """
    if detect_burned_in is None:
        detect_burned_in = (
            config.watermark.enabled and config.watermark.skip_when_burned_in
        )
    show_folders = {}
    for show_id, show in config.shows.items():
        folder = Path(show.folder)
        show_folders[show_id] = folder if folder.is_absolute() else paths.media_root / folder

    return catalog.scan(
        media_root=paths.media_root,
        show_folders=show_folders,
        bump_root=paths.bumps_root,
        ad_root=paths.commercials_root,
        ident_root=paths.idents_root,
        extra_root=paths.extras_root,
        ffprobe_path=ffprobe_path or config.channel.ffmpeg_path,
        force=force,
        write_sidecars=write_sidecars,
        # Composited watermark copies, when burn mode has produced any.
        derived_root=paths.watermark_root,
        detect_burned_in=detect_burned_in,
        ffmpeg_path=config.channel.ffmpeg_path,
        detect_spots=detect_spots,
        # The longest pod the channel actually books. A spot longer than this can
        # never play whole, which is the only honest multi-spot signal available.
        longest_pod_ms=max(
            (target.seconds * 1000 for target in config.ads.pod_targets),
            default=90_000,
        ),
    )


def _catch_up_previous_day(catalog: Catalog, paths: Paths, day: date, *, now_ms: int) -> int:
    """Backfill the previous day's episode airings from the playout it left behind.

    Airings are recorded while a day is in the build horizon: each emit records
    what has finished by then. The last emit before midnight leaves the rest of
    the evening unrecorded, and the next morning that day is no longer built,
    so its tail is lost. ``last_episode_airings(before midnight)`` then returns
    the last *recorded* episode, the walk resumes from there, and the new day
    replays the unrecorded tail -- Home Movies S04E07 aired at 22:17 on Dec 31
    and again at 01:17 on Jan 1.

    The previous day's playout JSON is still on disk at this point (this build
    prunes it only after writing the new files), and it is the record of what
    the evening was scheduled to air. Only finished episode items that fall in
    that day are written, with the same ``-ep1`` row shape the day's own build
    would have produced; ``INSERT OR IGNORE`` keeps what is already recorded and
    nothing is deleted.
    """
    previous = day - timedelta(days=1)
    candidates = sorted(paths.playout_dir.glob(f"{previous:%Y%m%d}T*.json"))
    if not candidates:
        return 0
    try:
        document = json.loads(candidates[-1].read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return 0

    lookup: dict[str, str] = {}
    by_name: dict[str, list[str]] = {}
    for key, path in catalog.connect().execute(
        "select key, path from media where kind='episode'"
    ):
        lookup[str(path)] = key
        by_name.setdefault(Path(str(path)).name, []).append(key)

    items = []
    for entry in document.get("items") or []:
        item_id = str(entry.get("id", ""))
        if not item_id.endswith("-ep1"):
            continue
        source = entry.get("source") or {}
        path = str(source.get("path") or "")
        if "shows" not in Path(path).parts:
            continue
        key = lookup.get(path)
        if key is None:
            named = by_name.get(Path(path).name, [])
            if len(named) != 1:
                continue
            key = named[0]
        try:
            start_ms = int(datetime.fromisoformat(str(entry["start"])).timestamp() * 1000)
            end_ms = int(datetime.fromisoformat(str(entry["finish"])).timestamp() * 1000)
        except (KeyError, ValueError):
            continue
        if end_ms > now_ms:
            continue
        items.append(
            _AiringsRow(
                item_id=item_id, asset_key=key, start_ms=start_ms, end_ms=end_ms
            )
        )
    if not items:
        return 0
    return catalog.record_episode_airings(previous, items)


@dataclass(frozen=True, slots=True)
class _AiringsRow:
    """The three fields ``record_episode_airings`` reads, plus the id."""

    item_id: str
    asset_key: str
    start_ms: int
    end_ms: int


def _splice_alerts(plan: Plan, config: RootConfig, paths: Paths) -> int:
    """Insert any pending alert into *plan*, at the next natural boundary.

    The streamer spawns one ffmpeg per item and re-reads the playout only when
    that ffmpeg exits, so an alert can never interrupt what is on air. It goes in
    at the end of the current item, which is the earliest honest moment.

    The alert is a real file under ``media/derived/alerts``, so it is spliced in as
    an ordinary item rather than a graphics layer: the streamer only mounts the
    media tree, and a lavfi item cannot carry a per-item overlay.
    """
    from .alerts import TICKER_PERIOD_MS, prune_pending

    state_path = paths.alerts_state
    if not state_path.is_file():
        return 0
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return 0

    if not (state.get("pending") or []):
        return 0

    now_ms = _now_ms()
    horizon_ms = now_ms + config.alerts.max_age_minutes * 60_000
    # Entries whose window has closed can never be spliced again; drop them even
    # when nothing is inserted this pass, or they keep the scheduler loop emitting
    # forever (and every emit re-plans the rest of today).
    pruned = prune_pending(state, now_ms, config.alerts.duration_seconds)
    pending = state.get("pending") or []
    if not pending:
        state_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
        return 0

    inserted = 0
    live: list[dict] = []
    for entry in pending:
        path = Path(entry.get("path", ""))
        start_ms = int(entry.get("start_ms", 0))
        # Keep the entry until its moment has passed. `emit` rebuilds the whole day
        # from scratch, so clearing the list here would drop the alert on the next
        # rebuild -- it has to stay pending and be re-spliced every time.
        live.append(entry)
        if not path.is_file():
            continue
        if start_ms > horizon_ms:
            continue
        # Only the day the alert belongs to. Every day in the horizon has an
        # item boundary after *start_ms*, so without this guard an alert that
        # is still pending while the horizon is rebuilt would also be spliced
        # at midnight of the following days (for a ticker bar: a stray layer
        # window at 00:00 tomorrow).
        if not (plan.day_start_ms <= start_ms < plan.day_end_ms):
            continue
        # The earliest boundary at or after the alert's start.
        boundary = next(
            (item.end_ms for item in plan.items if item.end_ms >= start_ms), None
        )
        if boundary is None:
            continue
        style = entry.get("style", "eas")
        duration_ms = int(
            entry.get("duration_ms") or config.alerts.duration_seconds * 1000
        )
        if boundary + duration_ms > plan.day_end_ms:
            continue
        # Remember when the window actually closes: the boundary can be a whole
        # episode after start_ms, and prune_pending must keep the entry alive
        # until it has actually aired.
        entry["window_end_ms"] = boundary + duration_ms
        if style == "ticker":
            # An advisory never interrupts the show: the bar is a graphics layer
            # the streamer composites over whatever is playing, so the only
            # change is which items carry the layer. Every item overlapping the
            # window gets it, all phased to the same wall-clock moment, so the
            # bar stays up across an item boundary.
            phase_ms = boundary % TICKER_PERIOD_MS
            plan.items = [
                replace(
                    item,
                    ticker=str(path),
                    ticker_phase_ms=phase_ms,
                    ticker_hold_ms=duration_ms,
                )
                if item.end_ms > boundary and item.start_ms < boundary + duration_ms
                else item
                for item in plan.items
            ]
            inserted += 1
            continue
        alert_item = PlannedItem(
            item_id=f"{plan.day:%Y%m%d}-alert-{inserted:02d}",
            kind="alert",
            start_ms=boundary,
            end_ms=boundary + duration_ms,
            asset_key=f"alert:{entry.get('key', 'unknown')}",
            path=str(path),
            title=entry.get("headline", "Emergency Alert"),
            subtitle=entry.get("area", ""),
            note="JMA bulletin relayed as EAS",
            # In the guide as well as on screen. The whole point of emitting both
            # from one object is that they cannot disagree, and an alert that
            # pre-empts a programme is exactly the kind of thing a viewer looks up.
            guide=True,
        )
        # Shift everything at or after the boundary, so nothing overlaps and the
        # guide keeps agreeing with the screen. `PlannedItem` is frozen, so the
        # list is rebuilt rather than mutated in place.
        shifted: list[PlannedItem] = []
        for item in plan.items:
            if item.start_ms >= boundary:
                shifted.append(
                    replace(
                        item,
                        start_ms=item.start_ms + duration_ms,
                        end_ms=item.end_ms + duration_ms,
                    )
                )
            else:
                shifted.append(item)
        shifted.append(alert_item)
        shifted.sort(key=lambda item: item.start_ms)
        plan.items = shifted
        inserted += 1

    if inserted or pruned:
        # Only drop entries whose moment has passed; the rest stay pending so the
        # next rebuild splices them again.
        state["pending"] = live
        state_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    return inserted


def build(
    config: RootConfig,
    catalog: Catalog,
    paths: Paths,
    *,
    start: date | None = None,
    days: int | None = None,
    emit: bool = True,
    ignore_cooldowns: bool = False,
    allow_generated: bool | None = None,
    use_skips: bool = True,
    deploy: bool = False,
    progress: Callable[[str], None] | None = None,
) -> BuildResult:
    """Build and (optionally) write playout + XMLTV for a run of days.

    ``use_skips`` applies pending "skip this programme" overrides from
    ``data/skips.json``. They are consumed as they are planned, so a skip fires
    once and the schedule returns to normal behind it.

    ``deploy`` stages the result in ``playout/pending`` instead of writing it live,
    so the schedule on air is untouched until someone launches it. The lineup file
    is not rewritten and merged files are not pruned in that mode: both describe or
    serve what is *live*, which a stage does not change.
    """
    set_channel_timezone(config.channel.grid.timezone)
    # Inside Docker the mounts do not mirror the repo, so emitted media paths are
    # remapped to what the streamer will actually see. Identity when unset.
    set_path_mapping(
        paths.root,
        __import__("os").environ.get("NOSTALGIA_CONTAINER_ROOT") or None,
    )
    paths.ensure_runtime_dirs()

    start_day = start or config.channel.on_air_date or date.today()
    horizon = days if days is not None else config.channel.horizon_days

    # Never plan over a day that has already been on air. Rebuilding the day in
    # progress is not harmful on its own -- the streamer is already serving that
    # document -- but every rebuild re-derives the day from "what has aired", and
    # if the elapsed part of the day is rewritten by that derivation the walk
    # position moves and episodes come back early. Planning from tomorrow keeps
    # the day on air stable; `record_day_airings` additionally refuses to rewrite
    # elapsed history for the one case that remains, a day rebuilt on the same
    # calendar date it started.
    if start is None:
        today = date.today()
        if start_day < today:
            start_day = today

    # Cards rendered by `nostalgia bumps` live in the media tree, so a build picks
    # them up without needing a separate scan in between.
    if allow_generated is not False and config.bumps.generated.enabled:
        catalog.register_generated(
            paths.generated_bumps_root,
            ffprobe_path=config.channel.ffmpeg_path,
        )

    context = PlanContext.load(
        config,
        catalog,
        config_dir=paths.config_dir,
        media_root=paths.channel_media_root,
        generated_dir=paths.generated_bumps_root,
    )
    if not context.rings:
        raise BuildError(
            "no episodes are catalogued. Run 'nostalgia scan' after putting media "
            "in media/shows/<show-id>/"
        )

    result = BuildResult(pending=deploy)
    merged_dir = paths.breaks_root
    kept_merged: set[Path] = set()
    roots = Roots.of(
        paths.playout_dir,
        paths.xmltv_dir,
        pending_xmltv_dir=paths.pending_xmltv_dir,
    )
    emit_paths = roots.pending if deploy else roots.live
    # Overlay mode only. Burn mode already replaced the paths during scan, so a
    # layer here would double the mark; `plan.watermark_rule` enforces that.
    watermark_layer = _overlay_layer(config, paths)

    # Read once: every day in the horizon is planned from the same set of pending
    # clicks, and the file is only rewritten after the whole run succeeds.
    overrides = load_overrides(paths.skips) if use_skips else OverrideFile()
    applied: dict = {}
    last_episodes: dict[str, str] = {}

    for offset in range(horizon):
        day = start_day + timedelta(days=offset)
        if offset == 0:
            day_start, _ = day_bounds_ms(day, config.channel.grid)
            # The evening before this day may have aired after its last emit, so
            # its tail was never recorded. Backfill it from the playout file it
            # left behind before taking the walk's anchor from the history.
            backfilled = _catch_up_previous_day(catalog, paths, day, now_ms=_now_ms())
            if backfilled:
                result.warnings.append(
                    f"{day}: recorded {backfilled} episode airing(s) from "
                    f"{(day - timedelta(days=1)).isoformat()}'s playout tail"
                )
            aired = catalog.last_episode_airings(before_ms=day_start)
            starts = {
                entry.show_id: entry.start_date
                for entry in config.programming.lineup
                if entry.start_date is not None and entry.start_date <= day
            }
            last_episodes = {
                show_id: key
                for show_id, (key, started_ms) in aired.items()
                if (
                    show_id not in starts
                    or started_ms >= day_bounds_ms(
                        starts[show_id], config.channel.grid
                    )[0]
                )
            }
        for entry in config.programming.lineup:
            if entry.start_date == day:
                # A newly chosen start point takes effect on its configured day,
                # irrespective of older episodes in the airing history.
                last_episodes.pop(entry.show_id, None)

        if progress is not None:
            progress(f"Planning day {offset + 1} of {horizon}: {day.isoformat()}")
        day_config = day_config_for(config, day)
        pending = pending_for(overrides, day)
        # What this broadcast day has already aired. A rebuild resumes each show's
        # walk from its last aired episode, but that is a position within one walk
        # *order*: change the order -- the web page's dropdown does exactly that --
        # and the same episode maps to a different index, so the walk replays the
        # part of the day it has already covered. Excluding those keys makes the
        # rebuild fill the remaining slots with unwatched episodes instead.
        day_start_ms, day_end_ms = day_bounds_ms(day, config.channel.grid)
        already_aired = catalog.episodes_aired_between(
            day_start_ms, min(_now_ms(), day_end_ms)
        )
        # How many of each show's slots fall in the already-elapsed part of today.
        # The rebuild replays the past slots from the same walk, and only the
        # *upcoming* slots may skip an excluded episode: counting the elapsed
        # ones as skips too is what dragged the whole rotation forward on every
        # 6-hour rebuild (Venture Bros came round every 3-4 days instead of 9).
        elapsed_by_show: dict[str, int] = {}
        for key in already_aired:
            show_id, separator, _ = key.partition(":")
            if separator:
                elapsed_by_show[show_id] = elapsed_by_show.get(show_id, 0) + 1
        try:
            plan = build_plan(
                day,
                day_config,
                context,
                ignore_cooldowns=ignore_cooldowns,
                allow_generated=allow_generated,
                skips=pending,
                last_episodes=last_episodes,
                exclude_episodes=already_aired,
                elapsed_by_show=elapsed_by_show,
            )
        except (PlanError, GridError) as exc:
            raise BuildError(f"{day}: {exc}") from exc
        if pending:
            applied.update(
                {f"{day.isoformat()}#{index}": skip for index, skip in pending.items()}
            )

        result.plans.append(plan)
        for item in sorted(plan.items, key=lambda scheduled: scheduled.start_ms):
            if item.kind == "episode":
                show_id, separator, _ = item.asset_key.partition(":")
                if separator:
                    last_episodes[show_id] = item.asset_key
        result.warnings.extend(plan.warnings)
        if config.alerts.enabled:
            spliced = _splice_alerts(plan, config, paths)
            if spliced:
                result.warnings.append(
                    f"{day}: {spliced} emergency alert(s) spliced into the schedule"
                )
        result.fallbacks += len(plan.bump_fallbacks)
        result.fallback_reasons.extend(plan.bump_fallback_reasons)

        # Record what has actually aired, which is what the commercials page reads
        # and what seeds tomorrow's cooldowns. Only items that have *finished* by
        # "now" go in: a spot scheduled for 41:00 is tomorrow afternoon, and the
        # episode on screen is not history until its end time passes. The cutoff
        # also tells the function which rows are history, so a rebuild replaces
        # the rest of the day (and the item in progress) without rewriting what
        # has played.
        cutoff = _now_ms()
        catalog.record_day_airings(
            day,
            [item for item in plan.items if item.end_ms <= cutoff],
            elapsed_before_ms=cutoff,
        )

        if emit:
            if progress is not None:
                progress(f"Writing day {offset + 1} of {horizon}: {day.isoformat()}")
            runs: list[MergedRun] = []
            if config.ads.merge_breaks:
                runs, merge_warnings = merge_plan(
                    plan,
                    merged_dir,
                    ffmpeg=conform_tools()[0],
                    max_ms=config.ads.merge_max_minutes * 60_000,
                )
                result.warnings.extend(merge_warnings)
                kept_merged.update(run.path for run in runs)
                result.merged_runs += len(runs)
                result.merged_items += sum(run.count for run in runs)
            result.playout_files.append(
                write_playout(
                    plan, emit_paths, watermark_layer=watermark_layer, merged=runs
                )
            )

    if emit:
        map_name = "rotation-map.pending.json" if deploy else "rotation-map.json"
        write_schedule_map(paths.data_dir / map_name, schedule_rows(result.plans))
        if progress is not None:
            progress("Writing the guide and finalizing the schedule")
        # Every playout was just rewritten, so `kept_merged` is the complete set of
        # joined files anything still refers to; the rest are stale. A staged build
        # leaves the live playout in place, and that file may still name some of
        # these, so pruning would delete a file the stream is using.
        if not deploy:
            prune_merged(merged_dir, kept_merged)
        # One guide for the whole horizon. Writing it per day overwrote the same
        # file each time, so only the *last* day survived -- the stream served,
        # but the schedule started 48 hours in the future and a player showed an
        # empty guide.
        result.xmltv_files.append(
            write_guide(result.plans, emit_paths, channel_name=config.channel.name)
        )
        # Drop playouts for days outside the horizon. Without this a file written
        # once stays forever: the streamer keeps serving a day whose plan has since
        # been rebuilt with a fix, so the channel plays the old, broken version and
        # nothing on disk says why. Pruning is what makes "rebuild" mean rebuilt.
        prune_playouts(emit_paths, keep_days=[plan.day for plan in result.plans])
        if deploy:
            # Written last: its presence is what makes the staging folder a deploy
            # the pages will offer to launch.
            save_request(
                roots,
                Deploy(
                    staged_at_ms=_now_ms(),
                    switch_at_ms=_switch_for(roots),
                    days=tuple(plan.day.isoformat() for plan in result.plans),
                    fingerprint=fingerprint(config),
                ),
            )
        if not deploy:
            # The lineup is the streamer's own configuration and describes what is
            # live, so a staged build leaves it alone until the launch.
            result.lineup = write_project_lineup(config, paths)

        # Only now are the clicks consumed. If any day failed to plan, the build
        # raised above and every override is still pending -- which is correct: the
        # channel is still serving the old playout, so the skip has not happened.
        mark_used(paths.skips, {index: skip for index, skip in applied.items()})
        prune(paths.skips, before=start_day)

    return result


def channel_paths(root_paths: Paths, ref: ChannelRef) -> Paths:
    """The :class:`Paths` view for one registry entry.

    The root channel keeps the historical layout (``config/``, ``data/``,
    ``playout/``); a secondary channel gets its own config, data and playout
    folders while sharing the show library, lineup and XMLTV folder.
    """
    if ref.config_dir.resolve() == root_paths.root_config_dir.resolve():
        return root_paths.for_channel(None)
    return root_paths.for_channel(ref.id, config_dir=ref.config_dir)


def write_project_lineup(config: RootConfig, paths: Paths) -> Path:
    """Write this channel's ``channel.json`` and the shared ``lineup.json``.

    The lineup lists every enabled channel in the registry, so building one
    channel never drops the other from the streamer's playlist.
    """
    entries: list[dict] = []
    for ref in load_channels(paths.root_config_dir):
        if not ref.enabled:
            continue
        ref_paths = channel_paths(paths, ref)
        write_channel_config(
            EmitPaths(ref_paths.playout_dir, ref_paths.xmltv_dir),
            channel_number=ref.config.channel.number,
            width=ref.config.encoding.width,
            height=ref.config.encoding.height,
            bitrate_kbps=ref.config.encoding.bitrate_kbps,
            audio_bitrate_kbps=ref.config.encoding.audio_bitrate_kbps,
            config_dir=paths.ersatztv_dir,
            accel=ref.config.encoding.accel,
        )
        entries.append(
            lineup_entry(
                channel_number=ref.config.channel.number,
                channel_name=ref.config.channel.name,
                tvg_id=ref.config.channel.tvg_id,
                channel_config_path=f"./channels/{ref.config.channel.number}/channel.json",
                logo=ref.config.channel.logo,
                group=ref.config.channel.group,
            )
        )
    hls_dir = paths.root / "hls"
    return write_lineup(
        channels=entries,
        output_folder=str(paths.saw(hls_dir)).replace("\\", "/"),
        xmltv_folder=str(paths.saw(paths.xmltv_dir)).replace("\\", "/"),
        config_dir=paths.ersatztv_dir,
    )


def build_all(
    root_paths: Paths,
    *,
    start: date | None = None,
    days: int | None = None,
    emit: bool = True,
    deploy: bool = False,
    progress: Callable[[str], None] | None = None,
) -> dict[str, BuildResult]:
    """Build every enabled channel in the registry."""
    results: dict[str, BuildResult] = {}
    for ref in load_channels(root_paths.root_config_dir):
        if not ref.enabled:
            continue
        paths = channel_paths(root_paths, ref)
        with Catalog(paths.catalog) as catalog:
            results[ref.id] = build(
                ref.config,
                catalog,
                paths,
                start=start,
                days=days,
                emit=emit,
                deploy=deploy,
                progress=progress,
            )
    return results


def scan_all(
    root_paths: Paths,
    *,
    ffprobe_path: str | None = None,
    force: bool = False,
    write_sidecars: bool = False,
    detect_burned_in: bool | None = None,
    detect_spots: bool = False,
) -> dict[str, ScanReport]:
    """Scan every enabled channel's media roots into its own catalog."""
    reports: dict[str, ScanReport] = {}
    for ref in load_channels(root_paths.root_config_dir):
        if not ref.enabled:
            continue
        paths = channel_paths(root_paths, ref)
        with Catalog(paths.catalog) as catalog:
            reports[ref.id] = scan(
                ref.config,
                catalog,
                paths,
                ffprobe_path=ffprobe_path,
                force=force,
                write_sidecars=write_sidecars,
                detect_burned_in=detect_burned_in,
                detect_spots=detect_spots,
            )
    return reports


def _switch_for(roots) -> int:
    """When a stage written now would take over, so the page can say so.

    Best effort on purpose: it reads the live document only to name a time, and a
    stage that cannot work that out is still a useful stage.
    """
    moment = _now_ms()
    # The day on air, not the last day of the horizon: reading the horizon's last
    # file would name a boundary from a schedule that is not playing yet.
    today = live_day_for(roots, moment)
    if today is None:
        return moment
    try:
        spans = intervals(json.loads(today.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return moment
    horizon = spans[-1].finish_ms if spans else None
    return plan_switch(spans, moment, horizon)


def _programming_findings(
    config: RootConfig, catalog: Catalog
) -> list[tuple[str, str, str]]:
    """Report the active programming mode and whether it can actually air.

    In ``lineup``/``shuffle`` the day files are not consulted at all, so saying
    "N day files" and nothing else would describe a schedule that is not being
    used. Worse, a lineup whose shows have no media plans to nothing, and this is
    the one place that can say so before the channel goes black.
    """
    from .programming import ProgrammingError, build_lineup, build_shuffle

    programming = config.programming
    if not programming.active():
        return [("ok", "schedule", "dayparts -- the day files decide what airs")]

    findings: list[tuple[str, str, str]] = []
    episodes = catalog.episodes()
    try:
        if programming.mode == "lineup":
            report = build_lineup(config, episodes, slots_per_day=4)
            shape = (
                f"{len(programming.lineup)} show(s), "
                f"{len(programming.pinned)} pinned episode(s)"
            )
        else:
            report = build_shuffle(config, episodes, slots_per_day=4)
            shape = (
                "the whole roster"
                if not programming.shuffle_shows
                else f"{len(programming.shuffle_shows)} selected show(s)"
            )
    except ProgrammingError as exc:
        return [("error", "schedule", f"{programming.mode}: {exc}")]

    findings.append(
        (
            "ok",
            "schedule",
            f"{programming.mode} -- {shape}; slots are sized from each show's "
            f"'slot' family, not the day files",
        )
    )
    for warning in report.warnings:
        findings.append(("warn", "schedule", warning))
    return findings


def _conform_findings(config: RootConfig, catalog: Catalog) -> list[tuple[str, str, str]]:
    """How far conforming has got, and whether merging can do anything yet."""
    stats = catalog.conform_stats(conform_params(config).signature())
    ads, bumps = stats.get("ad"), stats.get("bump")
    if not ads or not bumps:
        return []
    done = ads["conformed"] + bumps["conformed"]
    total = ads["total"] + bumps["total"]
    stale = ads["stale"] + bumps["stale"]
    merge = config.ads.merge_breaks

    if done == 0:
        if merge:
            return [(
                "warn", "conform",
                "merge_breaks is on but nothing is conformed, so it has no effect -- "
                "run 'nostalgia conform' (about 20-90 minutes for a large library)",
            )]
        return [(
            "ok", "conform",
            f"not conformed (0 of {total}); 'nostalgia conform' gives breaks one picture "
            f"shape and loudness",
        )]
    detail = f"{done} of {total} break files conformed"
    if stale:
        detail += f", {stale} out of date (a setting changed -- re-run 'nostalgia conform')"
    if done < total:
        # Breaks only merge where *every* piece is conformed, so a partial library
        # gets partial benefit rather than none -- worth saying plainly.
        detail += "; breaks only merge where every piece is conformed"
    level = "ok" if done == total and not stale else "warn"
    if merge:
        detail += "; merging on"
    else:
        detail += "; set ads.merge_breaks: true to join each break into one file"
    return [(level, "conform", detail)]


def doctor(config: RootConfig, catalog: Catalog, paths: Paths) -> list[tuple[str, str, str]]:
    """Return ``(level, area, message)`` diagnostics."""
    findings: list[tuple[str, str, str]] = []

    findings.append(("ok", "config", f"{len(config.shows)} shows, {len(config.days)} day files"))
    findings.extend(_programming_findings(config, catalog))
    scheduler = catalog.get_json_state("scheduler_emit")
    if scheduler is None:
        findings.append(("warn", "scheduler", "no live emit status recorded yet"))
    else:
        error = scheduler.get("last_error")
        last_success = scheduler.get("last_success_ms")
        if error:
            detail = f"last emit failed: {error}"
            if last_success:
                detail += f"; last successful emit {_status_time(last_success)}"
            findings.append(("warn", "scheduler", detail))
        elif last_success:
            findings.append(
                ("ok", "scheduler", f"last live emit {_status_time(last_success)}")
            )
        else:
            findings.append(("warn", "scheduler", "no successful live emit recorded"))

    active_playout = live_day_for(
        Roots.of(
            paths.playout_dir,
            paths.xmltv_dir,
            pending_xmltv_dir=paths.pending_xmltv_dir,
        ),
        int(time.time() * 1000),
    )
    if active_playout is None:
        findings.append(("warn", "scheduler", "no readable live playout covers now"))
    else:
        findings.append(
            ("ok", "scheduler", f"live playout covers now ({active_playout.name})")
        )

    from .probe import find_ffprobe

    ffprobe = find_ffprobe(config.channel.ffmpeg_path)
    if ffprobe:
        findings.append(("ok", "ffmpeg", f"ffprobe at {ffprobe}"))
    else:
        findings.append(
            ("warn", "ffmpeg", "ffprobe not found; durations must come from .json sidecars")
        )

    issues = catalog.scan_issues()
    for row in issues:
        findings.append(("warn", "scan", f"{row['path']}: {row['reason']}"))
    if not issues:
        findings.append(("ok", "scan", "no scan issues"))

    # A folder under media/shows/ that no roster entry points at is invisible to
    # the scanner, so a show can sit there fully downloaded and never air. That is
    # the most expensive silent failure in the project, so it is reported.
    show_root = paths.media_root / "shows"
    configured = set()
    for show in config.shows.values():
        folder = Path(show.folder)
        configured.add((folder if folder.is_absolute() else paths.media_root / folder).name.lower())
    if show_root.is_dir():
        for folder in sorted(p for p in show_root.iterdir() if p.is_dir()):
            if folder.name.lower() in configured:
                continue
            files = sum(1 for _ in folder.rglob("*") if _is_video(_))
            if files:
                findings.append(
                    (
                        "warn",
                        "library",
                        f"{folder.name}: {files} video file(s) but no entry in "
                        f"shows.yaml -- this folder is never scanned",
                    )
                )
            else:
                findings.append(
                    (
                        "warn",
                        "library",
                        f"{folder.name}: empty folder under media/shows/ (ignored)",
                    )
                )

    from .catalog import summarise_by_show

    counts = summarise_by_show(catalog)
    for show_id, show in config.shows.items():
        found = counts.get(show_id, 0)
        if found == 0:
            findings.append(
                ("warn", "library", f"{show_id}: no episodes found in {show.folder}")
            )
        else:
            findings.append(("ok", "library", f"{show_id}: {found} episodes"))

    assets = catalog.assets(("bump", "ad", "ident", "extra"))
    bumps = [asset for asset in assets if asset.kind == "bump"]
    ads = [asset for asset in assets if asset.kind == "ad"]
    idents = [asset for asset in assets if asset.kind == "ident"]
    extras = [asset for asset in assets if asset.kind == "extra"]
    findings.append(("ok", "library", f"{len(bumps)} bumps, {len(ads)} commercials, {len(idents)} idents"))

    findings.extend(_conform_findings(config, catalog))

    # Extras are optional, so they are reported only when the feature is on or a
    # pool exists. A warning about an unused folder on every run is noise.
    if config.ads.extras_enabled and extras:
        findings.append(
            (
                "ok",
                "extras",
                f"{len(extras)} extra(s) in media/extras/; "
                f"{config.ads.extras_rate:.0%} of breaks replaced with one",
            )
        )
    elif config.ads.extras_enabled:
        findings.append(
            (
                "warn",
                "extras",
                f"ads.extras_enabled is on but media/extras/ is empty -- every "
                f"break will air commercials; add files or switch it off",
            )
        )
    elif extras:
        # Switched off with a pool present is a deliberate state, not a problem:
        # the owner has the files ready and has chosen full commercials for now.
        findings.append(
            (
                "ok",
                "extras",
                f"{len(extras)} extra(s) ready in media/extras/, switched off -- "
                f"set ads.extras_enabled: true to use them",
            )
        )

    generated = [asset for asset in bumps if asset.is_generated]
    if generated:
        findings.append(("ok", "bumps", f"{len(generated)} generated bumps cached"))

    if not ads:
        findings.append(("error", "library", "no commercials; breaks will be dead air"))
    if not bumps:
        findings.append(("warn", "library", "no bumps; the channel will feel unscheduled"))

    # Bumps with a subject get matched to a show; the rest are neutral fallbacks.
    # A large neutral pool is healthy -- a channel needs generic cards -- so warn
    # only when a *show's* coverage is genuinely thin.
    for show_id, show in config.shows.items():
        if not show.enable:
            continue
        cards = [asset for asset in bumps if asset.subject == show_id]
        if len(cards) < 3:
            findings.append(
                (
                    "warn",
                    "bumps",
                    f"{show_id}: only {len(cards)} bump card(s); "
                    f"add some under media/bumps/{show_id}/",
                )
            )
    neutral = [asset for asset in bumps if asset.subject is None]
    if neutral:
        findings.append(
            ("ok", "bumps", f"{len(neutral)} neutral card(s) available as fallback")
        )

    for show_id, show in config.shows.items():
        if show.eligibility == "window" and show.airing_from is None:
            continue

    summary = break_budget_summary(config, catalog)
    if summary:
        if "ad_per_hour" in summary:
            # Ad load is the figure that matters for authenticity: US cable ran
            # ~14-16 min/hour of spots. Bumps are [adult swim] continuity, not
            # commercials, so lumping them together overstates the ad load by
            # about 1.5 min/hour.
            ad_rate = summary["ad_per_hour"]
            verdict = "in the US 14-16 min/hour band" if 12 <= ad_rate <= 17 else (
                "above the usual 14-16 min/hour" if ad_rate > 17
                else "below the usual 14-16 min/hour"
            )
            findings.append(
                (
                    "ok" if 12 <= ad_rate <= 17 else "warn",
                    "breaks",
                    f"commercials {summary['ad_minutes']:.0f} min/day "
                    f"({ad_rate:.1f} min/hour, {verdict}); "
                    f"bumps a further {summary['bump_minutes']:.0f} min/day",
                )
            )
            findings.append(
                (
                    "ok",
                    "breaks",
                    f"break budget {summary['break_minutes']:.0f} min/day "
                    f"({summary['break_per_hour']:.1f} min/hour, "
                    f"{summary['break_percent']:.0f}% of the day) = slot minus "
                    f"episode, so pod shares only redistribute it",
                )
            )
        else:
            findings.append(
                (
                    "ok",
                    "breaks",
                    f"break budget {summary['break_minutes']:.0f} min/day "
                    f"({summary['break_per_hour']:.1f} min/hour, "
                    f"{summary['break_percent']:.0f}% of the day) = slot minus "
                    f"episode, so pod shares only redistribute it",
                )
            )

    findings.extend(_watermark_findings(config, paths))

    from .rotation import build_rings, cycle_length as _cycle

    rings = build_rings(
        catalog.episodes(),
        {show_id: show.order for show_id, show in config.shows.items()},
        seed_salt=config.channel.name,
    )
    length = _cycle(rings)
    if length:
        findings.append(
            ("ok", "rotation", f"every show returns to its start after {length} plays")
        )

    # Daypart emptiness only matters when the day files decide the schedule. In a
    # hand-programmed mode these warnings describe a file nothing reads, and they
    # would bury the lineup's own problems.
    if not config.programming.active():
        for day_config in config.days:
            for part in day_config.dayparts:
                if not any(catalog.episodes(show_id) for show_id in part.shows):
                    findings.append(
                        (
                            "warn",
                            "schedule",
                            f"{day_config.name}: daypart {part.start:%H:%M} has no episodes",
                        )
                    )

    return findings


def _status_time(value: int) -> str:
    return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(value / 1000))


__all__ = [
    "BuildError",
    "BuildResult",
    "build",
    "day_config_for",
    "doctor",
    "scan",
]
