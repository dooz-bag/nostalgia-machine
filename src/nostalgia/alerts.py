"""Emergency alerts: real JMA weather and earthquake bulletins, presented as EAS.

The channel is a nostalgia recreation, but the alerts are real. A poller reads the
Japan Meteorological Agency's public feeds, decides whether a bulletin clears the
configured threshold, and if so renders a card and a voice message that the
streamer plays in place of the next scheduled item.

Design notes worth keeping:

* **Nothing is fetched at emit time.** The poller runs on its own schedule and
  leaves a small JSON file behind. Emitting a day must stay deterministic and
  offline, so the plan only ever reads that file.
* **The card is a file, not a graphics layer.** The streamer only mounts the media
  tree, and a lavfi item cannot carry a per-item overlay, so the alert is rendered
  to a real video file under ``media/derived`` and spliced in as an ordinary item.
* **The splice keeps what is on air.** See :func:`nostalgia.deploy.merge_playout`:
  the alert is inserted at the next natural boundary, never mid-item, because the
  streamer spawns one ffmpeg per item and cannot be interrupted.
"""

from __future__ import annotations

import json
import math
import re
import struct
import subprocess
import urllib.request
import wave
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Iterable, Sequence

if TYPE_CHECKING:
    from .config import RootConfig
    from .paths import Paths

#: JMA publishes in JST and never in UTC, so every timestamp is parsed with this.
JST = timezone(timedelta(hours=9))

QUAKE_LIST = "https://www.jma.go.jp/bosai/quake/data/list.json"
TSUNAMI_LIST = "https://www.jma.go.jp/bosai/tsunami/data/list.json"
WARNING_ARCHIVE = "https://www.jma.go.jp/bosai/warning/data/r8/map.json"

#: The documented JSON endpoint is frozen at 2026-05-28 and returns valid-looking
#: stale data with no error. Only the XML Atom feeds are live, so warnings are
#: read from the archive above instead.
FROZEN_WARNING_JSON = "https://www.jma.go.jp/bosai/warning/data/warning/130000.json"

USER_AGENT = "nostalgia-machine/1.0 (+https://github.com/dooz-bag/nostalgia-machine)"

#: Where the ticker bar's pixel typeface lives. The look is a recreation of The
#: Weather Channel's 1990s "WeatherStar 4000" text displays, and the font is the
#: MIT-licensed Star 4000 face bundled by the ws4kp project (see assets/README.md).
ASSETS = Path(__file__).with_name("assets")

#: JMA intensity strings, ordered so they compare correctly.
INTENSITY_ORDER = {
    "1": 1.0, "2": 2.0, "3": 3.0, "4": 4.0,
    "5-": 5.0, "5+": 5.5, "6-": 6.0, "6+": 6.5, "7": 7.0,
}

#: Warning codes that mean 警報 (warning) or above. 10-22 are 注意報 (advisory).
WARNING_CODES = frozenset({23, 24, 25, 30, 31, 32, 33, 34, 35, 36, 37, 38, 39})

#: Spoken and printed names. Only the ones actually in use are listed; anything
#: else falls back to a generic phrase rather than inventing a translation.
WARNING_NAMES = {
    23: ("大雨警報", "Heavy Rain Warning"),
    24: ("洪水警報", "Flood Warning"),
    25: ("暴風警報", "Storm Warning"),
    30: ("暴風雪警報", "Snowstorm Warning"),
    31: ("大雪警報", "Heavy Snow Warning"),
    32: ("波浪警報", "High Wave Warning"),
    33: ("高潮警報", "Storm Surge Warning"),
    35: ("特別警報", "Emergency Warning"),
    15: ("強風注意報", "Strong Wind Advisory"),
    16: ("波浪注意報", "High Wave Advisory"),
    20: ("濃霧注意報", "Dense Fog Advisory"),
    14: ("雷注意報", "Thunderstorm Advisory"),
}

#: The safety instruction carried on the card's crawl, per hazard. The JMA feed
#: gives codes and a one-line Japanese note -- it does not say what a viewer
#: should do -- so the replay supplies the standard instruction for each hazard,
#: the way a US EAS relay always ended with "seek shelter immediately". Unknown
#: hazards fall back to the neutral line rather than going silent.
SAFETY_ADVICE = {
    "Heavy Rain Warning": "EVACUATE IF TOLD, STAY CLEAR OF RIVERS AND LOW GROUND",
    "Flood Warning": "MOVE TO HIGHER GROUND",
    "Storm Warning": "STAY INDOORS AND AWAY FROM WINDOWS",
    "Snowstorm Warning": "AVOID TRAVEL, STAY INDOORS",
    "Heavy Snow Warning": "AVOID TRAVEL IF POSSIBLE",
    "High Wave Warning": "STAY AWAY FROM SHORELINES",
    "Storm Surge Warning": "EVACUATE THE COAST IMMEDIATELY",
    "Emergency Warning": "SEEK SHELTER AND SAVE YOUR LIFE",
    "Strong Wind Advisory": "SECURE LOOSE OBJECTS",
    "High Wave Advisory": "STAY AWAY FROM SHORELINES",
    "Dense Fog Advisory": "DRIVE SLOWLY, USE HEADLIGHTS",
    "Thunderstorm Advisory": "SEEK SHELTER INDOORS IMMEDIATELY",
    "Avalanche Advisory": "AVOID SLOPES AND OUTDOOR TRAVEL",
    "Dry Air Advisory": "BE CAREFUL WITH FIRE",
    "Flood Advisory": "WATCH FOR FLOODING, AVOID LOW GROUND",
    "Frost Advisory": "PROTECT PLANTS AND PIPES",
    "Heavy Rain Advisory": "STAY CLEAR OF RIVERS AND DRAINAGE",
    "High Temperature Advisory": "AVOID HEAT EXHAUSTION, STAY HYDRATED",
    "Low Temperature Advisory": "DRESS WARM, PROTECT PIPES",
    "Snow Accretion Advisory": "BEWARE OF DOWNED POWER LINES",
    "Snowmelt Advisory": "WATCH FOR FLOODING",
    "Storm Surge Advisory": "STAY AWAY FROM THE COAST",
    "Earthquake Report": "DROP, COVER AND HOLD ON",
    "Tsunami Forecast": "STAY CLEAR OF THE COAST",
}

DEFAULT_SAFETY_ADVICE = "TAKE PRECAUTIONS"


def safety_advice(headline: str) -> str:
    """The crawl line telling a viewer what to do about *headline*."""
    return SAFETY_ADVICE.get(headline.strip(), DEFAULT_SAFETY_ADVICE)


#: Prefecture names by JMA area-code prefix, for the card and the crawl.
PREFECTURES = {
    "01": ("北海道", "Hokkaido"), "02": ("青森県", "Aomori"),
    "03": ("岩手県", "Iwate"), "04": ("宮城県", "Miyagi"),
    "05": ("秋田県", "Akita"), "06": ("山形県", "Yamagata"),
    "07": ("福島県", "Fukushima"), "08": ("茨城県", "Ibaraki"),
    "09": ("栃木県", "Tochigi"), "10": ("群馬県", "Gunma"),
    "11": ("埼玉県", "Saitama"), "12": ("千葉県", "Chiba"),
    "13": ("東京都", "Tokyo"), "14": ("神奈川県", "Kanagawa"),
    "15": ("新潟県", "Niigata"), "16": ("富山県", "Toyama"),
    "17": ("石川県", "Ishikawa"), "18": ("福井県", "Fukui"),
    "19": ("山梨県", "Yamanashi"), "20": ("長野県", "Nagano"),
    "21": ("岐阜県", "Gifu"), "22": ("静岡県", "Shizuoka"),
    "23": ("愛知県", "Aichi"), "24": ("三重県", "Mie"),
    "25": ("滋賀県", "Shiga"), "26": ("京都府", "Kyoto"),
    "27": ("大阪府", "Osaka"), "28": ("兵庫県", "Hyogo"),
    "29": ("奈良県", "Nara"), "30": ("和歌山県", "Wakayama"),
    "31": ("鳥取県", "Tottori"), "32": ("島根県", "Shimane"),
    "33": ("岡山県", "Okayama"), "34": ("広島県", "Hiroshima"),
    "35": ("山口県", "Yamaguchi"), "36": ("徳島県", "Tokushima"),
    "37": ("香川県", "Kagawa"), "38": ("愛媛県", "Ehime"),
    "39": ("高知県", "Kochi"), "40": ("福岡県", "Fukuoka"),
    "41": ("佐賀県", "Saga"), "42": ("長崎県", "Nagasaki"),
    "43": ("熊本県", "Kumamoto"), "44": ("大分県", "Oita"),
    "45": ("宮崎県", "Miyazaki"), "46": ("鹿児島県", "Kagoshima"),
    "47": ("沖縄県", "Okinawa"),
}


class AlertError(RuntimeError):
    """Raised when an alert cannot be fetched, decided or rendered."""


# --------------------------------------------------------------------- model
@dataclass(frozen=True, slots=True)
class Alert:
    """One decided alert, ready to render."""

    kind: str
    """``earthquake`` | ``tsunami`` | ``weather``."""

    issued_ms: int
    """When JMA published it, epoch milliseconds."""

    headline: str
    """The English line the card leads with, e.g. ``Storm Warning``."""

    headline_ja: str
    """The Japanese line beneath it, e.g. ``暴風警報``."""

    area_ja: str
    """The affected area, in Japanese, for the card and the voice."""

    area_en: str
    """The same area in English, for the crawl and the log."""

    detail: str
    """A short English line of specifics: magnitude, intensity, instruction."""

    crawl: str
    """The scrolling line. Affected area only -- never the whole watch list."""

    event_code: str = "RWT"
    """SAME event code: ``EQW``, ``TSW``, ``SWW``, ``RWT``."""

    area_code: str = "000000"
    """The JMA area code, reused in the SAME ``PSSCCC`` field."""

    source: str = ""
    """Where it came from, for the log and for attribution."""

    severity: str = "warning"
    """``emergency`` | ``warning`` | ``advisory``.

    Only 注意報 advisories are soft: when the channel is configured with
    ``advisory_style: ticker`` they get the quiet crawl bar over the programme
    instead of the EAS card. 警報, 特別警報, earthquakes and tsunami forecasts
    always take the EAS card -- those are the ones worth interrupting a show for.
    """

    def key(self) -> str:
        """A stable identity, so the same bulletin is never aired twice."""
        return f"{self.kind}:{self.issued_ms}:{self.area_code}:{self.headline}"


# ------------------------------------------------------------------ fetching
def _get(url: str, *, timeout: int = 30) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read()
    except Exception as exc:  # noqa: BLE001 - surfaced as an AlertError
        raise AlertError(f"cannot fetch {url}: {exc}") from exc


def _get_json(url: str, *, timeout: int = 30) -> object:
    raw = _get(url, timeout=timeout)
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise AlertError(f"{url} did not return JSON: {exc}") from exc


def _parse_jst(stamp: str) -> int:
    """JMA timestamps are ISO 8601 with a +09:00 offset."""
    try:
        moment = datetime.fromisoformat(stamp)
    except ValueError as exc:
        raise AlertError(f"unreadable timestamp {stamp!r}") from exc
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=JST)
    return int(moment.timestamp() * 1000)


def _intensity(value: str | None) -> float:
    return INTENSITY_ORDER.get(str(value or "").strip(), 0.0)


# ------------------------------------------------------------------ decisions
@dataclass(frozen=True, slots=True)
class Thresholds:
    """What counts as worth interrupting the channel for.

    The split is deliberate. A fog advisory in Hokkaido is noise; a wind advisory
    in the prefecture you live in is information. So the national feed stays at
    警報 and above, while the watched prefectures drop to 注意報.
    """

    national_min: str = "warning"
    """``warning`` (警報+) or ``advisory`` (注意報+)."""

    local_min: str = "advisory"
    local_areas: tuple[str, ...] = ("13", "14", "12", "11")
    """Two-digit prefecture prefixes that use *local_min*."""

    quake_national: float = 4.0
    """Fire when the national maximum intensity reaches this."""

    quake_local: float = 2.0
    """Fire when a watched prefecture reaches this."""

    min_gap_minutes: int = 10
    """Never air two alerts closer together than this.

    A severe night can produce several warnings in sequence; without a gap the
    channel stutters. Measured against real history, four alerts once landed in
    the same hour.
    """

    def local(self, area_code: str) -> bool:
        return area_code[:2] in self.local_areas

    def accepts_warning(self, code: int, area_code: str) -> bool:
        if code in WARNING_CODES:
            return True
        if code in WARNING_NAMES and self.local(area_code):
            return self.local_min == "advisory"
        return False


def decide_quakes(
    events: Iterable[dict], thresholds: Thresholds
) -> list[Alert]:
    """Turn the quake list into alerts.

    The list repeats each event once per bulletin series: the 震度速報 has no
    epicentre yet and the 震源・震度情報 fills it in. Keying on ``(at, anm)``
    leaves both, so every quake fires twice -- key on origin time alone.
    """
    best: dict[str, dict] = {}
    for event in events:
        origin = event.get("at") or ""
        if not origin:
            continue
        score = (
            (1 if event.get("mag") else 0)
            + (1 if event.get("int") else 0)
            + (1 if event.get("anm") else 0)
        )
        previous = best.get(origin)
        if previous is None or score > previous["_score"]:
            event["_score"] = score
            best[origin] = event

    alerts: list[Alert] = []
    for origin, event in best.items():
        national = _intensity(event.get("maxi"))
        local = 0.0
        for entry in event.get("int") or ():
            if str(entry.get("code", "")) in thresholds.local_areas:
                local = max(local, _intensity(entry.get("maxi")))
        if national < thresholds.quake_national and local < thresholds.quake_local:
            continue

        area_ja = event.get("anm") or ""
        area_en = event.get("en_anm") or area_ja
        magnitude = event.get("mag") or "?"
        intensity = event.get("maxi") or "?"
        detail = f"Magnitude {magnitude}. Maximum intensity {intensity}."
        alerts.append(
            Alert(
                kind="earthquake",
                issued_ms=_parse_jst(origin),
                headline="Earthquake Report",
                headline_ja="緊急地震情報",
                area_ja=area_ja,
                area_en=area_en,
                detail=detail,
                crawl=(
                    f"EMERGENCY - {area_en.upper()} - EARTHQUAKE - "
                    f"MAGNITUDE {magnitude} - MAXIMUM INTENSITY {intensity} - "
                    f"{safety_advice('Earthquake Report')} - "
                    f"EMERGENCY - {area_en.upper()} - "
                ),
                event_code="EQW",
                area_code=str((event.get("int") or [{}])[0].get("code", "000000")),
                source="JMA quake list",
            )
        )
    return alerts


def decide_tsunami(events: Iterable[dict]) -> list[Alert]:
    """Tsunami bulletins. Any 津波予報 is worth airing -- they are rare."""
    alerts: list[Alert] = []
    for event in events:
        title = event.get("ttl") or ""
        if "津波" not in title:
            continue
        kinds = event.get("kind") or []
        kind_text = kinds[0].get("kind", "") if kinds else ""
        area_ja = event.get("anm") or ""
        area_en = event.get("en_anm") or area_ja
        magnitude = event.get("mag") or "?"
        alerts.append(
            Alert(
                kind="tsunami",
                issued_ms=_parse_jst(event.get("at") or ""),
                headline="Tsunami Forecast",
                headline_ja="津波予報",
                area_ja=area_ja,
                area_en=area_en,
                detail=f"Magnitude {magnitude}. {kind_text}.",
                crawl=(
                    f"EMERGENCY - TSUNAMI - SOURCE REGION {area_en.upper()} - "
                    f"MAGNITUDE {magnitude} - {safety_advice('Tsunami Forecast')} - "
                    f"EMERGENCY - TSUNAMI - "
                ),
                event_code="TSW",
                area_code="000000",
                source="JMA tsunami list",
            )
        )
    return alerts


def decide_weather(
    records: Iterable[dict], thresholds: Thresholds
) -> list[Alert]:
    """Weather bulletins from the warning archive.

    The archive lists sub-regions (``130010``), never the bare prefecture
    (``130000``), so matching on the full code means the watched prefectures
    never fire. Match the two-digit prefix.
    """
    alerts: list[Alert] = []
    seen: set[tuple[str, str, int]] = set()
    for record in records:
        issued = record.get("reportDatetime") or ""
        warning = record.get("warning") or {}
        for item in warning.get("class10Items") or ():
            area_code = str(item.get("areaCode", ""))
            for kind in item.get("kinds") or ():
                status = kind.get("status", "")
                if status in ("解除", "発表警報・注意報はなし"):
                    continue
                raw = str(kind.get("code", ""))
                if not raw.isdigit():
                    continue
                code = int(raw)
                if not thresholds.accepts_warning(code, area_code):
                    continue
                key = (issued, area_code[:2], code)
                if key in seen:
                    continue
                seen.add(key)

                names = WARNING_NAMES.get(code)
                if names is None:
                    continue
                headline_ja, headline_en = names
                prefecture = PREFECTURES.get(area_code[:2])
                if prefecture is None:
                    continue
                area_ja, area_en = prefecture
                severity = (
                    "advisory"
                    if code not in WARNING_CODES
                    else ("emergency" if code == 35 else "warning")
                )
                alerts.append(
                    Alert(
                        kind="weather",
                        issued_ms=_parse_jst(issued),
                        headline=headline_en,
                        headline_ja=headline_ja,
                        area_ja=area_ja,
                        area_en=area_en,
                        detail="Issued by the Japan Meteorological Agency.",
                        crawl=(
                            f"EMERGENCY - {area_en.upper()} - "
                            f"{headline_en.upper()} IN EFFECT - "
                            f"{safety_advice(headline_en)} - "
                            f"EMERGENCY - {area_en.upper()} - "
                        ),
                        event_code="SWW",
                        area_code=area_code,
                        source="JMA warning archive",
                        severity=severity,
                    )
                )
    return alerts


# ------------------------------------------------------------------- polling
def poll(thresholds: Thresholds, *, now_ms: int | None = None) -> list[Alert]:
    """Fetch every feed and return the alerts that clear the thresholds."""
    alerts: list[Alert] = []
    try:
        alerts.extend(decide_quakes(_get_json(QUAKE_LIST), thresholds))
    except AlertError:
        pass
    try:
        alerts.extend(decide_tsunami(_get_json(TSUNAMI_LIST)))
    except AlertError:
        pass
    try:
        alerts.extend(decide_weather(_get_json(WARNING_ARCHIVE), thresholds))
    except AlertError:
        pass
    alerts.sort(key=lambda alert: alert.issued_ms)
    return alerts


def select(
    alerts: Sequence[Alert],
    *,
    now_ms: int,
    max_age_minutes: int = 180,
    min_gap_minutes: int = 10,
    headline_cooldown_minutes: int = 0,
    already_aired: Iterable[str] = (),
) -> list[Alert]:
    """The alerts worth airing now.

    *max_age_minutes* stops a stale bulletin from interrupting the channel hours
    after the fact. *min_gap_minutes* is the cooldown: a severe night can produce
    several warnings in sequence and the channel must not stutter.

    *headline_cooldown_minutes* stops the same advisory being read twice for
    different areas. JMA re-issues an active warning every ten minutes and lists
    each watched prefecture separately, so "Strong Wind Advisory" for Chiba and
    "Strong Wind Advisory" for Tokyo arrive minutes apart and are, to a viewer,
    the same bulletin. Within this window one headline airs once -- the next
    escalation has a different headline, so it still goes out.
    """
    aired = set(already_aired)
    horizon = now_ms - max_age_minutes * 60_000
    gap = min_gap_minutes * 60_000
    headline_gap = headline_cooldown_minutes * 60_000
    recent_headline: dict[tuple[str, str], int] = {}
    if headline_gap > 0:
        # The aired keys are "kind:issued_ms:area_code:headline", so the last
        # bulletin time for each (kind, headline) is recoverable from the log.
        for key in aired:
            parts = key.split(":", 3)
            if len(parts) != 4:
                continue
            kind, issued, _area, headline = parts
            try:
                issued_ms = int(issued)
            except ValueError:
                continue
            ident = (kind, headline)
            if issued_ms > recent_headline.get(ident, -1):
                recent_headline[ident] = issued_ms
    chosen: list[Alert] = []
    for alert in alerts:
        if alert.key() in aired:
            continue
        if alert.issued_ms < horizon:
            continue
        if headline_gap > 0:
            ident = (alert.kind, alert.headline)
            last = recent_headline.get(ident)
            if last is not None and alert.issued_ms - last < headline_gap:
                continue
        if chosen and alert.issued_ms - chosen[-1].issued_ms < gap:
            continue
        chosen.append(alert)
        if headline_gap > 0:
            ident = (alert.kind, alert.headline)
            if alert.issued_ms > recent_headline.get(ident, -1):
                recent_headline[ident] = alert.issued_ms
    return chosen


def treatment(alert: Alert, *, advisory_style: str = "eas") -> str:
    """How the channel should present *alert*: the ``eas`` card or the ``ticker``.

    Advisories are information, not an emergency. On a channel configured with
    ``advisory_style: ticker`` a 注意報 becomes the quiet crawl bar composited
    over the programme; everything else keeps the EAS card it has always had.
    """
    if alert.severity == "advisory" and advisory_style == "ticker":
        return "ticker"
    return "eas"


# ------------------------------------------------------------------ SAME audio
#: SAME standard: 520.83 baud, mark 2083.3 Hz (4 cycles/bit), space 1562.5 Hz
#: (3 cycles/bit). ``3125/6`` is the correct constant; ``5205/6`` is 867.5 baud,
#: which is 1.67x too fast and sounds "wonky but similar".
SAME_BAUD = 3125.0 / 6.0
SAME_MARK = 20833.0 / 10.0
SAME_SPACE = 15625.0 / 10.0
SAME_PREAMBLE = 0xAB
SAME_PREAMBLE_LEN = 16
SAMPLE_RATE = 22050


def prune_pending(state: dict, now_ms: int, duration_seconds: int) -> bool:
    """Drop pending alerts whose airing window has closed.

    A pending entry is live until ``start_ms + its duration``; after that
    ``emit`` can never splice it, so it is only left in the list by accident. It
    has to go: the scheduler loop emits every poll while ``pending`` is
    non-empty, and an entry stuck there forever means the whole horizon is
    rebuilt every two minutes. A mid-show rebuild also moves the rest of the
    day onto different episodes, which is exactly the "the channel jumped"
    report.

    The entry carries its own ``duration_ms`` (the ticker bar lasts longer than
    an EAS card); *duration_seconds* is the fallback for entries written before
    that field existed. Once an emit has spliced the entry, the splice also
    records ``window_end_ms`` -- the end of the slot it actually landed in --
    because the next natural boundary can be a whole episode away from
    ``start_ms``; dropping the entry at ``start_ms + duration`` would cancel an
    alert that had not even aired yet.

    Mutates *state* in place and returns True when the list changed, so callers
    can decide whether the state file needs writing.
    """
    pending = state.get("pending") or []
    if not pending:
        return False
    live = [
        entry
        for entry in pending
        if int(
            entry.get("window_end_ms")
            or int(entry.get("start_ms", 0))
            + int(entry.get("duration_ms") or duration_seconds * 1000)
        )
        >= now_ms
    ]
    if len(live) == len(pending):
        return False
    state["pending"] = live
    return True


def same_header(alert: Alert, *, purge_minutes: int = 30) -> str:
    """The ``ZCZC`` header for *alert*.

    ``PSSCCC`` is a US FIPS county code and Japan has none, so the JMA area code
    is carried there instead. That is a deliberate, documented substitution: the
    header is structurally valid and decodes, but the location field is Japanese.
    """
    issued = datetime.fromtimestamp(alert.issued_ms / 1000, JST)
    ordinal = issued.timetuple().tm_yday
    stamp = f"{ordinal:03d}{issued:%H%M}"
    return (
        f"ZCZC-{alert.event_code}-047-{alert.area_code}"
        f"+{purge_minutes:04d}-{stamp}-KNX/NWS-"
    )


def _bits(payload: bytes) -> list[int]:
    bits: list[int] = []
    for byte in payload:
        bits.append(0)
        for index in range(8):
            bits.append((byte >> index) & 1)
        bits.append(1)
    return bits


def _afsk(bits: Sequence[int]) -> list[float]:
    """Continuous-phase AFSK, so frequency changes do not click."""
    samples: list[float] = []
    phase = 0.0
    per_bit = SAMPLE_RATE / SAME_BAUD
    for index, bit in enumerate(bits):
        frequency = SAME_MARK if bit else SAME_SPACE
        start = int(round(index * per_bit))
        end = int(round((index + 1) * per_bit))
        for _ in range(end - start):
            samples.append(0.8 * math.sin(phase))
            phase += 2.0 * math.pi * frequency / SAMPLE_RATE
    return samples


def _burst(text: str) -> list[float]:
    payload = bytes([SAME_PREAMBLE] * SAME_PREAMBLE_LEN) + text.encode("ascii")
    return _afsk(_bits(payload))


def _tone(seconds: float) -> list[float]:
    """The EAS attention signal: 853 Hz and 960 Hz together."""
    count = int(round(seconds * SAMPLE_RATE))
    return [
        0.4 * math.sin(2 * math.pi * 853.0 * index / SAMPLE_RATE)
        + 0.4 * math.sin(2 * math.pi * 960.0 * index / SAMPLE_RATE)
        for index in range(count)
    ]


def _silence(seconds: float) -> list[float]:
    return [0.0] * int(round(seconds * SAMPLE_RATE))


def _write_wav(path: Path, samples: Sequence[float]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(SAMPLE_RATE)
        handle.writeframes(
            b"".join(
                struct.pack("<h", max(-32767, min(32767, int(value * 32767))))
                for value in samples
            )
        )


def _read_wav(path: Path) -> list[float]:
    with wave.open(str(path), "rb") as handle:
        if handle.getframerate() != SAMPLE_RATE:
            raise AlertError(
                f"{path.name} is {handle.getframerate()} Hz, expected {SAMPLE_RATE}"
            )
        raw = handle.readframes(handle.getnframes())
    return [value / 32768.0 for (value,) in struct.iter_unpack("<h", raw)]


def build_audio(
    alert: Alert,
    *,
    voice_clips: Sequence[Path],
    target: Path,
    bursts: int = 3,
    tone_seconds: float = 8.0,
) -> Path:
    """Assemble the full broadcast sequence.

    Open: *bursts* x header, attention tone, voice. End: *bursts* x header,
    *bursts* x ``NNNN``, attention tone. The end-of-message is audio only -- the
    screen keeps showing the alert card, which is how it actually looked.
    """
    header = same_header(alert)
    opening = _burst(header)
    ending = _burst("NNNN")

    samples: list[float] = []
    for index in range(bursts):
        if index:
            samples += _silence(1.0)
        samples += opening
    samples += _silence(0.5)
    samples += _tone(tone_seconds)
    samples += _silence(0.4)
    for index, clip in enumerate(voice_clips):
        if index:
            samples += _silence(0.12)
        samples += _read_wav(clip)
    samples += _silence(0.8)
    for index in range(bursts):
        if index:
            samples += _silence(1.0)
        samples += opening
    samples += _silence(0.5)
    for index in range(bursts):
        if index:
            samples += _silence(0.6)
        samples += ending
    samples += _silence(0.5)
    samples += _tone(tone_seconds)
    samples += _silence(0.5)

    _write_wav(target, samples)
    return target


# ------------------------------------------------------------------ rendering
def _escape(text: str) -> str:
    """Escape for ffmpeg drawtext: backslash, colon, quote, percent, comma."""
    out = text.replace("\\", "\\\\")
    for char in (":", "'", "%", ",", "[", "]"):
        out = out.replace(char, "\\" + char)
    return out


def _drawtext(
    text: str,
    *,
    font: Path,
    size: int,
    colour: str,
    y: int,
    enable: str | None = None,
    x: str | None = None,
    shadow: tuple[int, int] | None = None,
) -> str:
    escaped = str(font).replace("\\", "/").replace(":", "\\:")
    clause = f":enable='{enable}'" if enable else ""
    shadow_clause = (
        f":shadowcolor=black:shadowx={shadow[0]}:shadowy={shadow[1]}" if shadow else ""
    )
    xexpr = x if x is not None else "(w-text_w)/2"
    return (
        f"drawtext=text='{_escape(text)}':fontfile='{escaped}'"
        f":fontsize={size}:fontcolor={colour}:x={xexpr}:y={y}{clause}{shadow_clause}"
    )


def _crawl(text: str, *, font: Path, size: int, colour: str, y: int, speed: int = 140) -> str:
    """Right-to-left crawl, clipped at both edges mid-scroll.

    That clipping is what makes it read as a real broadcast rather than a static
    graphic, so the text is positioned by time rather than centred.

    The caller must render this over time. A single frame at ``t=0`` puts the
    text at ``x=w``, which is entirely off the right edge -- the crawl is then
    invisible, which is exactly what a still-image card does.
    """
    escaped = str(font).replace("\\", "/").replace(":", "\\:")
    return (
        f"drawtext=text='{_escape(text)}':fontfile='{escaped}'"
        f":fontsize={size}:fontcolor={colour}:y={y}"
        f":x=w-mod(t*{speed}\\,w+text_w)"
    )


def render_card(
    alert: Alert,
    *,
    target: Path,
    width: int,
    height: int,
    latin_font: Path,
    japanese_font: Path,
    crawl_stop_seconds: float,
) -> Path:
    """Render the static part of the classic 2006-2010 EAS card.

    Black background, white monospace, centred, all-caps header. No colour, no
    boxes, no rules -- the reference is a character generator, not a graphic.

    The crawl is *not* here: it moves, so it is drawn by :func:`render_video`
    over the whole duration. Baking it into this still would freeze it at
    ``t=0``, where it sits off-screen.
    """
    filters = [
        _drawtext("EMERGENCY ALERT SYSTEM", font=latin_font, size=54, colour="white", y=56),
        _drawtext(alert.headline_ja, font=japanese_font, size=38, colour="white", y=124),
        _drawtext("Japan Meteorological Agency", font=latin_font, size=40, colour="white", y=236),
        _drawtext("Issued a", font=latin_font, size=44, colour="white", y=320),
        _drawtext(alert.headline, font=latin_font, size=44, colour="white", y=380),
        _drawtext(alert.headline_ja, font=japanese_font, size=34, colour="0xc8c8c8", y=440),
        _drawtext(alert.area_ja, font=japanese_font, size=36, colour="white", y=520),
    ]
    target.parent.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", f"color=c=0x000000:s={width}x{height}:d=1",
            "-vf", ",".join(filters),
            "-frames:v", "1", str(target),
        ],
        capture_output=True,
        text=True,
        timeout=180,
    )
    if result.returncode != 0 or not target.is_file():
        raise AlertError(f"cannot render the alert card: {result.stderr.strip()[:300]}")
    return target


def render_video(
    *,
    card: Path,
    audio: Path,
    target: Path,
    width: int,
    height: int,
    crawl: str = "",
    crawl_font: Path | None = None,
    crawl_stop_seconds: float = 0.0,
    fps: int = 30,
) -> Path:
    """Mux the card and the audio into a playable file, animating the crawl.

    The crawl is drawn here rather than on the card because it has to move: the
    card is one still frame, so anything time-dependent baked into it is frozen
    at ``t=0``.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    filters = []
    if crawl and crawl_font is not None:
        filters.append(
            _crawl(crawl, font=crawl_font, size=30, colour="white", y=640).replace(
                ":x=", f":enable='lt(t,{crawl_stop_seconds})':x=", 1
            )
        )

    command = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-loop", "1", "-i", str(card), "-i", str(audio),
    ]
    if filters:
        command += ["-vf", ",".join(filters)]
    command += [
        "-c:v", "libx264", "-tune", "stillimage", "-pix_fmt", "yuv420p",
        "-r", str(fps), "-c:a", "aac", "-b:a", "128k", "-shortest", str(target),
    ]

    result = subprocess.run(command, capture_output=True, text=True, timeout=600)
    if result.returncode != 0 or not target.is_file():
        raise AlertError(f"cannot render the alert video: {result.stderr.strip()[:300]}")
    return target


# ------------------------------------------------------------------- ticker
#: Advisory 注意報 bulletins do not get the EAS card. They get a crawl bar drawn
#: over the programme by the streamer (a ``graphics`` layer), styled after The
#: Weather Channel's 1990s WeatherStar 4000 text displays: a navy gradient with
#: orange rules, a blue tag block carrying ``JMA`` and the kanji headline, and a
#: white pixel-font crawl.
TICKER_ORANGE = "0xE88A00"
TICKER_TAG_BG = "0x1A2C92"
TICKER_PERIOD_MS = 86_400_000
"""One day: the wall-clock period of the layer's appear-once timing."""


def ticker_crawl_text(alert: Alert) -> str:
    """The line that scrolls across the bar: what, where, when and the note."""
    issued = datetime.fromtimestamp(alert.issued_ms / 1000, JST)
    return (
        f"{alert.headline.upper()}   •   {alert.area_en.upper()}   •   "
        f"ISSUED {issued:%H:%M} JST   •   {safety_advice(alert.headline)}   •   "
        f"JAPAN METEOROLOGICAL AGENCY   •   "
    )


def _ticker_crawl(
    text: str, *, font: Path, size: int, colour: str, y: int, speed: int
) -> str:
    """The right-to-left crawl with a drop shadow.

    ``x=w-mod(t*speed, w+text_w)`` keeps the pattern periodic at ``w+text_w``
    pixels of travel, so the video loops without a seam however long it runs.
    """
    escaped = str(font).replace("\\", "/").replace(":", "\\:")
    return (
        f"drawtext=text='{_escape(text)}':fontfile='{escaped}'"
        f":fontsize={size}:fontcolor={colour}:y={y}"
        f":x=w-mod(t*{speed}\\,w+text_w)"
        f":shadowcolor=black:shadowx=2:shadowy=2"
    )


def render_ticker(
    alert: Alert,
    *,
    target: Path,
    width: int,
    height: int,
    seconds: float,
    latin_font: Path,
    japanese_font: Path,
    speed: int = 110,
    fps: int = 30,
) -> Path:
    """Render the advisory crawl bar as a silent, seamlessly looping video strip.

    The strip is composited over the show by the streamer (see
    :func:`ticker_graphics_layer`) -- it is not an item in the schedule, so the
    programme never stops. The crawl filter comes first and the tag block is
    drawn *after* it, which is what clips the scrolling text at the tag's right
    edge the way a character generator would.
    """
    height -= height % 2  # yuv420p needs even dimensions
    rule = max(2, round(height * 0.04))
    tag_w = round(height * 1.56)
    filters = [
        _ticker_crawl(
            ticker_crawl_text(alert),
            font=latin_font,
            size=round(height * 0.32),
            colour="white",
            y=round(height * 0.30),
            speed=speed,
        ),
        f"drawbox=x=0:y=0:w=iw:h={rule}:color={TICKER_ORANGE}:t=fill",
        f"drawbox=x=0:y={rule}:w={tag_w}:h=ih-{rule}:color={TICKER_TAG_BG}:t=fill",
        f"drawbox=x={tag_w}:y={rule}:w={rule}:h=ih-{rule}:color={TICKER_ORANGE}:t=fill",
        _drawtext(
            "JMA",
            font=latin_font,
            size=round(height * 0.42),
            colour="0xFFFF00",
            y=round(height * 0.08),
            x=str(round(height * 0.12)),
            shadow=(1, 1),
        ),
        _drawtext(
            alert.headline_ja,
            font=japanese_font,
            size=round(height * 0.24),
            colour="white",
            y=round(height * 0.60),
            x=str(round(height * 0.12)),
            shadow=(1, 1),
        ),
    ]
    target.parent.mkdir(parents=True, exist_ok=True)
    source = (
        f"gradients=s={width}x{height}:c0=0x102080:c1=0x001040"
        # speed=0: the filter rotates the gradient over time by default, which
        # made the bar shimmer diagonally; the channel's bar is a still frame.
        f":x0=0:y0=0:x1=0:y1={height}:speed=0:d={seconds}:r={fps}"
    )
    result = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", source,
            "-vf", ",".join(filters),
            "-t", str(seconds),
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
            "-pix_fmt", "yuv420p", "-r", str(fps), "-an", str(target),
        ],
        capture_output=True,
        text=True,
        timeout=600,
    )
    if result.returncode != 0 or not target.is_file():
        raise AlertError(f"cannot render the ticker bar: {result.stderr.strip()[:300]}")
    return target


def ticker_graphics_layer(
    path: str,
    *,
    phase_ms: int,
    hold_ms: int,
    fade_ms: int = 1000,
    width_percent: float = 100.0,
) -> dict:
    """A playout ``graphics`` layer that composites the ticker over the picture.

    Anchored ``bottom_center`` at the full content width, so the strip sits
    flush along the bottom of the picture. The timing is a wall-clock cycle of
    one day phased to *phase_ms*: the bar fades in the moment the window starts,
    holds for *hold_ms* and is then gone for the rest of the cycle. (Each day is
    its own playout file, so the next cycle never reappears in the same file.)
    """
    return {
        "source": {"source_type": "local", "path": path},
        "location": "bottom_center",
        "width_percent": width_percent,
        "within_source_content": True,
        "timing": {
            "timing_type": "periodic",
            "clock": "wall",
            "frequency_ms": TICKER_PERIOD_MS,
            "phase_offset_ms": phase_ms,
            "fade_ms": fade_ms,
            "hold_ms": hold_ms,
        },
    }


__all__ = [
    "Alert",
    "AlertError",
    "Thresholds",
    "build_audio",
    "decide_quakes",
    "decide_tsunami",
    "decide_weather",
    "poll",
    "prune_pending",
    "render_card",
    "render_ticker",
    "render_video",
    "same_header",
    "select",
    "ticker_crawl_text",
    "ticker_graphics_layer",
    "treatment",
]
