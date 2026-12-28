"""Typed configuration.

Every knob the channel has lives here, loaded from YAML. Validation errors are
collected and reported with a file/field path so a typo in ``shows.yaml`` never
surfaces as a stack trace halfway through a plan build.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from .durations import parse_duration_ms
from .timeutil import parse_hhmm, tz

SlotFamily = Literal["short", "half", "hour", "block"]
BumpSubject = str  # "this" | "next" | "prev" | "neutral" | "specific:<show-id>"
BumpPosition = Literal["INTO", "OUT", "NEXT", "AFTER", "ANY"]
Strictness = Literal["strict", "semi", "off"]
Eligibility = Literal["always", "window"]
Order = Literal["episode", "chronological", "shuffle"]

FAMILY_QUANTA: dict[str, int] = {"short": 1, "half": 2, "hour": 4}
"""Quanta each slot family consumes.

``block`` is intentionally absent: blocks are not grid-aligned and are sized by
an explicit duration instead.
"""


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class GridConfig(_Model):
    anchor: date = date(2001, 9, 2)
    quantum_minutes: int = Field(default=15, gt=0, le=60)
    timezone: str = "America/New_York"

    @field_validator("timezone")
    @classmethod
    def _check_tz(cls, value: str) -> str:
        try:
            tz(value)
        except Exception as exc:  # noqa: BLE001 - surfaced as a config error
            raise ValueError(f"unknown timezone {value!r}") from exc
        return value


class BumpGeneratedConfig(_Model):
    enabled: bool = True
    """Render typographic bumps for slots the real pool cannot fill."""

    max_share: float = Field(default=0.25, ge=0.0, le=1.0)
    """Cap on the fraction of airing bump slots that may be generated."""

    cache_dir: str = "bumps/generated"
    style_pack: str | None = None
    """Force one era style instead of picking by air date."""

    lines: bool = True
    """Say something. Cards use the approved sentences in ``config/bump-lines.yaml``
    instead of a bare position word over the title. With no bank this changes
    nothing, so it is safe to leave on."""

    variants: int = Field(default=3, ge=1, le=10)
    """How many different sentences each (show, position) gets rendered in."""

    music: bool = True
    """Lay a music bed under each card, from ``media/music/``. With nothing in that
    folder, cards are silent exactly as before."""

    music_from_bumps: bool = True
    """Borrow the audio of the real bumps themselves.

    The archive cards *are* the sound this channel is trying to reproduce, so they
    make better beds than a dropped-in track: a card about Aqua Teen is scored with
    a bump about Aqua Teen, and one about anything else with a neutral card. A bump
    about a *different* show is never used -- those are mostly a character talking,
    and a voice naming another programme under this card would be a worse lie than
    silence.
    """

    ollama_url: str = "http://host.docker.internal:11434"
    """Where a local model for *proposing* lines lives. Only the Lines page and
    ``nostalgia lines generate`` use it; rendering never does."""

    ollama_model: str = ""
    """Which model. Blank means the first one Ollama reports."""

    era_year: int = 2003
    """Default look when the channel has no ``on_air_date``.

    A nostalgia channel should not default to "this year": that would pick the
    newest style pack and render a 2026-looking card for a 2003 season.
    """


class BumpConfig(_Model):
    strictness: Strictness = "semi"
    min_score: float = 6.0
    cooldown_hours: int = Field(default=6, ge=0)
    trim_slop_ms: int = Field(default=0)
    """Bumps are never trimmed by default; over-long clips are simply skipped."""

    era_from: int = Field(default=1998, ge=1900, le=2999)
    """Earliest year a card may carry and still air on this channel.

    The archive spans 1998-2010; a channel that recreates 2002 should not air a
    2010 card, and one that recreates 2003 should not air a 1997 card. The
    window is inclusive and is applied before ``era_drift_years``.
    """

    era_to: int = Field(default=2010, ge=1900, le=2999)
    """Latest year a card may carry and still air on this channel."""

    era_drift_years: int = Field(default=1, ge=0)
    """How many years either side of the era a *card* may still air.

    Separate from ``ads.era_drift_years`` on purpose. The two pools are tagged to
    different depths -- every bump in this archive predates 2004, while commercials
    are filed by year folder -- so one shared number forced a compromise on both.
    Untagged cards stay eligible regardless, because "unknown year" is not "wrong
    year".
    """

    allow_other_shows: bool = True
    """Whether a card about a *different* show may stand in as a topical promo.

    A real 2003 break was mostly promos for other programmes, so refusing them
    left the channel refilling roughly half its cards with generic ones. The
    guard is positional, not topical: a card that claims "up next" or "we now
    return to" something is still rejected unless that something is the show it
    actually sits next to.
    """

    allow_family: bool = True
    """Whether another show in the same family may stand in for the show's own card.

    ``false`` makes the channel show-specific: a card naming a different show is
    ineligible even when both are cartoons, so the slot uses the show's own card,
    a generated card naming the show, or a neutral fallback. Default ``true``
    preserves the original behaviour.
    """

    promo_share: float = Field(default=0.3, ge=0.0, le=1.0)
    """How often a weaker named card beats an exact one, when both are available.

    Keeps general and neighbouring-show cards in the rotation instead of letting
    a handful of show-specific cards take every slot. ``0`` always prefers the
    exact show; ``1`` ignores subject precision within the named tiers.
    """

    generated: BumpGeneratedConfig = Field(default_factory=BumpGeneratedConfig)


DEFAULT_EXTRAS_CHANCE = 0.15
"""The rate used when extras are switched on without choosing one.

Roughly one break in seven. Deliberately a rate a viewer notices without it
becoming the channel's format -- the point is an occasional surprise, not a
music-video block.
"""


class AdPodTarget(_Model):
    seconds: int = Field(gt=0)
    count: int = Field(gt=0)


class AdsConfig(_Model):
    cooldown_hours: int = Field(default=2, ge=0)
    era_from: int = Field(default=1998, ge=1900, le=2999)
    """Earliest year a commercial may carry and still air on this channel."""
    era_to: int = Field(default=2010, ge=1900, le=2999)
    """Latest year a commercial may carry and still air on this channel."""
    era_drift_years: int = Field(default=1, ge=0)
    trim_slop_ms: int = Field(default=1500, ge=0)
    """Maximum trim applied to an ad when the pool cannot make an exact sum."""
    pod_tolerance_ms: int = Field(default=250, ge=0)
    """How far a pod may land from its target while still using whole spots.

    Real commercials are 30.02 s or 14.98 s, and a station plays them as booked.
    The *slot* is what must be exact; the planner's tail absorbs the remainder.
    Without this, every pod would shave ~20 ms off a spot for no reason.
    """
    pod_targets: list[AdPodTarget] = Field(
        default_factory=lambda: [
            AdPodTarget(seconds=30, count=1),
            AdPodTarget(seconds=60, count=1),
            AdPodTarget(seconds=90, count=1),
        ]
    )

    merge_breaks: bool = False
    """Join each run of conformed break items into one file, so the streamer sees
    one item instead of ten.

    Every playout item is its own ffmpeg process on the streamer and ends in a
    playlist discontinuity, which a player has to flush and resync on. A day has
    ~840 items, so ~35 of those a hour -- before any footage is considered. Merging
    is a stream-copy join of files that were conformed to identical parameters, so
    it costs almost nothing, and the plan stays granular (airing history, the
    commercials page and per-spot switches all still see individual spots).

    Needs ``nostalgia conform`` to have run. Anything not conformed simply airs as
    its own item, so turning this on early is safe.
    """

    dip_ms: int = Field(default=100, ge=0, le=500)
    """The dip to black and silence at each end of a commercial, in milliseconds.

    A recorded break had a few frames of black between spots; this restores them so
    a cut reads as a seam instead of a jump. ``0`` is a hard cut. Baked in by
    ``conform``, so changing it re-conforms the library on the next run.
    """

    merge_max_minutes: int = Field(default=8, ge=1, le=30)
    """The longest single merged file. A run longer than this is split."""

    extras_enabled: bool = False
    """The master switch: air extras instead of commercials, or do not.

    ``false`` (the default) means **operate normally with full commercials** --
    ``extras_chance`` is ignored entirely, so a channel that has never heard of this
    feature behaves exactly as it did before the feature existed.

    ``true`` means a break can occasionally air something from ``media/extras/``
    instead of spots, at the rate ``extras_chance`` sets. Left at its default that
    is one break in seven, so "yes, do random extras" is one word.

    An explicit switch rather than "``chance: 0`` means off": the two questions are
    genuinely different. "Do I want this at all" is a yes/no, and "how often" is a
    rate you tune afterwards -- folding them into one number meant turning the
    feature back off destroyed the rate you had chosen.
    """

    @field_validator("extras_enabled", mode="before")
    @classmethod
    def _forgive_yes_no(cls, value: Any) -> Any:
        # PyYAML already reads a bare `yes`/`no` as a boolean, but a *quoted*
        # `"yes"` stays a string -- and `enabled: "no"` being truthy would turn the
        # feature on for someone who wrote exactly what they meant.
        if isinstance(value, str):
            text = value.strip().lower()
            if text in ("yes", "y", "on", "true", "1"):
                return True
            if text in ("no", "n", "off", "false", "0", ""):
                return False
        return value

    extras_chance: float = Field(default=DEFAULT_EXTRAS_CHANCE, ge=0.0, le=1.0)
    """How often a break's commercials are replaced, when ``extras_enabled`` is on.

    ``0.15`` (the default) swaps roughly one break in seven; ``0.2`` one in five.
    Ignored entirely when ``extras_enabled`` is false.

    The roll is per *break*, seeded from ``(day, slot index, break position)``, so
    it is deterministic: the same date always produces the same breaks, and a
    rebuild does not reshuffle which breaks were replaced.

    A replaced break keeps its own length -- the extras fill exactly the budget the
    commercials would have used -- so this changes *what* airs in a break, never
    when the next programme starts. That distinction matters: the grid is the
    channel's whole contract with the viewer.

    Only ``ad_pod`` segments are swapped. Bump slots are continuity, not filler,
    and replacing them would break the positional rules the rest of the planner
    depends on.
    """

    extras_cooldown_hours: int = Field(default=24, ge=0)
    """No extra repeats within this window.

    Longer than the commercial cooldown on purpose. The extras pool is small by
    nature -- a handful of music videos -- and airing the same one three times in
    an evening is the most obvious tell that a robot built the schedule.
    """

    @property
    def extras_rate(self) -> float:
        """The chance a break is replaced, with the master switch applied.

        The one place the two settings are combined. Callers ask for the *rate*
        rather than reading ``extras_chance`` directly, so "switched off" cannot be
        forgotten at one call site and honoured at another -- the kind of split
        that produces a feature that half works.
        """
        return self.extras_chance if self.extras_enabled else 0.0


class WatermarkConfig(_Model):
    """The corner bug.

    ``mode`` decides who does the work::

        none    no mark anywhere
        overlay ask the streamer to composite it per item (cheapest, needs a
                build whose playout schema has ``graphics``)
        burn    composite a marked copy into the media tree with ffmpeg, then
                air that copy (works everywhere, costs disk and one encode)

    Deliberately *not* called ``off``: unquoted YAML reads ``off`` as boolean
    false, which would fail validation with a message about ``mode`` that gives
    no hint why.
    """

    mode: Literal["none", "overlay", "burn"] = "none"

    @field_validator("mode", mode="before")
    @classmethod
    def _forgive_yaml_booleans(cls, value: Any) -> Any:
        # `mode: off` / `mode: no` / `mode: false` all arrive as Python False.
        if value is False or value is None:
            return "none"
        if value is True:
            return "burn"
        return value
    text: str = "[adult swim]"
    image: str | None = None
    """Optional logo image (PNG) to composite instead of the text wordmark.

    Resolved relative to the channel's config directory when not absolute. The
    image is scaled to ``width_percent`` of the frame width and cached, so the
    same file is not re-encoded for every item.
    """
    font: str = "Helvetica Neue Condensed Bold"
    """Requested face. Resolved through a fallback chain; see FONT_CHAIN."""
    condense: float = Field(default=0.84, gt=0.5, le=1.0)
    """Horizontal squeeze applied when the resolved face is not condensed."""
    font_size: float = Field(default=0.033, gt=0, le=0.2)
    """As a fraction of frame height. A corner bug is small."""
    colour: str = "white"
    opacity: float = Field(default=0.92, gt=0, le=1.0)
    margin_x_percent: float = Field(default=2.4, ge=0, le=40)
    margin_y_percent: float = Field(default=4.2, ge=0, le=40)
    width_percent: float = Field(default=20.0, gt=0, le=60)
    """Overlay mode only: the mark's width as a percent of content width."""
    uppercase: bool = False

    shows: list[str] = Field(default_factory=list)
    """Empty means every show."""

    except_shows: list[str] = Field(default_factory=list)
    """Shows whose rips already carry the network's own bug.

    The reliable answer to "does this already have a logo?", because the marks in
    a real library are not uniform enough to detect:

    * they are not one design -- the white ``[adult swim]`` wordmark on Harvey
      Birdman and Perfect Hair Forever, a red one on early The Brak Show, a
      Cartoon Network logo on Cartoon Planet;
    * the same show is not consistent -- Brak S01E01 has one, S01E02 does not, so
      the answer is per *episode* and a per-show list is already an
      approximation;
    * the corner crop they occupy contains moving picture, which defeats the
      movement heuristic.

    Measured across this library, a detector that flagged only "persistent bright
    pixels" scored Birdman 228-243 and ATHF 102-118, but Cartoon Planet 151-167
    against Real Brak-with-a-red-mark at 38-49 -- no threshold separates those
    honestly. A false negative stamps a second logo on top of the real one, which
    is far worse than a missing logo, so naming the shows explicitly wins.
    """

    skip_when_burned_in: bool = True
    """Leave an episode alone when it already carries a corner mark.

    ``burn`` mode checks the picture directly. ``overlay`` mode relies on
    ``except_shows`` and on the verdict a ``scan --detect-marks`` recorded; an
    episode never examined is treated as not marked, so the bug is not silently
    switched off channel-wide.
    """

    @property
    def enabled(self) -> bool:
        return self.mode != "none"


OrderMode = Literal["random", "by_season", "sequential"]
"""How a show's episodes are picked when the channel is programmed by hand.

``random``      any episode, uniformly.
``by_season``   pick a season, then an episode inside it -- so a 10-season show
                does not drown in its largest season.
``sequential``  in order, wrapping. The "just play it in order" option.
"""

ProgrammingMode = Literal["dayparts", "lineup", "shuffle"]
"""What decides the schedule.

``dayparts``  the hand-written day files (the original behaviour, default).
``lineup``    an explicit list of shows -- or individual episodes -- cycled
              deterministically.
``shuffle``   a continuous stream drawn from the whole collection.
"""


class ProgrammingEntry(_Model):
    """One show in a hand-built lineup, with episode order and optional start."""

    show_id: str
    order: OrderMode = "random"
    weight: float = Field(default=1.0, gt=0)
    start_season: int | None = Field(default=None, ge=0)
    start_episode: int | None = Field(default=None, ge=0)
    start_date: date | None = None
    """When this sequential start point became active; managed by the web editor."""

    @property
    def is_show(self) -> bool:
        return not self.show_id.startswith("episode:")


class ProgrammingConfig(_Model):
    """The channel's schedule, when it is not the day files.

    Kept as *data in a file* rather than hidden runtime state, so it is diffable,
    reviewable, and survives a wiped catalog -- the same reason bump tags live in
    sidecars. The web page is a form over this file, not a separate database.
    """

    mode: ProgrammingMode = "dayparts"

    lineup: list[ProgrammingEntry] = Field(default_factory=list)
    """For ``lineup``: the shows (and pinned episodes) to cycle.

    Sequential starts continue from recorded episode airings across broadcast
    days. Optional start fields select the first episode on ``start_date``.
    """

    pinned: list[str] = Field(default_factory=list)
    """Episode keys played verbatim, cycling after the lineup entries.

    Kept separate from ``lineup`` because a pinned episode is an exact statement
    ("this one"), while a lineup entry is a category ("anything from SeaLab").
    """

    shuffle_shows: list[str] = Field(default_factory=list)
    """For ``shuffle``: which shows take part. Empty means the whole roster."""

    shuffle_order: OrderMode = "random"
    """How ``shuffle`` picks within each show."""

    @field_validator("lineup", "pinned", "shuffle_shows", mode="before")
    @classmethod
    def _empty_for_none(cls, value: Any) -> Any:
        # An entirely commented-out YAML block parses as null, which is how a
        # template ships. Treating that as "no entries" is friendlier than an
        # error naming a field the owner has not filled in yet.
        return [] if value is None else value

    def active(self) -> bool:
        return self.mode != "dayparts"

    @model_validator(mode="after")
    def _check(self) -> "ProgrammingConfig":
        if self.mode == "lineup" and not self.lineup and not self.pinned:
            raise ValueError(
                "mode 'lineup' needs at least one show in `lineup` or `pinned`"
            )
        for entry in self.lineup:
            if entry.order not in ("random", "by_season", "sequential"):
                raise ValueError(f"unknown order {entry.order!r} for {entry.show_id}")
            if entry.start_episode is not None and entry.start_season is None:
                raise ValueError(
                    f"{entry.show_id}: a starting episode needs a starting season"
                )
            if entry.start_date is not None and entry.start_season is None:
                raise ValueError(
                    f"{entry.show_id}: a start date needs a starting season"
                )
        return self


class ShowConfig(_Model):
    title: str
    folder: str
    family: str = "sitcom"
    slot: SlotFamily = "half"
    enable: bool = True

    airing_from: date | None = None
    airing_to: date | None = None
    eligibility: Eligibility = "window"

    order: Order = "episode"
    weight: float = Field(default=1.0, gt=0)
    cooldown_slots: int = Field(default=0, ge=0)
    """Minimum number of intervening slots before the show can recur."""

    aliases: list[str] = Field(default_factory=list)
    """Extra title forms used when matching bumps and folder names."""

    @model_validator(mode="after")
    def _check_window(self) -> "ShowConfig":
        if self.airing_from and self.airing_to and self.airing_to < self.airing_from:
            raise ValueError(f"{self.title}: airing_to is before airing_from")
        return self


FILLER_KINDS: frozenset[str] = frozenset({"ad_pod", "ident", "extra"})
"""Segment kinds that are filled from a pool rather than chosen from the roster.

Kept as one set because every piece of arithmetic that treats them alike -- the
break budget, which segments are "the last filler", which may grow to absorb the
slot's slack -- has to agree about what counts as filler, or a pod silently ends
up outside the budget.
"""


class ContinuitySegment(_Model):
    kind: Literal["episode", "bump", "ad_pod", "ident", "extra"]

    # bump
    subject: BumpSubject = "this"
    position: BumpPosition = "ANY"
    max_seconds: float | None = None

    # ad_pod / ident / extra
    seconds: int | None = None
    pod: str | None = None
    """Named pod target from ``ads.yaml``; ``seconds`` overrides it."""

    share: float | None = None
    """Fraction of the slot's remaining break budget (0-1).

    A fixed ``seconds`` cannot adapt to an episode that runs a minute long or
    short, which leaves the timeline with either a long tail of filler or no room
    for the closing bump. A share is computed from the actual budget, so a
    template stays balanced across the whole library.
    """

    guide: bool = False
    """True to also emit an XMLTV programme entry for this segment."""

    @model_validator(mode="after")
    def _check(self) -> "ContinuitySegment":
        if self.kind == "episode" and (self.seconds is not None or self.share is not None):
            raise ValueError("episode segments are sized by the episode, not by seconds")
        if self.kind in FILLER_KINDS and not (self.seconds or self.pod or self.share):
            raise ValueError(f"{self.kind} segment needs 'seconds', 'pod' or 'share'")
        if self.kind not in FILLER_KINDS and self.pod is not None:
            raise ValueError(f"{self.kind} segment cannot name a pod target")
        if self.share is not None and not 0 < self.share <= 1:
            raise ValueError("share must be between 0 and 1 (exclusive of 0)")
        if self.share is not None and (self.seconds or self.pod):
            raise ValueError("give a pod either 'share' or 'seconds', not both")
        return self


class BreakSlot(_Model):
    at: Literal["mid"] = "mid"
    after_percent: float = Field(default=50.0, gt=0, lt=100)
    segments: list[ContinuitySegment] = Field(default_factory=list)


class ContinuityTemplate(_Model):
    name: str
    segments: list[ContinuitySegment]
    mid: list[BreakSlot] = Field(default_factory=list)


class Daypart(_Model):
    """A contiguous run of the day filled by one or more shows."""

    start: time
    end: time | None = None
    """Exclusive end. ``None`` means "until the next daypart starts"."""

    shows: list[str] = Field(default_factory=list)
    family: SlotFamily | None = None
    template: str | None = None
    slots: int | None = Field(default=None, gt=0)
    """Fixed slot count; inferred from start/end when omitted."""

    title: str = ""

    @field_validator("start", "end", mode="before")
    @classmethod
    def _parse_time(cls, value: Any) -> Any:
        if value is None or value == "":
            return None
        if isinstance(value, time):
            return value
        return parse_hhmm(str(value))

    @model_validator(mode="after")
    def _check(self) -> "Daypart":
        if not self.shows:
            raise ValueError(f"daypart starting {self.start}: no shows listed")
        return self


class DayConfig(_Model):
    name: str = ""
    days: list[str] = Field(default_factory=lambda: ["mon"])
    """Weekday names this day file applies to (``mon``..``sun``)."""

    dayparts: list[Daypart]

    @field_validator("days", mode="before")
    @classmethod
    def _split_days(cls, value: Any) -> Any:
        if isinstance(value, str):
            return [part.strip() for part in value.replace(",", " ").split() if part.strip()]
        return value

    @field_validator("days")
    @classmethod
    def _check_days(cls, value: list[str]) -> list[str]:
        valid = {"mon", "tue", "wed", "thu", "fri", "sat", "sun"}
        normalised = [day.lower()[:3] for day in value]
        unknown = [day for day in normalised if day not in valid]
        if unknown:
            raise ValueError(f"unknown weekday(s): {', '.join(unknown)}")
        return normalised


class AlertsConfig(_Model):
    """Real emergency alerts, presented as EAS.

    Off by default. The poller is a separate command, so nothing here runs unless
    it is asked for -- emitting a day must stay deterministic and offline.
    """

    enabled: bool = False

    national_min: Literal["warning", "advisory"] = "warning"
    """Threshold for the national feed. ``warning`` is 警報 and above."""

    local_min: Literal["warning", "advisory"] = "advisory"
    """Threshold for the watched prefectures. ``advisory`` is 注意報 and above.

    Deliberately looser than the national feed: a fog advisory in Hokkaido is
    noise, a wind advisory where you live is information.
    """

    local_areas: tuple[str, ...] = ("13", "14", "12", "11")
    """Two-digit JMA prefecture prefixes: Tokyo, Kanagawa, Chiba, Saitama."""

    quake_national: float = Field(default=4.0, ge=1, le=7)
    """Fire when the national maximum intensity reaches this."""

    quake_local: float = Field(default=2.0, ge=1, le=7)
    """Fire when a watched prefecture reaches this."""

    min_gap_minutes: int = Field(default=10, ge=0, le=180)
    """Never air two alerts closer together than this.

    A severe night can produce several warnings in sequence; without a gap the
    channel stutters. Measured against real history, four alerts once landed in
    the same hour.
    """

    headline_cooldown_minutes: int = Field(default=60, ge=0, le=1440)
    """Don't read the same headline twice within this window, whoever it is for.

    JMA re-issues an active warning every ten minutes and lists each watched
    prefecture separately, so "Strong Wind Advisory" for Chiba and "Strong Wind
    Advisory" for Tokyo arrive minutes apart and are the same bulletin to a
    viewer. An escalation has a different headline and still airs.
    """

    max_age_minutes: int = Field(default=180, ge=5, le=1440)
    """Ignore bulletins older than this, so a stale one cannot interrupt."""

    duration_seconds: int = Field(default=44, ge=10, le=180)
    """How long the alert occupies the channel."""

    advisory_style: Literal["eas", "ticker"] = "eas"
    """How 注意報 advisories are presented.

    ``eas`` -- the same full EAS card a warning gets. ``ticker`` -- the quiet
    crawl bar composited over the programme for :attr:`ticker_seconds` (no tone,
    no voice, the show keeps playing), styled after the 1990s US WeatherStar
    displays. Warnings, 特別警報, earthquakes and tsunami always take the card.
    """

    ticker_seconds: int = Field(default=120, ge=10, le=600)
    """How long the advisory crawl bar stays on screen."""

    ticker_speed: int = Field(default=110, ge=40, le=400)
    """Crawl speed in pixels per second (the EAS card's crawl runs at 140)."""

    ticker_height_percent: float = Field(default=13.3, ge=6, le=30)
    """Height of the bar as a percentage of the frame height."""

    bursts: int = Field(default=3, ge=1, le=3)
    """How many times the SAME header is sent. Three is the standard."""

    tone_seconds: float = Field(default=8.0, ge=2, le=25)

    voice_dir: str | None = None
    """Folder of pre-rendered voice clips. Unset means silent alerts."""

    latin_font: str = "Liberation Mono"
    """Monospace face for the card. The classic EAS look is a character generator.

    ``Liberation Mono`` ships in the scheduler image; on Windows the resolver
    falls back through Consolas and Courier New, which are the same shape.
    """

    japanese_font: str = "IPAexGothic"
    """Japanese face. ``IPAexGothic`` is 3.3 MB and is what the image installs.

    On Windows the resolver falls back through Yu Gothic and MS Gothic, so a card
    can be rendered on the host without installing anything.
    """


class ChannelConfig(_Model):
    name: str = "Adult Swim"
    number: str = "1"
    tvg_id: str = "adultswim.1"
    group: str = "Nostalgia"
    logo: str | None = None
    grid: GridConfig = Field(default_factory=GridConfig)
    on_air_date: date | None = None
    """Wall-clock date that maps to the channel's "start"; defaults to today."""

    era_year: int | None = Field(default=None, ge=1900, le=2999)
    """The year the channel is *pretending* to be in.

    The timeline has to carry a real date so the stream and the EPG can be
    consumed today, but every era decision -- which spots, which bump look, which
    card style -- must use the year being recreated. Left unset it falls back to
    ``on_air_date``, then to ``bumps.generated.era_year``.
    """

    horizon_days: int = Field(default=3, ge=1, le=14)
    ffmpeg_path: str | None = None

    test_card: Literal["ntsc", "pal"] = "ntsc"
    """Which broadcast test pattern the web UI uses as its chrome.

    NTSC is the default and the correct one: [adult swim] was a US 525/60 NTSC
    channel, and Japan broadcast NTSC-J, which is the same system. PAL exists for
    a PAL variant of the channel, not because it would be more accurate here.
    """


class Resolution(_Model):
    width: int = 1280
    height: int = 720
    bitrate_kbps: int = 2500
    audio_bitrate_kbps: int = 160
    accel: str | None = None
    """Hardware encoder for the streamer: ``qsv``, ``vaapi``, ``nvenc``, ...

    Unset means software x264, which costs about a full core at 720p. A host with
    QuickSync should set ``qsv``; the streamer also needs the render node passed
    through, which ``docker-compose.yml`` does.
    """


class RootConfig(_Model):
    channel: ChannelConfig
    shows: dict[str, ShowConfig]
    continuity: dict[str, ContinuityTemplate]
    days: list[DayConfig]
    ads: AdsConfig = Field(default_factory=AdsConfig)
    bumps: BumpConfig = Field(default_factory=BumpConfig)
    watermark: WatermarkConfig = Field(default_factory=WatermarkConfig)
    programming: ProgrammingConfig = Field(default_factory=ProgrammingConfig)
    alerts: AlertsConfig = Field(default_factory=AlertsConfig)
    encoding: Resolution = Field(default_factory=Resolution)
    media_root: str = "media"

    @property
    def era_year(self) -> int:
        """The year the channel is pretending to be in.

        Never "this year": a nostalgia channel whose era follows the wall clock
        airs the wrong decade's spots and renders the wrong decade's cards.
        """
        if self.channel.era_year is not None:
            return self.channel.era_year
        if self.channel.on_air_date is not None:
            return self.channel.on_air_date.year
        return self.bumps.generated.era_year

    @model_validator(mode="after")
    def _cross_reference(self) -> "RootConfig":
        show_ids = set(self.shows)
        for show_id, show in self.shows.items():
            if show_id != show_id.lower():
                raise ValueError(f"show id {show_id!r} must be lowercase")
        for day in self.days:
            for part in day.dayparts:
                for show_id in part.shows:
                    if show_id not in show_ids:
                        raise ValueError(
                            f"daypart {part.start} references unknown show {show_id!r}"
                        )
                if part.template and part.template not in self.continuity:
                    raise ValueError(
                        f"daypart {part.start} references unknown template {part.template!r}"
                    )
                if part.family and part.family not in self.continuity:
                    pass
        default_templates = {f"default-{family}" for family in ("short", "half", "hour")}
        for name in default_templates:
            if name not in self.continuity:
                raise ValueError(f"continuity template {name!r} is required")
        return self


class ConfigError(RuntimeError):
    """Raised with a human-readable, multi-file validation report."""


def _read_yaml(path: Path) -> Any:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise ConfigError(f"missing config file: {path}") from exc
    try:
        return yaml.safe_load(text) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path.name}: invalid YAML\n{exc}") from exc


def _normalise_shows(raw: Any) -> dict[str, Any]:
    """Accept both the mapping form and a list of shows (id from ``id``/``folder``)."""
    if isinstance(raw, dict):
        out: dict[str, Any] = {}
        for key, value in raw.items():
            entry = dict(value or {})
            entry.setdefault("title", key.replace("-", " ").title())
            out[str(key)] = entry
        return out
    if isinstance(raw, list):
        out = {}
        for value in raw:
            entry = dict(value)
            show_id = entry.pop("id", None) or Path(str(entry.get("folder", ""))).name
            entry.setdefault("title", str(show_id).replace("-", " ").title())
            out[str(show_id)] = entry
        return out
    raise ConfigError("shows must be a mapping of id -> show, or a list with 'id'")


def _deep_merge(base: Any, override: Any) -> Any:
    """Merge *override* over *base*: mappings recurse, everything else replaces."""
    if isinstance(base, dict) and isinstance(override, dict):
        merged = dict(base)
        for key, value in override.items():
            merged[key] = _deep_merge(base[key], value) if key in base else value
        return merged
    return override


def _root_config_dir(config_dir: Path) -> Path:
    """The project's top-level ``config/`` for any channel config directory."""
    config_dir = Path(config_dir)
    if config_dir.name == "config":
        return config_dir
    # config/channels/<id> -> config
    if config_dir.parent.name == "channels" and config_dir.parent.parent.name == "config":
        return config_dir.parent.parent
    return config_dir


def load_defaults(config_dir: Path) -> dict[str, Any]:
    """The shared ``defaults:`` block from ``config/channels.yaml``, if any.

    One place for the settings every channel agrees on (the era window, the
    encoding, the grid quantum). A channel's own file still wins wherever it
    says something, so a channel can always opt out of a shared value.
    """
    registry = _root_config_dir(config_dir) / "channels.yaml"
    if not registry.is_file():
        return {}
    try:
        raw = _read_yaml(registry)
    except ConfigError:
        return {}
    if not isinstance(raw, dict):
        return {}
    defaults = raw.get("defaults")
    return defaults if isinstance(defaults, dict) else {}


def load_config(config_dir: Path, *, defaults: dict[str, Any] | None = None) -> RootConfig:
    """Load and cross-validate the whole config directory."""
    config_dir = Path(config_dir)
    if defaults is None:
        defaults = load_defaults(config_dir)
    errors: list[str] = []

    def load(name: str, *, required: bool = True) -> Any:
        path = config_dir / name
        if not path.exists():
            if required:
                errors.append(f"missing required file: {name}")
            return {}
        try:
            return _read_yaml(path)
        except ConfigError as exc:
            errors.append(str(exc))
            return {}

    raw_channel = load("channel.yaml")
    raw_shows = load("shows.yaml")
    raw_continuity = load("continuity.yaml", required=False)
    if not raw_continuity:
        # Continuity is shared by default: a secondary channel that does not
        # override it inherits the root channel's templates, so the two channels
        # cannot drift apart by accident. A channel that wants its own break
        # shape drops a continuity.yaml in its folder and that wins.
        root_continuity = _root_config_dir(config_dir) / "continuity.yaml"
        if root_continuity.is_file() and root_continuity.resolve() != (config_dir / "continuity.yaml").resolve():
            try:
                raw_continuity = _read_yaml(root_continuity)
            except ConfigError as exc:
                errors.append(str(exc))
        if not raw_continuity:
            errors.append("missing required file: continuity.yaml")
    raw_ads = load("ads.yaml", required=False)
    raw_bumps = load("bumps.yaml", required=False)

    # Shared defaults sit *under* the channel's own files: anything the channel
    # states wins, and a key it leaves out falls back to the project default.
    if defaults:
        raw_channel = _deep_merge(defaults.get("channel") or {}, raw_channel)
        raw_ads = _deep_merge(defaults.get("ads") or {}, raw_ads)
        raw_bumps = _deep_merge(defaults.get("bumps") or {}, raw_bumps)

    days: list[dict[str, Any]] = []
    for path in sorted((config_dir / "days").glob("*.y*ml")):
        data = load(f"days/{path.name}")
        if not data:
            continue
        entries = data.get("days", data)
        if isinstance(entries, dict):
            entries = [entries]
        for entry in entries:
            item = dict(entry)
            item.setdefault("name", path.stem)
            days.append(item)
    if not days:
        errors.append("no day files found under config/days/*.yaml")

    if errors:
        raise ConfigError("Configuration is invalid:\n  - " + "\n  - ".join(errors))

    payload: dict[str, Any] = {
        "channel": raw_channel.get("channel", raw_channel),
        "shows": _normalise_shows(raw_shows.get("shows", raw_shows)),
        "continuity": raw_continuity.get("continuity", raw_continuity),
        "days": days,
        "media_root": raw_channel.get("media_root") or "media",
    }
    if raw_ads:
        payload["ads"] = raw_ads.get("ads", raw_ads)
    if raw_bumps:
        payload["bumps"] = raw_bumps.get("bumps", raw_bumps)
    raw_watermark = load("watermark.yaml", required=False)
    if defaults.get("watermark"):
        raw_watermark = _deep_merge(defaults["watermark"], raw_watermark)
    if raw_watermark:
        watermark = dict(raw_watermark.get("watermark", raw_watermark))
        # The image is documented as relative to the channel's config directory,
        # but nothing resolved it: a secondary channel's `cn-logo.png` was looked
        # up in the process working directory, so the overlay card silently
        # failed and the channel aired with no corner bug at all.
        image = watermark.get("image")
        if image and not Path(image).is_absolute():
            watermark["image"] = str((config_dir / image).resolve())
        payload["watermark"] = watermark
    raw_programming = load("programming.yaml", required=False)
    if raw_programming:
        payload["programming"] = raw_programming.get("programming", raw_programming)
    # Alerts are project-wide: one bulletin interrupts every channel, so the
    # settings live at the top level and a channel's own alerts.yaml (if it has
    # one) only overrides them.
    root_alerts = _root_config_dir(config_dir) / "alerts.yaml"
    raw_alerts: Any = {}
    if root_alerts.is_file() and root_alerts.resolve() != (config_dir / "alerts.yaml").resolve():
        try:
            raw_alerts = _read_yaml(root_alerts)
        except ConfigError:
            raw_alerts = {}
    own_alerts = load("alerts.yaml", required=False)
    if own_alerts:
        raw_alerts = _deep_merge(raw_alerts, own_alerts)
    if raw_alerts:
        payload["alerts"] = raw_alerts.get("alerts", raw_alerts)
    # `encoding` lives in channel.yaml beside `channel`, but it is a top-level
    # field on RootConfig. Without this it silently fell back to the defaults, so
    # every setting under `encoding:` was ignored -- including `accel`, which is
    # why a QuickSync host still ran software x264.
    raw_encoding = raw_channel.get("encoding")
    if raw_encoding:
        payload["encoding"] = raw_encoding
    elif defaults.get("encoding"):
        payload["encoding"] = defaults["encoding"]

    try:
        return RootConfig.model_validate(payload)
    except ValidationError as exc:
        raise ConfigError("Configuration is invalid:\n" + _format_validation(exc)) from exc


def _format_validation(exc: ValidationError) -> str:
    lines = []
    for error in exc.errors():
        location = ".".join(str(part) for part in error["loc"]) or "<root>"
        lines.append(f"  - {location}: {error['msg']}")
    return "\n".join(lines)


def dump_config(config: RootConfig) -> str:
    """Serialise a resolved config (used by ``nostalgia doctor --dump-config``)."""
    return yaml.safe_dump(config.model_dump(mode="json"), sort_keys=False)


def parse_optional_date(value: Any) -> date | None:
    if value in (None, "", "null"):
        return None
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    return date.fromisoformat(str(value))


@dataclass(frozen=True, slots=True)
class ChannelRef:
    """One channel in the project registry."""

    id: str
    config_dir: Path
    config: RootConfig
    enabled: bool = True


def load_channels(config_dir: Path) -> list[ChannelRef]:
    """Load every channel listed in ``config/channels.yaml``.

    A project with no registry file is a single-channel project: the root
    ``config/`` is the only channel, which keeps every existing deployment and
    test working unchanged.
    """
    config_dir = Path(config_dir)
    registry = config_dir / "channels.yaml"
    if not registry.is_file():
        return [
            ChannelRef(
                id="adult-swim",
                config_dir=config_dir,
                config=load_config(config_dir),
                enabled=True,
            )
        ]
    raw = _read_yaml(registry)
    entries = raw.get("channels", raw) if isinstance(raw, dict) else raw
    if not isinstance(entries, list) or not entries:
        raise ConfigError("channels.yaml must list at least one channel")
    defaults = raw.get("defaults") if isinstance(raw, dict) else None
    defaults = defaults if isinstance(defaults, dict) else {}
    refs: list[ChannelRef] = []
    seen_ids: set[str] = set()
    seen_numbers: set[str] = set()
    seen_tvg: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise ConfigError("channels.yaml: each channel must be a mapping")
        channel_id = str(entry.get("id") or "").strip()
        if not channel_id:
            raise ConfigError("channels.yaml: every channel needs an `id`")
        if channel_id in seen_ids:
            raise ConfigError(f"channels.yaml: duplicate channel id {channel_id!r}")
        seen_ids.add(channel_id)
        relative = str(entry.get("config") or ".")
        channel_config_dir = (config_dir / relative).resolve()
        config = load_config(channel_config_dir, defaults=defaults)
        number = config.channel.number
        tvg_id = config.channel.tvg_id
        if number in seen_numbers:
            raise ConfigError(
                f"channels.yaml: channel number {number!r} is used by more than one channel"
            )
        if tvg_id in seen_tvg:
            raise ConfigError(
                f"channels.yaml: tvg_id {tvg_id!r} is used by more than one channel"
            )
        seen_numbers.add(number)
        seen_tvg.add(tvg_id)
        refs.append(
            ChannelRef(
                id=channel_id,
                config_dir=channel_config_dir,
                config=config,
                enabled=bool(entry.get("enabled", True)),
            )
        )
    return refs


__all__ = [
    "AdPodTarget",
    "AdsConfig",
    "BreakSlot",
    "DEFAULT_EXTRAS_CHANCE",
    "BumpConfig",
    "BumpGeneratedConfig",
    "ChannelConfig",
    "ChannelRef",
    "ConfigError",
    "ContinuitySegment",
    "ContinuityTemplate",
    "DayConfig",
    "Daypart",
    "FAMILY_QUANTA",
    "FILLER_KINDS",
    "GridConfig",
    "Resolution",
    "OrderMode",
    "ProgrammingConfig",
    "ProgrammingEntry",
    "ProgrammingMode",
    "RootConfig",
    "ShowConfig",
    "WatermarkConfig",
    "dump_config",
    "load_channels",
    "load_config",
    "load_defaults",
    "parse_duration_ms",
    "parse_optional_date",
]
