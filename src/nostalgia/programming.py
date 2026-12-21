"""Hand programming: what airs when the day files are not in charge.

The day-file scheduler answers "what runs at 21:00", which is the right model for
recreating a real broadcast block. It is the wrong model for "play these shows",
so this module provides three simpler ones:

``lineup``    an explicit list, cycled. Either whole shows or pinned episodes.
``shuffle``   a continuous stream drawn from the whole collection, no repeats
              within a pass.

Two properties are non-negotiable, because the rest of the project depends on
them and because a channel that drifts is unwatchable:

* **Deterministic.** Random picks are a function of
  ``(day, slot ordinal, config)``. Sequential picks use the recorded last episode
  before the broadcast day, plus the prior planned day inside a horizon. Previewing
  future days cannot consume their episodes.
* **Never empty.** A lineup naming a show with no catalogued episodes is a
  configuration mistake, so it is dropped with a warning rather than producing a
  slot that cannot be filled.

The ordering helpers (:func:`pick_episode`) are pure functions of an index into a
ring, so the same episode choice logic serves lineup, shuffle and the day-file
scheduler.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date
from functools import lru_cache
from typing import Collection, Mapping, Sequence

from .config import ProgrammingConfig, ProgrammingEntry, RootConfig
from .grid import Slot
from .rng import rng_for
from .rotation import EpisodeRef, RotationRing, build_rings


class ProgrammingError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class ProgrammeSlot:
    """A slot after hand programming has decided what airs in it."""

    index: int
    show_id: str
    episode: EpisodeRef


@dataclass(frozen=True, slots=True)
class PlacedSlot:
    """A grid slot together with what hand programming put in it."""

    slot: Slot
    show_id: str
    episode: EpisodeRef


@dataclass
class LineupReport:
    slots: list[ProgrammeSlot] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    dropped: list[str] = field(default_factory=list)
    """Show ids that were in the config but have nothing catalogued."""


def _parse_pinned(key: str) -> tuple[str, int, int] | None:
    """``athf:s01e002`` -> ``("athf", 1, 2)``."""
    if ":" not in key:
        return None
    show_id, _, rest = key.partition(":")
    if not rest.startswith("s") or "e" not in rest:
        return None
    season, _, episode = rest[1:].partition("e")
    if not (season.isdigit() and episode.isdigit()):
        return None
    return show_id, int(season), int(episode)


def find_episode(ring: RotationRing, season: int, episode: int) -> EpisodeRef | None:
    for candidate in ring.episodes:
        if candidate.season == season and candidate.episode == episode:
            return candidate
    return None


@lru_cache(maxsize=256)
def walk_order(
    ring: RotationRing,
    order: str,
    seed_parts: tuple[object, ...] = (),
) -> tuple[EpisodeRef, ...]:
    """The order a show's episodes are walked in, so one pass never repeats.

    This is the fix for "the same episodes keep coming back". The random modes
    used to hash ``(show, position, day)`` into an index, which is a fresh uniform
    draw *with replacement* every day: the ring was never walked, so episodes
    collided within a day and some never aired at all. A stable permutation walked
    by position instead guarantees every episode airs once before any repeats.

    The permutation is seeded on the show alone -- never the date -- because a
    date-seeded order would reshuffle daily and reintroduce the collisions. What
    carries the walk across days is the position, which the callers continue from
    the last aired episode.

    ``by_season`` keeps its equal-season weighting by interleaving the seasons
    round-robin, so a show with one long season and nine short ones still spends
    the same airtime in each.
    """
    episodes = ring.episodes
    if not episodes:
        raise ProgrammingError(f"{ring.show_id}: no episodes")

    if order == "sequential":
        return tuple(episodes)

    if order == "by_season":
        seasons: dict[int, list[EpisodeRef]] = {}
        for episode in episodes:
            seasons.setdefault(episode.season, []).append(episode)
        keys = sorted(seasons)
        rng = rng_for("pick-season-order", ring.show_id, *seed_parts)
        rng.shuffle(keys)
        queues: list[list[EpisodeRef]] = []
        for season in keys:
            pool = list(seasons[season])
            rng_for("pick-episode-order", ring.show_id, season, *seed_parts).shuffle(pool)
            queues.append(pool)
        interleaved: list[EpisodeRef] = []
        while any(queues):
            for queue in queues:
                if queue:
                    interleaved.append(queue.pop(0))
        return tuple(interleaved)

    pool = list(episodes)
    rng_for("pick-order", ring.show_id, *seed_parts).shuffle(pool)
    return tuple(pool)


def pick_episode(
    ring: RotationRing,
    order: str,
    position: int,
    *,
    seed_parts: Sequence[object] = (),
) -> EpisodeRef:
    """The episode for a given play position in a ring.

    Every mode walks :func:`walk_order`, so a full pass plays each episode once
    before repeating. ``position`` is an absolute play index for the show, not a
    within-day one: callers continue it from the last aired episode so the walk
    carries across days instead of restarting at midnight.
    """
    walk = walk_order(ring, order, tuple(seed_parts))
    return walk[position % len(walk)]


def _turn_count(weight: float) -> int:
    """How many turns in the cycle a show takes for its ``weight``.

    A slot belongs to exactly one show, so weight has to be quantised to whole
    turns. Rounding (rather than flooring) keeps ``weight: 1.4`` meaning "a bit
    more often than average" instead of silently collapsing to the same share as
    ``weight: 1``. A weight that would round to zero still gets one turn, because
    a show listed in the lineup has to air at all.
    """
    return max(1, int(round(weight)))


def _plays_per_show(
    slots_per_day: int, entry_count: int, index: int, weight: float = 1.0
) -> int:
    """How many times the show at *index* in the cycle airs in one day.

    Not simply ``slots_per_day // entry_count``: when the day does not divide
    evenly the earlier entries get one extra play, and using the floor for all of
    them makes the date-derived position drift by a play a day -- which is exactly
    the kind of slow desync that brings episodes back early.

    ``weight`` is the lineup entry's share of the day. It changes how *often* a
    show airs without changing the order its own episodes come out in, so a show
    with a short library can be slowed down instead of shortening its loop into
    repeats. Weight is quantised against the pool: a show's weight is its count of
    entries in the cycle, so ``weight: 2`` takes two turns per pass.
    """
    if entry_count <= 0:
        return 0
    total = max(0, slots_per_day)
    step = max(1, int(round(entry_count / max(weight, 0.01))))
    return len(range(index, total, step))


def _walk_position(walk: Sequence[EpisodeRef], key: str) -> int | None:
    """Where *key* sits in a show's walk order, or ``None`` if it is not there."""
    for index, episode in enumerate(walk):
        if episode.key == key:
            return index
    return None


def _start_index(
    ring: RotationRing, entry: ProgrammingEntry, report: LineupReport
) -> int:
    """Resolve a configured season/episode to its position in a show's ring."""
    assert entry.start_season is not None
    requested = (entry.start_season, entry.start_episode or 0)
    for index, episode in enumerate(ring.episodes):
        if episode.season == requested[0] and (
            entry.start_episode is None or episode.episode == requested[1]
        ):
            return index

    next_episode = next(
        (
            index
            for index, episode in enumerate(ring.episodes)
            if (episode.season, episode.episode) >= requested
        ),
        None,
    )
    if next_episode is not None:
        selected = ring.episodes[next_episode]
        report.warnings.append(
            f"lineup: {entry.show_id} has no S{requested[0]:02d}"
            f"E{requested[1]:03d}; starting at S{selected.season:02d}"
            f"E{selected.episode:03d} instead"
        )
        return next_episode

    report.warnings.append(
        f"lineup: {entry.show_id} has no episode at or after "
        f"S{requested[0]:02d}E{requested[1]:03d}; starting at the beginning"
    )
    return 0


def rings_for(
    root: RootConfig, episodes: Sequence[EpisodeRef]
) -> dict[str, RotationRing]:
    orders = {show_id: show.order for show_id, show in root.shows.items()}
    return build_rings(episodes, orders, seed_salt=root.channel.name)


def build_lineup(
    root: RootConfig,
    episodes: Sequence[EpisodeRef],
    *,
    slots_per_day: int,
    day: date | None = None,
    config: ProgrammingConfig | None = None,
    last_episodes: Mapping[str, str] | None = None,
    exclude_episodes: Collection[str] | None = None,
    elapsed_by_show: Mapping[str, int] | None = None,
) -> LineupReport:
    """Fill a day from the hand-built lineup, cycling deterministically.

    The cycle is a flat list of "what airs next" entries: one per lineup show,
    followed by any pinned episodes. A show contributes one slot per pass, so a
    lineup of four shows airs them in turn and a pinned episode appears exactly
    where it was pinned.

    ``day`` only seeds the random modes; the lineup *order* does not depend on it,
    so the channel does not reshuffle itself at midnight.

    ``exclude_episodes`` are keys the day has already aired. The resumed walk
    position is a position *within one order*, so changing that order -- the web
    page's `order` dropdown is the usual way -- maps the recorded last-aired
    episode to a different index and the walk replays episodes the day has
    already covered. Skipping them costs nothing and cannot repeat.

    ``elapsed_by_show`` says how many of each show's slots in *this* day's grid
    have already aired -- the first N occurrences of the show in the day, which
    are in the past and whose walk positions the recorded airings already hold.
    Past occurrences take the walk's natural episode even when it is in
    ``exclude_episodes``; skipping them would consume extra walk positions on
    every rebuild, so a day rebuilt on its 6-hour plan tick would advance the
    rotation by the number of already-aired episodes -- the whole channel then
    loops faster than its library warrants. Only *upcoming* slots step past an
    excluded episode. When ``elapsed_by_show`` is omitted nothing is treated as
    already past and every excluded episode is skipped, which is what a caller
    changing the order without a clock (preview, tests, `doctor`) wants.
    """
    config = config or root.programming
    report = LineupReport()
    rings = rings_for(root, episodes)

    # Each show's walk order, so one pass plays every episode once before any
    # repeat. Seeded on the show alone, never the date: a date-seeded order would
    # reshuffle daily and reintroduce the collisions this exists to prevent.
    walks: dict[str, tuple[EpisodeRef, ...]] = {}
    for entry in config.lineup:
        ring = rings.get(entry.show_id)
        if ring is not None and ring.episodes:
            walks.setdefault(entry.show_id, walk_order(ring, entry.order))

    # One entry per turn a show takes in the cycle. `weight` is how many turns it
    # gets: 2 means it airs twice as often as a weight-1 show, which is how a show
    # with a short library is slowed down rather than left to loop and repeat.
    # Quantised to whole turns because a slot cannot be shared between two shows.
    turns: list[tuple[str, str | None, float]] = []
    for entry in config.lineup:
        ring = rings.get(entry.show_id)
        if ring is None or not ring.episodes:
            report.dropped.append(entry.show_id)
            report.warnings.append(
                f"lineup: {entry.show_id} has no catalogued episodes; skipped"
            )
            continue
        for _ in range(_turn_count(entry.weight)):
            turns.append((entry.show_id, None, entry.weight))

    for key in config.pinned:
        parsed = _parse_pinned(key)
        if parsed is None:
            report.warnings.append(f"pinned: {key!r} is not a 'show:sXXeYYY' key")
            continue
        show_id, season, episode = parsed
        ring = rings.get(show_id)
        if ring is None:
            report.dropped.append(show_id)
            report.warnings.append(f"pinned: {show_id} is not catalogued")
            continue
        if find_episode(ring, season, episode) is None:
            report.warnings.append(
                f"pinned: {show_id} S{season:02d}E{episode:02d} is not in the library"
            )
            continue
        turns.append((show_id, key, 1.0))

    # Where each show's walk resumes.
    #
    # Two sources, in order of authority. A recorded last-aired episode is the
    # truth about what actually played, so it wins. Without one -- a fresh
    # install, or a preview of a day nothing has aired yet -- the position is
    # derived from the date instead, so consecutive days continue the walk rather
    # than replaying it from the top. Both are pure functions of their inputs, so
    # previewing tomorrow still cannot consume tomorrow's episodes.
    starts: dict[str, int] = {}
    # The first turn each show takes, so a weighted show is only seeded once.
    first_turn: dict[str, int] = {}
    for position_in_cycle, (show_id, _, _) in enumerate(turns):
        first_turn.setdefault(show_id, position_in_cycle)
    for position_in_cycle, (show_id, _, weight) in enumerate(turns):
        if first_turn[show_id] != position_in_cycle:
            continue
        entry = next(
            (e for e in config.lineup if e.show_id == show_id),
            None,
        )
        if entry is None:
            # A pinned episode has no lineup entry, so there is no walk to seed:
            # it plays verbatim at its one turn.
            continue
        walk = walks.get(show_id)
        if walk is None:
            continue
        key = (last_episodes or {}).get(show_id)
        if key is not None:
            position = _walk_position(walk, key)
            if position is None:
                report.warnings.append(
                    f"lineup: prior episode {key} for {show_id} is not in the "
                    "library; starting at the beginning"
                )
            else:
                starts[show_id] = position + 1
            continue
        if day is not None:
            stride = _plays_per_show(slots_per_day, len(turns), position_in_cycle, weight)
            # A configured start is an *anchor*, not a fixed offset: it says where
            # the walk was on `start_date`, so the walk keeps advancing from there
            # instead of replaying the same episodes every day. Without a
            # start_date the anchor is the epoch, which is the same idea.
            anchor = entry.start_date.toordinal() if entry.start_date else 0
            starts[show_id] = (day.toordinal() - anchor) * stride
        # A configured start only applies to `sequential`. The random modes are
        # deliberately unordered, so honouring it would just be a hidden offset.
        #
        # `starts` is only seeded above when a day is given, and `doctor` calls
        # this with no day to ask "would this lineup work at all". Indexing it
        # unconditionally crashed there with a KeyError naming the show, which
        # made the one command that diagnoses a broken lineup the one command
        # that could not run.
        if entry.order == "sequential" and entry.start_season is not None:
            starts[show_id] = starts.get(show_id, 0) + _start_index(
                rings[show_id], entry, report
            )

    if not turns:
        raise ProgrammingError(
            "the lineup is empty: add a show or a pinned episode on the web page"
        )

    # How many times each show has already been placed today. Added to the
    # resumed position so a show appearing twice in the lineup keeps walking
    # forward instead of replaying the same episode at each appearance.
    placed: dict[str, int] = {}
    occurred: dict[str, int] = {}
    aired = exclude_episodes or ()
    elapsed = elapsed_by_show or {}
    for index in range(max(0, slots_per_day)):
        show_id, pinned_key, _ = turns[index % len(turns)]
        ring = rings[show_id]
        if pinned_key is not None:
            parsed = _parse_pinned(pinned_key)
            assert parsed is not None
            episode = find_episode(ring, parsed[1], parsed[2])
            assert episode is not None
        else:
            order = next(
                (entry.order for entry in config.lineup if entry.show_id == show_id),
                "random",
            )
            occurrence = occurred.get(show_id, 0)
            occurred[show_id] = occurrence + 1
            # Default the walk offset to the occurrence index so a past slot that
            # never ran a skip loop leaves the walk aligned with the slot.
            position = placed.get(show_id, occurrence)
            episode = pick_episode(
                ring,
                order,
                starts.get(show_id, 0) + position,
            )
            # A slot that already aired today takes the walk's natural episode:
            # its recorded airing already holds that position, and skipping it
            # would move every later slot a step forward -- on every rebuild.
            if occurrence >= elapsed.get(show_id, 0):
                # Step past anything the day has already aired. The bound is the
                # ring length: past that the walk has covered every episode, so
                # replaying one is unavoidable and better than emitting a short day.
                for _ in range(len(ring.episodes)):
                    if episode.key not in aired:
                        break
                    position += 1
                    episode = pick_episode(
                        ring,
                        order,
                        starts.get(show_id, 0) + position,
                    )
            placed[show_id] = position + 1
        report.slots.append(
            ProgrammeSlot(index=index, show_id=show_id, episode=episode)
        )
    return report


def build_shuffle(
    root: RootConfig,
    episodes: Sequence[EpisodeRef],
    *,
    slots_per_day: int,
    day: date | None = None,
    config: ProgrammingConfig | None = None,
    last_episodes: Mapping[str, str] | None = None,
    exclude_episodes: Collection[str] | None = None,
    elapsed_by_show: Mapping[str, int] | None = None,
) -> LineupReport:
    """A continuous stream from the whole collection.

    Each show takes a turn in a fixed order, and within a show the episodes are
    drawn by ``pick_episode``. Turn order is by show id, *not* weighted by how many
    episodes a show has: weighting by size would make a 10-season show dominate,
    and the point of "random continuous stream" is variety across the collection
    rather than a proportional sample of it.
    """
    config = config or root.programming
    report = LineupReport()
    rings = rings_for(root, episodes)

    wanted = config.shuffle_shows or [
        show_id for show_id, show in sorted(root.shows.items()) if show.enable
    ]
    active: list[str] = []
    for show_id in wanted:
        ring = rings.get(show_id)
        if ring is None or not ring.episodes:
            report.dropped.append(show_id)
            continue
        active.append(show_id)
    if not active:
        raise ProgrammingError(
            "nothing to shuffle: no catalogued episodes in the selected shows"
        )

    for show_id in report.dropped:
        report.warnings.append(f"shuffle: {show_id} has no catalogued episodes; skipped")

    placed: dict[str, int] = {}
    start_positions: dict[str, int] = {}
    for position_in_cycle, show_id in enumerate(active):
        walk = walk_order(rings[show_id], config.shuffle_order)
        key = (last_episodes or {}).get(show_id)
        if key is None:
            # Nothing has aired yet, so derive the position from the date. Without
            # this every day would replay the walk from the top.
            if day is not None:
                stride = _plays_per_show(slots_per_day, len(active), position_in_cycle)
                start_positions[show_id] = day.toordinal() * stride
            continue
        position = _walk_position(walk, key)
        if position is None:
            report.warnings.append(
                f"shuffle: prior episode {key} for {show_id} is not in the library; "
                "starting at the beginning"
            )
        else:
            start_positions[show_id] = position + 1
    aired = exclude_episodes or ()
    elapsed = elapsed_by_show or {}
    occurred: dict[str, int] = {}
    for index in range(max(0, slots_per_day)):
        show_id = active[index % len(active)]
        occurrence = occurred.get(show_id, 0)
        occurred[show_id] = occurrence + 1
        position = placed.get(show_id, occurrence)
        episode = pick_episode(
            rings[show_id],
            config.shuffle_order,
            start_positions.get(show_id, 0) + position,
        )
        if occurrence >= elapsed.get(show_id, 0):
            for _ in range(len(rings[show_id].episodes)):
                if episode.key not in aired:
                    break
                position += 1
                episode = pick_episode(
                    rings[show_id],
                    config.shuffle_order,
                    start_positions.get(show_id, 0) + position,
                )
        placed[show_id] = position + 1
        report.slots.append(
            ProgrammeSlot(index=index, show_id=show_id, episode=episode)
        )
    return report


def build_programming(
    root: RootConfig,
    episodes: Sequence[EpisodeRef],
    *,
    slots_per_day: int,
    day: date | None = None,
    last_episodes: Mapping[str, str] | None = None,
    exclude_episodes: Collection[str] | None = None,
    elapsed_by_show: Mapping[str, int] | None = None,
) -> LineupReport | None:
    """Dispatch on ``programming.mode``. ``None`` means "use the day files"."""
    mode = root.programming.mode
    if mode == "lineup":
        return build_lineup(
            root,
            episodes,
            slots_per_day=slots_per_day,
            day=day,
            last_episodes=last_episodes,
            exclude_episodes=exclude_episodes,
            elapsed_by_show=elapsed_by_show,
        )
    if mode == "shuffle":
        return build_shuffle(
            root,
            episodes,
            slots_per_day=slots_per_day,
            day=day,
            last_episodes=last_episodes,
            exclude_episodes=exclude_episodes,
            elapsed_by_show=elapsed_by_show,
        )
    return None


def _slot_length_for(
    root: RootConfig, entry: ProgrammeSlot, family_ms: dict[str, int], quantum: int
) -> int:
    """The slot length for one entry, in milliseconds.

    Normally the show's declared family. An episode longer than that family -- a
    double-length finale, a 44-minute special -- gets the smallest family it does
    fit, so it airs in its own longer slot instead of being swapped for a
    different episode of the same show.

    Substituting was the old behaviour, and it was wrong twice over: the
    replacement came from the ring rather than the walk, so it could land on an
    episode that had already aired that day, and the long episode itself never
    aired at all. Sizing the slot around the content is what this whole function
    already does for the show's family; this extends it to the episode.

    The same reasoning runs the other way for a *short* episode. A 53-second
    Home Movies special in a 30-minute slot leaves 29 minutes of commercials,
    which is not a programme. Such an episode gets the smallest family that still
    holds it, so the break stays proportionate.

    "Holds it" has to mean *with room for the break*, not merely longer than the
    episode. A 14.6-minute episode in a 15-minute slot leaves 25 seconds for a
    template that asks for five bumps and a fixed 60-second mid-pod, so the
    planner overruns the slot and the whole day fails validation. The shrink is
    therefore only taken when the smaller family leaves at least the same
    proportional break the declared family would have -- a 14-minute episode
    stays in its 30-minute slot, while a 53-second special still drops to 15.
    """
    declared = family_ms.get(root.shows[entry.show_id].slot, quantum)
    duration = entry.episode.duration_ms
    if duration < declared:
        # Shrink towards the episode, but never below one grid quantum: a slot
        # shorter than the grid cannot be placed on the day.
        for family in ("short", "half"):
            length = family_ms[family]
            if length < declared and duration < length:
                candidate = max(length, quantum)
                if _break_fits(root, entry.show_id, candidate, duration):
                    return candidate
        return declared
    for family in ("half", "hour"):
        length = family_ms[family]
        if length > declared and duration < length:
            return length
    return declared


def _break_fits(root: RootConfig, show_id: str, slot_ms: int, episode_ms: int) -> bool:
    """Whether the show's break template can be built inside *slot_ms*.

    The template's fixed pieces (``seconds:`` pods) and its bump count are what
    make a tight slot impossible: a 15-minute slot holding a 14.6-minute episode
    has 25 seconds of slack, and ``default-half`` asks for a 60-second mid-pod
    plus five bumps. Checking the template rather than a magic percentage keeps
    this honest when a channel edits its continuity file.
    """
    from .continuity import build_script

    family = root.shows[show_id].slot if show_id in root.shows else "half"
    template = root.continuity.get(f"default-{family}")
    if template is None:
        return True
    script = build_script(template, episode_ms=episode_ms)
    fixed = sum(
        spec.seconds * 1000
        for spec in script.specs
        if spec.kind in ("ad_pod", "ident", "extra") and spec.seconds
    )
    # A bump is at most 16s in the shipped templates; use the cap the template
    # itself declares so a channel that raises it is still checked correctly.
    bump_cap = sum(
        (spec.max_seconds or 16) * 1000 for spec in script.specs if spec.kind == "bump"
    )
    return fixed + bump_cap <= slot_ms - episode_ms


def build_programmed_day(
    root: RootConfig,
    episodes: Sequence[EpisodeRef],
    *,
    day: date,
    last_episodes: Mapping[str, str] | None = None,
    exclude_episodes: Collection[str] | None = None,
    elapsed_by_show: Mapping[str, int] | None = None,
) -> tuple[list[Slot], list[PlacedSlot]]:
    """Generate the day's slots *and* what airs in them, for a hand-built lineup.

    The day files size slots per daypart, which assumes a show of the right length
    sits in each. A hand-built lineup has no such guarantee -- a 22-minute episode
    in a 15-minute slot overruns, and the planner then refuses to emit -- so here
    the grid follows the content: each entry gets a slot sized from its own show's
    ``slot`` family, and the day is filled until it is exhausted.

    Every slot length is a whole number of grid quanta, so the final slot is
    exactly the remainder and the day still tiles to the millisecond.
    """
    from .grid import day_bounds_ms, quantum_ms

    report = build_programming(
        root,
        episodes,
        slots_per_day=_GENERATE_ENTRIES,
        day=day,
        last_episodes=last_episodes,
        exclude_episodes=exclude_episodes,
        elapsed_by_show=elapsed_by_show,
    )
    if report is None:
        raise ProgrammingError("build_programmed_day called without a programming mode")

    day_start, day_end = day_bounds_ms(day, root.channel.grid)
    quantum = quantum_ms(root.channel.grid)
    family_ms = {"short": 15 * 60_000, "half": 30 * 60_000, "hour": 60 * 60_000}

    slots: list[Slot] = []
    placed: list[PlacedSlot] = []
    cursor = day_start
    index = 0
    while cursor < day_end:
        remaining = day_end - cursor
        entry = report.slots[index % len(report.slots)]
        ideal = _slot_length_for(root, entry, family_ms, quantum)

        if ideal > remaining:
            # The day ends mid-slot. Truncating this entry would put a 22-minute
            # episode into an 8-minute slot and the planner would refuse to emit,
            # so look ahead for one that actually fits the tail.
            fitting = _fitting_tail(
                report.slots, index, remaining, root, family_ms, quantum
            )
            if fitting is not None:
                skip, entry = fitting
                index += skip
                ideal = _slot_length_for(root, entry, family_ms, quantum)
            elif slots:
                # Nothing at all fits a tail this short. Giving the minutes to the
                # previous slot's break beats an unplayable programme.
                slots[-1] = replace(
                    slots[-1], end_ms=slots[-1].end_ms + remaining
                )
                break
            else:
                raise ProgrammingError(
                    f"the shortest slot in the lineup ({ideal // 60_000} min) is "
                    f"longer than the first slot of the day ({remaining // 60_000} min)"
                )

        length = min(ideal, remaining)
        if length < quantum:
            if slots:
                slots[-1] = replace(slots[-1], end_ms=slots[-1].end_ms + length)
            break

        slot = Slot(
            index=len(slots),
            start_ms=cursor,
            end_ms=cursor + length,
            family=root.shows[entry.show_id].slot,
            daypart="lineup",
        )
        slots.append(slot)
        placed.append(
            PlacedSlot(slot=slot, show_id=entry.show_id, episode=entry.episode)
        )
        cursor += length
        index += 1

    return slots, placed


def _fitting_tail(
    entries: Sequence[ProgrammeSlot],
    start: int,
    remaining: int,
    root: RootConfig,
    family_ms: dict[str, int],
    quantum: int = 0,
) -> tuple[int, ProgrammeSlot] | None:
    """The nearest entry ahead whose slot and episode both fit *remaining*.

    Returns ``(entries_to_skip, entry)``, or ``None`` when nothing in the lineup
    fits. Only the last slot of a day can reach this, so one pass over the horizon
    is the entire cost.

    The length comes from :func:`_slot_length_for`, not the declared family, so an
    entry that would be given a longer slot for a long episode is judged by the
    slot it would actually get.
    """
    for offset in range(1, len(entries)):
        candidate = entries[(start + offset) % len(entries)]
        length = _slot_length_for(root, candidate, family_ms, quantum)
        if length > remaining:
            continue
        if candidate.episode.duration_ms > remaining:
            continue
        return offset, candidate
    return None


#: How many entries to generate before laying them onto the grid. Generous on
#: purpose: an hour of 15-minute slots needs 96, and a few spare is cheaper than
#: generating too few and having to top up mid-day.
_GENERATE_ENTRIES = 512


__all__ = [
    "LineupReport",
    "PlacedSlot",
    "ProgrammeSlot",
    "ProgrammingError",
    "build_lineup",
    "build_programmed_day",
    "build_programming",
    "build_shuffle",
    "find_episode",
    "pick_episode",
    "rings_for",
]
