"""Emergency alerts: decisions, the SAME header, and the splice.

The feeds are not fetched here. Every test works from a literal payload shaped
like the real one, so the suite stays offline and deterministic -- which is the
same reason the poller writes a file instead of being called during emit.
"""

from __future__ import annotations

import json
import time
from dataclasses import replace
from pathlib import Path

import pytest

from nostalgia import alerts
from nostalgia.config import load_config
from nostalgia.paths import Paths
from nostalgia.pipeline import _splice_alerts
from nostalgia.plan import Plan, PlannedItem


# ------------------------------------------------------------------ fixtures
def _quake(origin: str, *, anm: str, mag: str, maxi: str,
           prefectures: dict[str, str]) -> dict:
    return {
        "at": origin,
        "anm": anm,
        "en_anm": anm,
        "mag": mag,
        "maxi": maxi,
        "int": [{"code": code, "maxi": value} for code, value in prefectures.items()],
    }


def _warning(issued: str, area: str, code: int, status: str = "発表") -> dict:
    return {
        "reportDatetime": issued,
        "warning": {
            "class10Items": [
                {"areaCode": area, "kinds": [{"code": str(code), "status": status}]}
            ]
        },
    }


THRESHOLDS = alerts.Thresholds(
    national_min="warning",
    local_min="advisory",
    local_areas=("13", "14", "12", "11"),
    quake_national=4.0,
    quake_local=2.0,
    min_gap_minutes=10,
)


# ----------------------------------------------------------------- decisions
def test_quake_fires_on_national_intensity():
    events = [_quake("2026-12-03T13:01:00+09:00", anm="Kumamoto", mag="4.5",
                     maxi="4", prefectures={"43": "4"})]
    found = alerts.decide_quakes(events, THRESHOLDS)
    assert len(found) == 1
    assert found[0].kind == "earthquake"
    assert found[0].event_code == "EQW"


def test_quake_fires_on_local_intensity_only():
    """震度2 in Tokyo is below the national bar but above the local one."""
    events = [_quake("2026-11-21T19:09:00+09:00", anm="Boso", mag="4.9",
                     maxi="2", prefectures={"13": "2", "12": "1"})]
    found = alerts.decide_quakes(events, THRESHOLDS)
    assert len(found) == 1


def test_quake_below_both_thresholds_is_ignored():
    """震度2 in a prefecture that is *not* watched stays quiet."""
    events = [_quake("2026-11-21T19:09:00+09:00", anm="Boso", mag="4.9",
                     maxi="2", prefectures={"43": "2"})]
    assert alerts.decide_quakes(events, THRESHOLDS) == []


def test_quake_duplicates_collapse_to_one_alert():
    """The list repeats each event per bulletin series.

    The 震度速報 has no epicentre yet and the 震源・震度情報 fills it in, so
    keying on ``(at, anm)`` leaves both and every quake fires twice.
    """
    origin = "2026-12-03T13:01:00+09:00"
    events = [
        _quake(origin, anm="", mag="", maxi="4", prefectures={"43": "4"}),
        _quake(origin, anm="Kumamoto", mag="4.5", maxi="4", prefectures={"43": "4"}),
    ]
    found = alerts.decide_quakes(events, THRESHOLDS)
    assert len(found) == 1
    # The richer record wins, so the epicentre is not lost.
    assert found[0].area_ja == "Kumamoto"


def test_weather_warning_fires_nationally():
    records = [_warning("2026-12-18T21:27:00+09:00", "011000", 25)]
    found = alerts.decide_weather(records, THRESHOLDS)
    assert len(found) == 1
    assert found[0].headline == "Storm Warning"


def test_weather_advisory_only_fires_for_watched_prefectures():
    """A fog advisory in Hokkaido is noise; a wind advisory in Chiba is not."""
    hokkaido = [_warning("2026-12-19T16:05:00+09:00", "011000", 15)]
    chiba = [_warning("2026-12-19T16:05:00+09:00", "120010", 15)]
    assert alerts.decide_weather(hokkaido, THRESHOLDS) == []
    assert len(alerts.decide_weather(chiba, THRESHOLDS)) == 1


def test_weather_matches_sub_region_codes():
    """The archive lists 130010, never 130000.

    Matching the full prefecture code means the watched areas never fire at all.
    """
    records = [_warning("2026-12-19T16:19:00+09:00", "140010", 15)]
    found = alerts.decide_weather(records, THRESHOLDS)
    assert len(found) == 1
    assert found[0].area_en == "Kanagawa"


def test_weather_cleared_bulletin_is_ignored():
    records = [_warning("2026-12-19T16:05:00+09:00", "120010", 15, status="解除")]
    assert alerts.decide_weather(records, THRESHOLDS) == []


def test_weather_sub_regions_collapse_to_one_alert():
    """120010 and 120020 are both Chiba; one bulletin must not fire twice."""
    records = [
        _warning("2026-12-19T16:05:00+09:00", "120010", 15),
        _warning("2026-12-19T16:05:00+09:00", "120020", 15),
    ]
    assert len(alerts.decide_weather(records, THRESHOLDS)) == 1


# -------------------------------------------------------------------- select
def _alert(issued_ms: int, headline: str = "Storm Warning") -> alerts.Alert:
    return alerts.Alert(
        kind="weather", issued_ms=issued_ms, headline=headline,
        headline_ja="暴風警報", area_ja="東京都", area_en="Tokyo",
        detail="", crawl="", event_code="SWW", area_code="130010",
    )


def test_select_drops_stale_bulletins():
    now = 1_000_000_000_000
    old = _alert(now - 4 * 60 * 60 * 1000)
    fresh = _alert(now - 60 * 1000)
    chosen = alerts.select([old, fresh], now_ms=now, max_age_minutes=180)
    assert chosen == [fresh]


def test_select_enforces_the_cooldown():
    """A severe night can produce several warnings in sequence."""
    now = 1_000_000_000_000
    first = _alert(now - 20 * 60 * 1000, "Storm Warning")
    second = _alert(now - 15 * 60 * 1000, "Heavy Rain Warning")
    third = _alert(now - 2 * 60 * 1000, "Flood Warning")
    chosen = alerts.select(
        [first, second, third], now_ms=now, min_gap_minutes=10
    )
    # first and second are 5 minutes apart, so only one survives; third is far
    # enough from first to be kept.
    assert [alert.headline for alert in chosen] == ["Storm Warning", "Flood Warning"]


def test_select_skips_already_aired():
    now = 1_000_000_000_000
    alert = _alert(now - 60 * 1000)
    chosen = alerts.select([alert], now_ms=now, already_aired=[alert.key()])
    assert chosen == []


# --------------------------------------------------------------- SAME header
def test_same_header_is_structurally_valid():
    alert = _alert(1_766_000_000_000)
    header = alerts.same_header(alert)
    assert header.startswith("ZCZC-SWW-047-130010+0030-")
    assert header.endswith("-KNX/NWS-")
    # ZCZC + 3 fields + purge + stamp + sender, all dash separated.
    assert len(header.split("-")) == 7


def test_same_baud_is_the_standard():
    """520.83 baud, mark 4 cycles/bit, space 3 cycles/bit.

    ``5205/6`` is 867.5 baud -- 1.67x too fast -- and sounds "wonky but similar".
    """
    assert alerts.SAME_BAUD == pytest.approx(520.8333, abs=1e-3)
    assert alerts.SAME_MARK / alerts.SAME_BAUD == pytest.approx(4.0, abs=1e-3)
    assert alerts.SAME_SPACE / alerts.SAME_BAUD == pytest.approx(3.0, abs=1e-3)


def test_same_burst_length_matches_the_bit_count():
    header = alerts.same_header(_alert(1_766_000_000_000))
    bits = alerts._bits(
        bytes([alerts.SAME_PREAMBLE] * alerts.SAME_PREAMBLE_LEN) + header.encode()
    )
    samples = alerts._afsk(bits)
    assert len(samples) / alerts.SAMPLE_RATE == pytest.approx(
        len(bits) / alerts.SAME_BAUD, abs=0.01
    )


# -------------------------------------------------------------------- splice
def _alerts_config(**overrides):
    """The real config with alerts enabled, since pydantic models are not dataclasses."""
    from nostalgia.config import AlertsConfig

    base = load_config(Path(__file__).resolve().parents[1] / "config").alerts
    return AlertsConfig(**{**base.model_dump(), "enabled": True, **overrides})


def _plan(tmp_path: Path, *, start_ms: int, end_ms: int) -> Plan:
    plan = Plan(day=__import__("datetime").date(2026, 12, 19),
                channel_name="Adult Swim", channel_number="1",
                tvg_id="adultswim.1")
    plan.day_start_ms = start_ms
    plan.day_end_ms = end_ms
    plan.items = [
        PlannedItem(item_id="a", kind="episode", start_ms=start_ms,
                    end_ms=start_ms + 600_000, asset_key="x", path="a.mp4"),
        PlannedItem(item_id="b", kind="bump", start_ms=start_ms + 600_000,
                    end_ms=start_ms + 630_000, asset_key="y", path="b.mp4"),
    ]
    return plan


def test_splice_inserts_at_a_boundary_and_shifts_the_rest(tmp_path: Path):
    library = tmp_path / "lib"
    library.mkdir()
    paths = Paths(library)
    paths.ensure_runtime_dirs()
    config = load_config(Path(__file__).resolve().parents[1] / "config")
    config = config.model_copy(update={"alerts": _alerts_config()})

    clip = paths.media("derived", "alerts", "test.mp4")
    clip.parent.mkdir(parents=True, exist_ok=True)
    clip.write_bytes(b"not really a video")

    now = int(time.time() * 1000)
    state = {
        "aired": [],
        "pending": [{
            "key": "k", "headline": "Storm Warning", "area": "Tokyo",
            "path": str(clip), "start_ms": now + 60_000,
        }],
    }
    (paths.data_dir / "alerts.json").write_text(json.dumps(state), encoding="utf-8")

    plan = _plan(tmp_path, start_ms=now, end_ms=now + 3_600_000)
    inserted = _splice_alerts(plan, config, paths)
    assert inserted == 1

    kinds = [item.kind for item in plan.items]
    assert kinds == ["episode", "alert", "bump"]
    # No overlap, and the bump moved by exactly the alert's duration.
    episode, alert, bump = plan.items
    assert alert.start_ms == episode.end_ms
    assert bump.start_ms == alert.end_ms
    assert alert.end_ms - alert.start_ms == config.alerts.duration_seconds * 1000


def test_splice_keeps_the_entry_pending_for_the_next_rebuild(tmp_path: Path):
    """`emit` rebuilds the day from scratch, so clearing the list drops the alert."""
    library = tmp_path / "lib"
    library.mkdir()
    paths = Paths(library)
    paths.ensure_runtime_dirs()
    config = load_config(Path(__file__).resolve().parents[1] / "config")
    config = config.model_copy(update={"alerts": _alerts_config()})

    clip = paths.media("derived", "alerts", "test.mp4")
    clip.parent.mkdir(parents=True, exist_ok=True)
    clip.write_bytes(b"x")

    now = int(time.time() * 1000)
    state = {"aired": [], "pending": [{
        "key": "k", "headline": "Storm Warning", "area": "Tokyo",
        "path": str(clip), "start_ms": now + 60_000,
    }]}
    (paths.data_dir / "alerts.json").write_text(json.dumps(state), encoding="utf-8")

    plan = _plan(tmp_path, start_ms=now, end_ms=now + 3_600_000)
    _splice_alerts(plan, config, paths)

    after = json.loads((paths.data_dir / "alerts.json").read_text(encoding="utf-8"))
    assert len(after["pending"]) == 1

    # A second rebuild splices it again rather than losing it.
    again = _plan(tmp_path, start_ms=now, end_ms=now + 3_600_000)
    assert _splice_alerts(again, config, paths) == 1


def test_poll_stamps_a_start_time_emit_can_still_use(tmp_path: Path):
    """The poller and the emitter run on different intervals.

    An alert stamped at poll time is already past by the time emit looks at it,
    and `_splice_alerts` drops anything whose moment has gone -- silently, which
    looks exactly like the feature not working.
    """
    from nostalgia import cli

    library = tmp_path / "lib"
    library.mkdir()
    paths = Paths(library)
    paths.ensure_runtime_dirs()
    config = load_config(Path(__file__).resolve().parents[1] / "config")
    config = config.model_copy(update={"alerts": _alerts_config()})
    (paths.data_dir / "alerts.json").write_text(
        json.dumps({"aired": [], "pending": []}), encoding="utf-8"
    )

    now = int(time.time() * 1000)
    fresh = alerts.Alert(
        kind="weather", issued_ms=now - 60_000, headline="Storm Warning",
        headline_ja="暴風警報", area_ja="東京都", area_en="Tokyo",
        detail="", crawl="", event_code="SWW", area_code="130010",
    )
    original = alerts.poll
    alerts.poll = lambda thresholds, **kwargs: [fresh]
    try:
        args = type("Args", (), {"alerts_command": "poll", "dry_run": False,
                                 "force": False})()
        cli._cmd_alerts(args, config, paths)
    finally:
        alerts.poll = original

    entry = json.loads((paths.data_dir / "alerts.json").read_text())["pending"][0]
    # Still in the future when emit runs, so the splice does not drop it.
    assert entry["start_ms"] > now
    assert entry["start_ms"] <= now + cli.ALERT_LEAD_MS + 5_000


def test_splice_ignores_a_missing_file(tmp_path: Path):
    library = tmp_path / "lib"
    library.mkdir()
    paths = Paths(library)
    paths.ensure_runtime_dirs()
    config = load_config(Path(__file__).resolve().parents[1] / "config")
    config = config.model_copy(update={"alerts": _alerts_config()})

    now = int(time.time() * 1000)
    state = {"aired": [], "pending": [{
        "key": "k", "headline": "Storm Warning", "area": "Tokyo",
        "path": str(tmp_path / "gone.mp4"), "start_ms": now + 60_000,
    }]}
    (paths.data_dir / "alerts.json").write_text(json.dumps(state), encoding="utf-8")

    plan = _plan(tmp_path, start_ms=now, end_ms=now + 3_600_000)
    assert _splice_alerts(plan, config, paths) == 0
    assert [item.kind for item in plan.items] == ["episode", "bump"]


def test_splice_puts_the_alert_in_the_guide(tmp_path: Path):
    """The guide and the screen come from one object, so they cannot disagree.

    An alert that pre-empts a programme is exactly what a viewer looks up, so it
    has to be in the EPG as well as in the playout.
    """
    library = tmp_path / "lib"
    library.mkdir()
    paths = Paths(library)
    paths.ensure_runtime_dirs()
    config = load_config(Path(__file__).resolve().parents[1] / "config")
    config = config.model_copy(update={"alerts": _alerts_config()})

    clip = paths.media("derived", "alerts", "test.mp4")
    clip.parent.mkdir(parents=True, exist_ok=True)
    clip.write_bytes(b"x")

    now = int(time.time() * 1000)
    state = {"aired": [], "pending": [{
        "key": "k", "headline": "Storm Warning", "area": "Tokyo",
        "path": str(clip), "start_ms": now + 60_000,
    }]}
    (paths.data_dir / "alerts.json").write_text(json.dumps(state), encoding="utf-8")

    plan = _plan(tmp_path, start_ms=now, end_ms=now + 3_600_000)
    _splice_alerts(plan, config, paths)
    alert = next(item for item in plan.items if item.kind == "alert")
    assert alert.guide is True


def test_poll_queues_what_it_renders(tmp_path: Path):
    """`emit` reads `pending`; a poll that only renders is never spliced.

    That failure looks exactly like the feature not working, so it is worth a test.
    """
    from nostalgia import cli

    library = tmp_path / "lib"
    library.mkdir()
    paths = Paths(library)
    paths.ensure_runtime_dirs()
    config = load_config(Path(__file__).resolve().parents[1] / "config")
    config = config.model_copy(update={"alerts": _alerts_config()})

    now = int(time.time() * 1000)
    state = {"aired": [], "pending": []}
    (paths.data_dir / "alerts.json").write_text(json.dumps(state), encoding="utf-8")

    # A fresh alert, so the age filter keeps it.
    fresh = alerts.Alert(
        kind="weather", issued_ms=now - 60_000, headline="Storm Warning",
        headline_ja="暴風警報", area_ja="東京都", area_en="Tokyo",
        detail="", crawl="", event_code="SWW", area_code="130010",
    )
    original = alerts.poll
    alerts.poll = lambda thresholds, **kwargs: [fresh]
    try:
        args = type("Args", (), {"alerts_command": "poll", "dry_run": False,
                                 "force": False})()
        assert cli._cmd_alerts(args, config, paths) == 0
    finally:
        alerts.poll = original

    after = json.loads((paths.data_dir / "alerts.json").read_text(encoding="utf-8"))
    assert len(after["pending"]) == 1
    assert after["pending"][0]["headline"] == "Storm Warning"
    assert after["pending"][0]["start_ms"] > 0


def test_splice_drops_an_expired_entry_even_when_nothing_is_inserted(tmp_path: Path):
    """A stale pending entry must go, or the scheduler loop emits forever.

    The loop emits every poll while `pending` is non-empty. An entry whose
    airing window has closed can never be spliced again, so leaving it in the
    list rebuilt the whole horizon every two minutes -- and a rebuild mid-show
    re-planned the rest of the day onto different episodes.
    """
    library = tmp_path / "lib"
    library.mkdir()
    paths = Paths(library)
    paths.ensure_runtime_dirs()
    config = load_config(Path(__file__).resolve().parents[1] / "config")
    config = config.model_copy(update={"alerts": _alerts_config()})

    now = int(time.time() * 1000)
    stale = {
        "key": "k", "headline": "High Wave Advisory", "area": "Tokyo",
        "path": str(tmp_path / "gone.mp4"),
        # Long past, so it can never be spliced again.
        "start_ms": now - 3_600_000,
    }
    state = {"aired": [stale], "pending": [stale]}
    (paths.data_dir / "alerts.json").write_text(json.dumps(state), encoding="utf-8")

    plan = _plan(tmp_path, start_ms=now, end_ms=now + 3_600_000)
    assert _splice_alerts(plan, config, paths) == 0

    after = json.loads((paths.data_dir / "alerts.json").read_text(encoding="utf-8"))
    assert after["pending"] == []
    # The aired log is not touched -- only the queue is pruned.
    assert len(after["aired"]) == 1


def test_pending_count_ignores_expired_entries(tmp_path: Path, capsys):
    """The loop's guard has to agree with the splice, or it keeps spinning."""
    from nostalgia import cli

    library = tmp_path / "lib"
    library.mkdir()
    paths = Paths(library)
    paths.ensure_runtime_dirs()
    config = load_config(Path(__file__).resolve().parents[1] / "config")
    config = config.model_copy(update={"alerts": _alerts_config()})

    now = int(time.time() * 1000)
    state = {
        "aired": [],
        "pending": [{
            "key": "k", "headline": "High Wave Advisory", "area": "Tokyo",
            "path": "x.mp4", "start_ms": now - 3_600_000,
        }],
    }
    (paths.data_dir / "alerts.json").write_text(json.dumps(state), encoding="utf-8")

    args = type("Args", (), {"alerts_command": "pending-count"})()
    assert cli._cmd_alerts(args, config, paths) == 0
    assert capsys.readouterr().out.strip() == "0"
    after = json.loads((paths.data_dir / "alerts.json").read_text(encoding="utf-8"))
    assert after["pending"] == []


# --------------------------------------------------------------------- voice
def _voice_dir(tmp_path: Path, *names: str) -> Path:
    """A voice library holding exactly *names*, each a valid tiny wav."""
    folder = tmp_path / "voice"
    folder.mkdir()
    for name in names:
        (folder / f"{name}.wav").write_bytes(b"RIFF" + b"\0" * 60)
    return folder


def _weather_alert(area_en: str = "Tokyo") -> alerts.Alert:
    return alerts.Alert(
        kind="weather", issued_ms=0, headline="Storm Warning",
        headline_ja="暴風警報", area_ja="東京都", area_en=area_en,
        detail="", crawl="", event_code="SWW", area_code="130010",
    )


def test_voice_says_the_sentence_in_order(tmp_path: Path):
    """The templates are lead-ins that stop before the variable parts, so the
    sentence is assembled: "has issued a" + event + "for" + place."""
    from nostalgia import cli

    voice = _voice_dir(
        tmp_path, "tmpl_weather_warning", "event_storm_warning",
        "word_for", "pref_tokyo",
    )
    clips = cli._voice_clips(_weather_alert(), voice)

    assert [c.stem for c in clips] == [
        "tmpl_weather_warning", "event_storm_warning", "word_for", "pref_tokyo",
    ]


def test_voice_names_the_actual_prefecture(tmp_path: Path):
    """A Kanagawa alert must not fall back to the Tokyo clip."""
    from nostalgia import cli

    voice = _voice_dir(
        tmp_path, "tmpl_weather_warning", "event_storm_warning",
        "word_for", "pref_tokyo", "pref_kanagawa",
    )
    clips = cli._voice_clips(_weather_alert("Kanagawa"), voice)

    assert clips[-1].stem == "pref_kanagawa"


def test_voice_skips_a_missing_prefecture_rather_than_the_whole_alert(tmp_path: Path):
    """A silent place is better than a silent alert."""
    from nostalgia import cli

    voice = _voice_dir(
        tmp_path, "tmpl_weather_warning", "event_storm_warning", "word_for"
    )
    clips = cli._voice_clips(_weather_alert("Okinawa"), voice)

    assert [c.stem for c in clips] == [
        "tmpl_weather_warning", "event_storm_warning", "word_for",
    ]


def test_voice_quake_names_the_epicentre(tmp_path: Path):
    from nostalgia import cli

    voice = _voice_dir(tmp_path, "tmpl_quake_report", "pref_ibaraki")
    quake = alerts.Alert(
        kind="earthquake", issued_ms=0, headline="Earthquake", headline_ja="地震",
        area_ja="茨城県", area_en="Ibaraki", detail="", crawl="",
        event_code="EQW", area_code="080010",
    )

    assert [c.stem for c in cli._voice_clips(quake, voice)] == [
        "tmpl_quake_report", "pref_ibaraki",
    ]


def test_voice_is_empty_when_the_library_is_absent(tmp_path: Path):
    from nostalgia import cli

    assert cli._voice_clips(_weather_alert(), tmp_path / "nope") == []


# ---------------------------------------------------------------------- crawl
def test_crawl_is_not_baked_into_the_card():
    """A still card freezes the crawl at t=0, where x=w puts it off-screen.

    The crawl therefore has to be a filter on the video, not on the card. This
    is a source-level check because rendering a card needs real fonts, which the
    test environment does not have.
    """
    import inspect

    from nostalgia import alerts as eas

    card_source = inspect.getsource(eas.render_card)
    video_source = inspect.getsource(eas.render_video)

    assert "_crawl(" not in card_source
    assert "_crawl(" in video_source


def test_crawl_filter_moves_with_time():
    from nostalgia import alerts as eas

    expr = eas._crawl("EMERGENCY", font=Path("f.ttf"), size=30, colour="white", y=640)

    assert "mod(t*140" in expr
    assert "x=w-mod" in expr


def test_render_video_animates_the_crawl_when_given_one(tmp_path: Path, monkeypatch):
    """The crawl filter has to reach ffmpeg, or the bar never appears."""
    from nostalgia import alerts as eas

    seen: list[list[str]] = []

    class _Done:
        returncode = 0
        stderr = ""

    def fake_run(command, **kwargs):
        seen.append(command)
        Path(command[-1]).write_bytes(b"\0")
        return _Done()

    monkeypatch.setattr(eas.subprocess, "run", fake_run)
    eas.render_video(
        card=tmp_path / "card.png",
        audio=tmp_path / "a.wav",
        target=tmp_path / "out.mp4",
        width=1280, height=720,
        crawl="EMERGENCY - TOKYO -",
        crawl_font=Path("f.ttf"),
        crawl_stop_seconds=26.0,
    )

    command = seen[0]
    assert "-vf" in command
    vf = command[command.index("-vf") + 1]
    assert "drawtext" in vf
    assert "mod(t*140" in vf
    assert "enable='lt(t,26.0)'" in vf


def test_render_video_omits_the_filter_without_a_crawl(tmp_path: Path, monkeypatch):
    from nostalgia import alerts as eas

    seen: list[list[str]] = []

    class _Done:
        returncode = 0
        stderr = ""

    def fake_run(command, **kwargs):
        seen.append(command)
        Path(command[-1]).write_bytes(b"\0")
        return _Done()

    monkeypatch.setattr(eas.subprocess, "run", fake_run)
    eas.render_video(
        card=tmp_path / "card.png",
        audio=tmp_path / "a.wav",
        target=tmp_path / "out.mp4",
        width=1280, height=720,
    )

    assert "-vf" not in seen[0]


def _area_alert(
    issued_ms: int, headline: str, area_en: str, area_ja: str, area_code: str
) -> alerts.Alert:
    return alerts.Alert(
        kind="weather", issued_ms=issued_ms, headline=headline,
        headline_ja="強風注意報", area_ja=area_ja, area_en=area_en,
        detail="", crawl="", event_code="SWW", area_code=area_code,
    )


def test_select_does_not_repeat_a_headline_for_another_area():
    """Chiba's Strong Wind Advisory then Tokyo's is one bulletin to a viewer."""
    now = 1_000_000_000_000
    chiba = _area_alert(now - 11 * 60_000, "Strong Wind Advisory", "Chiba", "千葉県", "120030")
    tokyo = _area_alert(now - 60_000, "Strong Wind Advisory", "Tokyo", "東京都", "130030")
    chosen = alerts.select(
        [chiba, tokyo], now_ms=now, min_gap_minutes=10,
        headline_cooldown_minutes=60, already_aired=[chiba.key()],
    )
    assert chosen == []


def test_select_collapses_same_headline_across_areas_in_one_batch():
    now = 1_000_000_000_000
    chiba = _area_alert(now - 35 * 60_000, "Strong Wind Advisory", "Chiba", "千葉県", "120030")
    tokyo = _area_alert(now - 15 * 60_000, "Strong Wind Advisory", "Tokyo", "東京都", "130030")
    chosen = alerts.select(
        [chiba, tokyo], now_ms=now, min_gap_minutes=10, headline_cooldown_minutes=60,
    )
    assert chosen == [chiba]


def test_select_allows_a_headline_again_after_the_cooldown():
    now = 1_000_000_000_000
    earlier = _area_alert(now - 70 * 60_000, "Strong Wind Advisory", "Chiba", "千葉県", "120030")
    later = _area_alert(now - 60_000, "Strong Wind Advisory", "Tokyo", "東京都", "130030")
    chosen = alerts.select(
        [earlier, later], now_ms=now, min_gap_minutes=10,
        headline_cooldown_minutes=60, already_aired=[earlier.key()],
    )
    assert chosen == [later]


def test_select_still_airs_an_escalation_within_the_cooldown():
    now = 1_000_000_000_000
    advisory = _area_alert(now - 20 * 60_000, "Strong Wind Advisory", "Chiba", "千葉県", "120030")
    warning = _area_alert(now - 5 * 60_000, "Storm Warning", "Chiba", "千葉県", "120030")
    chosen = alerts.select(
        [advisory, warning], now_ms=now, min_gap_minutes=10,
        headline_cooldown_minutes=60, already_aired=[advisory.key()],
    )
    assert [alert.headline for alert in chosen] == ["Storm Warning"]


# ------------------------------------------------------------- safety advice
def test_every_warning_name_has_specific_safety_advice():
    """Each hazard gets its own instruction, not the generic fallback."""
    for _ja, en in alerts.WARNING_NAMES.values():
        assert en in alerts.SAFETY_ADVICE, en
    assert alerts.safety_advice("Something Unknown") == alerts.DEFAULT_SAFETY_ADVICE


def test_high_wave_advisory_crawl_carries_shoreline_advice():
    records = [_warning("2026-12-19T16:05:00+09:00", "130010", 16)]
    found = alerts.decide_weather(records, THRESHOLDS)
    assert len(found) == 1
    assert "HIGH WAVE ADVISORY IN EFFECT" in found[0].crawl
    assert "STAY AWAY FROM SHORELINES" in found[0].crawl


# --------------------------------------------------------------------- ticker
def test_weather_advisory_is_marked_advisory_and_warning_is_not():
    advisory = alerts.decide_weather(
        [_warning("2026-12-19T16:05:00+09:00", "130010", 15)], THRESHOLDS
    )
    warning = alerts.decide_weather(
        [_warning("2026-12-19T16:05:00+09:00", "130010", 25)], THRESHOLDS
    )
    assert advisory[0].severity == "advisory"
    assert warning[0].severity == "warning"


def test_treatment_sends_only_advisories_to_the_ticker():
    advisory = replace(
        _area_alert(0, "Strong Wind Advisory", "Tokyo", "東京都", "130010"),
        severity="advisory",
    )
    warning = _area_alert(0, "Storm Warning", "Tokyo", "東京都", "130010")
    assert alerts.treatment(advisory, advisory_style="ticker") == "ticker"
    assert alerts.treatment(warning, advisory_style="ticker") == "eas"
    assert alerts.treatment(advisory, advisory_style="eas") == "eas"


def test_ticker_crawl_text_carries_the_city_the_note_and_the_agency():
    alert = replace(
        _area_alert(1_767_000_000_000, "Strong Wind Advisory", "Tokyo", "東京都", "130010"),
        severity="advisory",
    )
    text = alerts.ticker_crawl_text(alert)
    assert "STRONG WIND ADVISORY" in text
    assert "TOKYO" in text
    assert "SECURE LOOSE OBJECTS" in text
    assert "JAPAN METEOROLOGICAL AGENCY" in text
    assert "ISSUED " in text and "JST" in text


def test_ticker_graphics_layer_sits_at_the_bottom_and_shows_at_the_window():
    layer = alerts.ticker_graphics_layer(
        "/app/media/derived/alerts/t.mp4", phase_ms=1234, hold_ms=120_000
    )
    assert layer["location"] == "bottom_center"
    assert layer["source"]["path"] == "/app/media/derived/alerts/t.mp4"
    timing = layer["timing"]
    assert timing["timing_type"] == "periodic"
    assert timing["clock"] == "wall"
    assert timing["phase_offset_ms"] == 1234
    assert timing["hold_ms"] == 120_000
    assert timing["frequency_ms"] == alerts.TICKER_PERIOD_MS


def test_prune_pending_honours_a_longer_ticker_window():
    now = 10_000_000
    state = {
        "pending": [
            {"key": "ticker", "start_ms": now - 60_000, "duration_ms": 120_000},
            {"key": "eas", "start_ms": now - 60_000},
        ]
    }
    assert alerts.prune_pending(state, now, 44) is True
    assert [entry["key"] for entry in state["pending"]] == ["ticker"]


def test_prune_pending_keeps_an_entry_until_its_spliced_window_closes():
    """The boundary can be an episode after start_ms; pruning must use it."""
    now = 10_000_000
    state = {"pending": [{
        "key": "k", "start_ms": now - 600_000, "duration_ms": 120_000,
        "window_end_ms": now + 30_000,
    }]}
    assert alerts.prune_pending(state, now, 44) is False
    state["pending"][0]["window_end_ms"] = now - 1
    assert alerts.prune_pending(state, now, 44) is True


def test_splice_attaches_an_advisory_ticker_to_the_overlapping_items(tmp_path: Path):
    import datetime

    library = tmp_path / "lib"
    library.mkdir()
    paths = Paths(library)
    paths.ensure_runtime_dirs()
    config = load_config(Path(__file__).resolve().parents[1] / "config")
    config = config.model_copy(update={"alerts": _alerts_config()})

    clip = paths.media("derived", "alerts", "ticker.mp4")
    clip.parent.mkdir(parents=True, exist_ok=True)
    clip.write_bytes(b"x")

    now = int(time.time() * 1000)
    window_ms = 120_000
    state = {
        "aired": [],
        "pending": [{
            "key": "k", "headline": "Strong Wind Advisory", "area": "Tokyo",
            "path": str(clip), "start_ms": now + 60_000,
            "style": "ticker", "duration_ms": window_ms,
        }],
    }
    (paths.data_dir / "alerts.json").write_text(json.dumps(state), encoding="utf-8")

    plan = Plan(
        day=datetime.date(2026, 12, 19), channel_name="Adult Swim",
        channel_number="1", tvg_id="adultswim.1",
    )
    plan.day_start_ms = now
    plan.day_end_ms = now + 3_600_000
    plan.items = [
        PlannedItem("a", "episode", now, now + 600_000, "x", "a.mp4"),
        PlannedItem("b", "bump", now + 600_000, now + 630_000, "y", "b.mp4"),
        PlannedItem("c", "episode", now + 630_000, now + 1_200_000, "z", "c.mp4"),
    ]

    assert _splice_alerts(plan, config, paths) == 1

    # Nothing was inserted or shifted: the advisory never interrupts the show.
    assert [item.kind for item in plan.items] == ["episode", "bump", "episode"]
    assert [item.start_ms for item in plan.items] == [now, now + 600_000, now + 630_000]
    first, bump, second = plan.items
    assert first.ticker is None  # ended exactly at the boundary
    assert bump.ticker == str(clip) and second.ticker == str(clip)
    phase = (now + 600_000) % alerts.TICKER_PERIOD_MS
    assert {bump.ticker_phase_ms, second.ticker_phase_ms} == {phase}
    assert bump.ticker_hold_ms == second.ticker_hold_ms == window_ms

    # And the layer reaches the playout document with the same timing.
    from nostalgia.emit import to_playout_json

    payload = to_playout_json(plan)
    assert "graphics" not in payload["items"][0]
    layer = payload["items"][1]["graphics"][-1]
    assert layer["location"] == "bottom_center"
    assert layer["source"]["path"] == clip.as_posix()
    assert layer["timing"]["hold_ms"] == window_ms
    assert layer["timing"]["phase_offset_ms"] == phase


def test_splice_leaves_other_days_in_the_horizon_alone(tmp_path: Path):
    """A pending alert belongs to its own day only.

    `emit` rebuilds every day of the horizon, and every day has an item
    boundary after the alert's start time; without the day guard the alert
    (for a ticker: a stray layer window) appeared at midnight of the days
    after.
    """
    import datetime

    library = tmp_path / "lib"
    library.mkdir()
    paths = Paths(library)
    paths.ensure_runtime_dirs()
    config = load_config(Path(__file__).resolve().parents[1] / "config")
    config = config.model_copy(update={"alerts": _alerts_config()})

    clip = paths.media("derived", "alerts", "ticker.mp4")
    clip.parent.mkdir(parents=True, exist_ok=True)
    clip.write_bytes(b"x")

    now = int(time.time() * 1000)
    state = {
        "aired": [],
        "pending": [{
            "key": "k", "headline": "Strong Wind Advisory", "area": "Tokyo",
            "path": str(clip), "start_ms": now + 60_000,
            "style": "ticker", "duration_ms": 120_000,
        }],
    }
    (paths.data_dir / "alerts.json").write_text(json.dumps(state), encoding="utf-8")

    tomorrow = now + 24 * 3_600_000
    plan = Plan(
        day=datetime.date(2026, 12, 20), channel_name="Adult Swim",
        channel_number="1", tvg_id="adultswim.1",
    )
    plan.day_start_ms = tomorrow
    plan.day_end_ms = tomorrow + 24 * 3_600_000
    plan.items = [PlannedItem("a", "episode", tomorrow, tomorrow + 600_000, "x", "a.mp4")]

    assert _splice_alerts(plan, config, paths) == 0
    assert plan.items[0].ticker is None


def test_ticker_item_is_not_merged_into_a_break(tmp_path: Path):
    """A merged break entry carries no graphics; a ticker item must stay alone."""
    item = PlannedItem(
        "b", "ad", 0, 30_000, "y", "b.mp4", conformed=True, ticker="/tmp/ticker.mp4"
    )
    assert item.mergeable is False


def test_render_ticker_writes_a_silent_playable_strip(tmp_path: Path):
    import shutil
    import subprocess

    from nostalgia.bumpgen import resolve_font

    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        pytest.skip("ffmpeg not available")
    japanese = (
        resolve_font("IPAexGothic") or resolve_font("MS Gothic") or resolve_font("Yu Gothic")
    )
    if japanese is None:
        pytest.skip("no Japanese font installed")
    alert = replace(
        _area_alert(1_767_000_000_000, "Strong Wind Advisory", "Tokyo", "東京都", "130010"),
        severity="advisory",
    )
    target = tmp_path / "ticker.mp4"
    alerts.render_ticker(
        alert,
        target=target,
        width=640,
        height=96,
        seconds=1,
        latin_font=alerts.ASSETS / "Star4000.ttf",
        japanese_font=japanese,
    )
    assert target.is_file() and target.stat().st_size > 0
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type",
         "-of", "csv=p=0", str(target)],
        capture_output=True, text=True, timeout=60,
    )
    # Video only: the advisory bar is silent -- no tone, no voice.
    assert probe.stdout.strip() == "video"
