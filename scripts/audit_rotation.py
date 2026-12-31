#!/usr/bin/env python3
"""Rotation audit: does any show repeat an episode sooner than its library allows?

Dooz wants "an even view of ALL episodes" from the random walk: one episode per
turn, every episode once per lap, so the expected gap between two airings of the
same episode is the show's *lap* -- ``library / plays-per-day``. An episode that
comes back inside half a lap (or inside two days, whichever is longer) is
flagged as a too-soon repeat; a same asset twice in the upcoming playout horizon
is flagged as a duplicate booking.

Run it on CT 200 against the live catalogs:

    python3 scripts/audit_rotation.py                 # both channels
    python3 scripts/audit_rotation.py --days 30
    python3 scripts/audit_rotation.py --json          # machine-readable

Sources (same split as the ``airing-stats`` reference):

* ``data/catalog.sqlite`` -> ``airings`` (kind='episode', excluding the ``-ep2``
  half of a split slot) and ``media`` (the episode library);
* ``playout/*.json`` -> the upcoming schedule, matched to catalog keys by file
  basename (the playout carries container paths, the catalog host paths).

Hints for reading the output:

* a short gap with **both airings on the same day** is almost always a special
  pinned lineup (the Christmas marathon did this) or a rebuild artefact;
* a short gap right after a special marathon usually means the *pinned* airing
  lands in the history and the walk later arrives at the same episode by chance;
* a short gap in *upcoming* where the earlier airing is the day before is the
  real bug signature (rotation drift / walk reset) -- see the rotation bullet
  in the nostalgia-machine skill.
"""

from __future__ import annotations

import argparse
import collections
import datetime
import json
import sqlite3
import sys
from pathlib import Path

JST = datetime.timezone(datetime.timedelta(hours=9))

#: Channels on the box: (id, data dir, playout dir) relative to the root.
CHANNELS = (
    ("adult-swim", "data", "playout"),
    ("cartoon-network", "channels/cartoon-network/data", "channels/cartoon-network/playout"),
)


def _day(stamp: str | None) -> datetime.date | None:
    if not stamp:
        return None
    try:
        return datetime.date.fromisoformat(stamp)
    except ValueError:
        return None


def _local(stamp: str) -> str:
    """ISO timestamp in the playout -> short JST ``MM-DD HH:MM``."""
    try:
        moment = datetime.datetime.fromisoformat(stamp)
    except ValueError:
        return stamp
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=JST)
    return moment.astimezone(JST).strftime("%m-%d %H:%M")


def audit_channel(name: str, root: Path, data_rel: str, playout_rel: str, *, days: int) -> dict:
    data_dir = root / data_rel
    playout_dir = root / playout_rel
    catalog = data_dir / "catalog.sqlite"
    result: dict = {"channel": name, "library": {}, "shows": [], "repeats": [], "upcoming_repeats": [],
                    "horizon_duplicates": [], "tail_unrecorded": [], "notes": []}
    if not catalog.is_file():
        result["notes"].append(f"no catalog at {catalog}")
        return result

    with sqlite3.connect(catalog) as con:
        library = dict(con.execute(
            "select show_id, count(*) from media where kind='episode' group by show_id"
        ).fetchall())
        # basename -> asset key, so playout paths (container paths) can be matched.
        by_name: dict[str, str] = {}
        for key, path in con.execute("select key, path from media where kind='episode'"):
            by_name[Path(path).name] = key
        rows = con.execute(
            "select asset_key, day, start_ms from airings "
            "where kind='episode' and item_id not like '%-ep2' order by start_ms"
        ).fetchall()
        # The first airing of each asset is the one that matters for "last aired".
        first_aired: dict[str, datetime.date] = {}
        last_aired: dict[str, datetime.date] = {}
        airings_by_show: dict[str, list[tuple[str, datetime.date]]] = collections.defaultdict(list)
        for key, day, _ms in rows:
            d = _day(day)
            if d is None:
                continue
            show = key.split(":", 1)[0]
            airings_by_show[show].append((key, d))
            first_aired.setdefault(key, d)
            if key not in last_aired or d > last_aired[key]:
                last_aired[key] = d

    result["library"] = library
    now = datetime.datetime.now(JST)
    today = now.date()
    window_start = today - datetime.timedelta(days=days)

    lap_by_show: dict[str, float | None] = {}
    for show, entries in sorted(airings_by_show.items()):
        days_seen = sorted({d for _, d in entries})
        # The lap is measured over the recent window, not all history: an older
        # drift period (fewer distinct episodes, more plays) must not set the
        # yardstick for today's rotation.
        recent = [e for e in entries if e[1] >= window_start]
        recent_days = sorted({d for _, d in recent})
        if recent_days:
            span = max(1, (recent_days[-1] - recent_days[0]).days + 1)
            plays_per_day = len(recent) / span
        else:
            plays_per_day = 0.0
        lib = library.get(show, 0)
        lap = (lib / plays_per_day) if plays_per_day else None
        lap_by_show[show] = lap
        result["shows"].append({
            "show": show,
            "library": lib,
            "airings": len(entries),
            "plays_per_day": round(plays_per_day, 2),
            "lap_days": round(lap, 1) if lap else None,
            "recent_airings": len(recent),
            "recent_distinct": len({k for k, _ in recent}),
            "first_day": days_seen[0].isoformat(),
            "last_day": days_seen[-1].isoformat(),
        })

    def too_soon_days(show: str) -> float:
        lap = lap_by_show.get(show)
        return max(2.0, 0.5 * lap) if lap else 2.0

    # --- repeats inside the aired history -----------------------------------
    for show, entries in airings_by_show.items():
        seen_days: dict[str, list[datetime.date]] = collections.defaultdict(list)
        for key, d in entries:
            seen_days[key].append(d)
        threshold = too_soon_days(show)
        for key, ds in seen_days.items():
            for a, b in zip(ds, ds[1:]):
                gap = (b - a).days
                # Only pairs whose later airing falls inside the window: an old
                # drift-era repeat is history, not a live problem.
                if gap < threshold and b >= window_start:
                    result["repeats"].append({
                        "show": show, "key": key, "first": a.isoformat(), "second": b.isoformat(),
                        "gap_days": gap, "threshold_days": round(threshold, 1),
                        "same_day": gap == 0,
                    })

    # --- the upcoming horizon ------------------------------------------------
    occurrences: dict[str, list[dict]] = collections.defaultdict(list)
    if playout_dir.is_dir():
        for f in sorted(playout_dir.glob("*.json")):
            try:
                doc = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            for it in doc.get("items") or []:
                path = str((it.get("source") or {}).get("path") or "")
                if "/shows/" not in path or not str(it.get("id", "")).endswith("-ep1"):
                    continue
                key = by_name.get(Path(path).name)
                if key is None:
                    continue
                try:
                    start = datetime.datetime.fromisoformat(str(it.get("start")))
                except ValueError:
                    continue
                if start.tzinfo is None:
                    start = start.replace(tzinfo=JST)
                # Only what is still to come: today's playout also lists the
                # slots that already aired, and those are in the history too.
                if start <= now:
                    continue
                occurrences[key].append({"when": _local(str(it.get("start", ""))), "start": start})
    for key, slots in sorted(occurrences.items()):
        show = key.split(":", 1)[0]
        threshold = too_soon_days(show)
        # duplicate booking: same asset twice in the horizon
        if len(slots) > 1:
            result["horizon_duplicates"].append({
                "key": key, "slots": [s["when"] for s in slots],
            })
        # too soon: last aired close to the first upcoming slot
        last = last_aired.get(key)
        if last is not None and slots:
            first_slot = min(s["start"] for s in slots).astimezone(JST)
            gap = (first_slot.date() - last).days
            if 0 <= gap < threshold:
                result["upcoming_repeats"].append({
                    "key": key, "last_aired": last.isoformat(),
                    "scheduled": slots[0]["when"], "gap_days": gap,
                    "threshold_days": round(threshold, 1),
                })

    # --- yesterday's playout tail not in the airings table -------------------
    # Airings are recorded while a day is in the horizon; the evening after the
    # last emit before midnight used to go unrecorded and the next day replayed
    # it (Home Movies 22:17 -> 01:17). A healthy box backfills that tail on the
    # next build, so anything listed here means the backfill did not happen.
    yesterday = today - datetime.timedelta(days=1)
    y_file = None
    if playout_dir.is_dir():
        matches = sorted(playout_dir.glob(f"{yesterday:%Y%m%d}T*.json"))
        y_file = matches[-1] if matches else None
    if y_file is not None:
        try:
            y_doc = json.loads(y_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            y_doc = {"items": []}
        with sqlite3.connect(catalog) as con:
            recorded = {row[0] for row in con.execute(
                "select distinct asset_key from airings where kind='episode' and day=?",
                (yesterday.isoformat(),),
            )}
        for it in y_doc.get("items") or []:
            if not str(it.get("id", "")).endswith("-ep1"):
                continue
            key = by_name.get(Path(str((it.get("source") or {}).get("path") or "")).name)
            if key is None:
                continue
            try:
                finish = datetime.datetime.fromisoformat(str(it.get("finish")))
            except ValueError:
                continue
            if finish.tzinfo is None:
                finish = finish.replace(tzinfo=JST)
            if finish <= now and key not in recorded:
                result["tail_unrecorded"].append({
                    "key": key, "when": _local(str(it.get("start", ""))),
                })
    return result


def render(results: list[dict], *, days: int) -> str:
    now = datetime.datetime.now(JST)
    out: list[str] = [f"# Rotation audit — {now:%Y-%m-%d %H:%M} JST",
                      f"(aired history of the last {days} days; lap = library / plays-per-day)"]
    for r in results:
        out.append("")
        out.append(f"## {r['channel']}")
        if r["notes"]:
            out.extend(f"- {n}" for n in r["notes"])
        if not r["shows"]:
            out.append("no episode airings recorded")
            continue
        out.append("")
        out.append("| show | library | plays/day | lap | aired | distinct |")
        out.append("|---|---|---|---|---|---|")
        for s in r["shows"]:
            lap = f"{s['lap_days']}d" if s["lap_days"] else "?"
            out.append(f"| {s['show']} | {s['library']} | {s['plays_per_day']} | {lap} | "
                       f"{s['airings']} | {s['recent_distinct']} |")
        out.append("")
        out.append(f"**Too-soon repeats in history: {len(r['repeats'])}** "
                   "(shortest gaps first; a same-day pair or a date around a "
                   "pinned marathon is usually the special lineup, not drift)")
        ordered = sorted(r["repeats"], key=lambda x: (x["gap_days"], x["second"]))
        for x in ordered[:12]:
            note = " (same day)" if x["same_day"] else ""
            out.append(f"- `{x['key']}` {x['first']} → {x['second']} "
                       f"({x['gap_days']}d, lap-half {x['threshold_days']}d){note}")
        if len(ordered) > 12:
            out.append(f"- … and {len(ordered) - 12} more (oldest {ordered[-1]['second']})")
        out.append("")
        out.append(f"**Duplicates booked in the upcoming horizon: {len(r['horizon_duplicates'])}**")
        for x in r["horizon_duplicates"]:
            out.append(f"- `{x['key']}` at {', '.join(x['slots'])}")
        out.append("")
        out.append(f"**Upcoming episodes that aired too recently: {len(r['upcoming_repeats'])}**")
        for x in r["upcoming_repeats"][:40]:
            out.append(f"- `{x['key']}` last aired {x['last_aired']}, scheduled {x['scheduled']} "
                       f"({x['gap_days']}d, lap-half {x['threshold_days']}d)")
        if len(r["upcoming_repeats"]) > 40:
            out.append(f"- … and {len(r['upcoming_repeats']) - 40} more")
        out.append("")
        out.append(f"**Yesterday's tail missing from the airings history: {len(r['tail_unrecorded'])}**")
        for x in r["tail_unrecorded"][:40]:
            out.append(f"- `{x['key']}` at {x['when']} was on yesterday's playout but never recorded"
                       " (the next day's walk anchor goes stale and the day replays it)")
        if len(r["tail_unrecorded"]) > 40:
            out.append(f"- … and {len(r['tail_unrecorded']) - 40} more")
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", default="/opt/nostalgia-machine",
                        help="project root on the box (default /opt/nostalgia-machine)")
    parser.add_argument("--days", type=int, default=14, help="aired history window")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument("--fail-on-anomaly", action="store_true",
                        help="exit 1 when any repeat/duplicate was found")
    args = parser.parse_args(argv)

    root = Path(args.root)
    results = [audit_channel(name, root, data_dir, playout_dir, days=args.days)
               for name, data_dir, playout_dir in CHANNELS]
    if args.json:
        print(json.dumps(results, indent=2, ensure_ascii=False))
    else:
        print(render(results, days=args.days))

    if args.fail_on_anomaly:
        anomalies = sum(len(r["repeats"]) + len(r["horizon_duplicates"]) + len(r["upcoming_repeats"])
                        for r in results)
        return 1 if anomalies else 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
