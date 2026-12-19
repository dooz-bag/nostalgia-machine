"""Multi-channel registry, paths, lineup and telemetry."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from nostalgia.config import ConfigError, load_channels
from nostalgia.emit import EmitPaths, lineup_entry, lineup_json, write_lineup
from nostalgia.paths import Paths
from nostalgia.playback import ScheduleMap, write_schedule_map


def _write_channel(root: Path, name: str, number: str, tvg_id: str) -> Path:
    config = root / "config" / "channels" / name
    (config / "days").mkdir(parents=True, exist_ok=True)
    (config / "channel.yaml").write_text(
        f"""
channel:
  name: "{name}"
  number: "{number}"
  tvg_id: "{tvg_id}"
  grid:
    anchor: "2001-09-02"
    quantum_minutes: 15
    timezone: "America/New_York"
  horizon_days: 1
media_root: "media"
""".lstrip(),
        encoding="utf-8",
    )
    (config / "shows.yaml").write_text(
        """
shows:
  futurama:
    folder: shows/futurama
    family: sitcom
    slot: half
""".lstrip(),
        encoding="utf-8",
    )
    (config / "continuity.yaml").write_text(
        """
continuity:
  default-short:
    name: "Short"
    segments:
      - kind: episode
  default-half:
    name: "Half"
    segments:
      - kind: episode
  default-hour:
    name: "Hour"
    segments:
      - kind: episode
""".lstrip(),
        encoding="utf-8",
    )
    (config / "days" / "everyday.yaml").write_text(
        """
days:
  - name: everyday
    days: [mon, tue, wed, thu, fri, sat, sun]
    dayparts:
      - start: "00:00"
        end: "00:00"
        title: "All day"
        family: half
        shows: [futurama]
""".lstrip(),
        encoding="utf-8",
    )
    return config


def _write_root_channel(root: Path) -> None:
    config = root / "config"
    (config / "days").mkdir(parents=True, exist_ok=True)
    (config / "channel.yaml").write_text(
        """
channel:
  name: "Adult Swim"
  number: "1"
  tvg_id: "adultswim.1"
  grid:
    anchor: "2001-09-02"
    quantum_minutes: 15
    timezone: "America/New_York"
  horizon_days: 1
media_root: "media"
""".lstrip(),
        encoding="utf-8",
    )
    (config / "shows.yaml").write_text(
        """
shows:
  futurama:
    folder: shows/futurama
    family: sitcom
    slot: half
""".lstrip(),
        encoding="utf-8",
    )
    (config / "continuity.yaml").write_text(
        """
continuity:
  default-short:
    name: "Short"
    segments:
      - kind: episode
  default-half:
    name: "Half"
    segments:
      - kind: episode
  default-hour:
    name: "Hour"
    segments:
      - kind: episode
""".lstrip(),
        encoding="utf-8",
    )
    (config / "days" / "everyday.yaml").write_text(
        """
days:
  - name: everyday
    days: [mon, tue, wed, thu, fri, sat, sun]
    dayparts:
      - start: "00:00"
        end: "00:00"
        title: "All day"
        family: half
        shows: [futurama]
""".lstrip(),
        encoding="utf-8",
    )


def test_a_project_without_a_registry_is_one_channel(tmp_path: Path) -> None:
    _write_root_channel(tmp_path)
    refs = load_channels(tmp_path / "config")
    assert [ref.id for ref in refs] == ["adult-swim"]
    assert refs[0].config.channel.number == "1"


def test_the_registry_loads_every_channel(tmp_path: Path) -> None:
    _write_root_channel(tmp_path)
    _write_channel(tmp_path, "cartoon-network", "2", "cartoonnetwork.2")
    (tmp_path / "config" / "channels.yaml").write_text(
        """
channels:
  - id: adult-swim
    config: "."
  - id: cartoon-network
    config: "channels/cartoon-network"
""".lstrip(),
        encoding="utf-8",
    )
    refs = load_channels(tmp_path / "config")
    assert [ref.id for ref in refs] == ["adult-swim", "cartoon-network"]
    assert [ref.config.channel.number for ref in refs] == ["1", "2"]


def test_duplicate_numbers_are_rejected(tmp_path: Path) -> None:
    _write_root_channel(tmp_path)
    _write_channel(tmp_path, "cartoon-network", "1", "cartoonnetwork.2")
    (tmp_path / "config" / "channels.yaml").write_text(
        """
channels:
  - id: adult-swim
    config: "."
  - id: cartoon-network
    config: "channels/cartoon-network"
""".lstrip(),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError):
        load_channels(tmp_path / "config")


def test_secondary_channel_paths_are_scoped(tmp_path: Path) -> None:
    root = Paths(tmp_path)
    cn = root.for_channel("cartoon-network")
    assert cn.config_dir == tmp_path / "config" / "channels" / "cartoon-network"
    assert cn.data_dir == tmp_path / "channels" / "cartoon-network" / "data"
    assert cn.playout_dir == tmp_path / "channels" / "cartoon-network" / "playout"
    assert cn.bumps_root == tmp_path / "media" / "channels" / "cartoon-network" / "bumps"
    assert cn.xmltv_dir == tmp_path / "xmltv"
    assert cn.ersatztv_dir == tmp_path / "lineup"


def test_lineup_lists_every_channel(tmp_path: Path) -> None:
    entries = [
        lineup_entry(
            channel_number="1",
            channel_name="Adult Swim",
            tvg_id="adultswim.1",
            channel_config_path="./channels/1/channel.json",
        ),
        lineup_entry(
            channel_number="2",
            channel_name="Cartoon Network",
            tvg_id="cartoonnetwork.2",
            channel_config_path="./channels/2/channel.json",
        ),
    ]
    path = write_lineup(
        channels=entries,
        output_folder="/app/hls",
        xmltv_folder="/app/xmltv",
        config_dir=tmp_path,
    )
    document = json.loads(path.read_text(encoding="utf-8"))
    assert [entry["number"] for entry in document["channels"]] == ["1", "2"]
    assert document["output"]["folder"] == "/app/hls"


def test_health_probes_only_the_root_channel_by_default(tmp_path: Path) -> None:
    """A secondary channel with no media yet must not make the stack unhealthy.

    ``health`` is the scheduler container's liveness probe, and the streamer
    waits on the scheduler being healthy. Iterating every channel here meant a
    freshly added channel with no playout blocked the whole deployment.
    """
    from nostalgia import cli

    _write_root_channel(tmp_path)
    _write_channel(tmp_path, "cartoon-network", "2", "cartoonnetwork.2")
    (tmp_path / "config" / "channels.yaml").write_text(
        """
channels:
  - id: adult-swim
    config: "."
  - id: cartoon-network
    config: "channels/cartoon-network"
""".lstrip(),
        encoding="utf-8",
    )
    paths = Paths(tmp_path)
    selected = cli._select_channels(paths, None, "health")
    assert [name for name, _config, _paths in selected] == ["adult-swim"]


def test_schedule_map_merges_multiple_channels(tmp_path: Path) -> None:
    first = tmp_path / "one.json"
    second = tmp_path / "two.json"
    write_schedule_map(
        first,
        [
            {
                "channel": "1",
                "item_id": "a",
                "asset_key": "x",
                "kind": "episode",
                "start_ms": 0,
                "end_ms": 1000,
            }
        ],
    )
    write_schedule_map(
        second,
        [
            {
                "channel": "2",
                "item_id": "b",
                "asset_key": "y",
                "kind": "episode",
                "start_ms": 0,
                "end_ms": 1000,
            }
        ],
    )
    schedule = ScheduleMap([first, second])
    assert schedule.find("1", 500)["item_id"] == "a"
    assert schedule.find("2", 500)["item_id"] == "b"
    assert schedule.find("3", 500) is None
