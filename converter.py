"""Malody (.mc) -> osu!mania (.osu / .osz) conversion core.

Ported from the standalone malody2osu CLI (``convert.py``, original by Jakads,
modified by Eric Zhao). Timing, asset packing and input validation are adapted
for uploaded charts and archives inside AstrBot.
"""

from __future__ import annotations

import json
import math
import os
import shutil
import stat
import zipfile
from bisect import bisect_right
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath
from typing import Optional

# File names disallowed on Windows/Linux; mirrors the CLI's sanitize_filename.
_INVALID_CHARS = ['/', '\\', ':', '*', '?', '"', '<', '>', '|', '\0']


def sanitize_filename(filename: str) -> str:
    """Strip characters illegal in file names, falling back to ``unknown``."""
    for char in _INVALID_CHARS:
        filename = filename.replace(char, '_')
    filename = filename.strip(' .')
    return filename if filename else "unknown"


class NotAValidMcError(Exception):
    """The file is not parseable as a Malody .mc chart."""


class NotKeyModeError(Exception):
    """The chart is valid but is not a Key (mode 0) difficulty."""


class EmptyChartError(ValueError):
    """No playable notes remain after applying the audio offset."""


@dataclass
class ChartResult:
    """Outcome of converting one .mc file."""

    mc_path: str
    osu_path: str
    title: str
    artist: str
    background: Optional[str] = None  # absolute path to the background asset
    sound: Optional[str] = None       # absolute path to the audio asset
    assets: dict[str, str] = field(default_factory=dict)  # package name -> source


@dataclass
class OszResult:
    """Outcome of building one .osz mapset."""

    osz_path: str
    title: str = ""
    artist: str = ""
    converted: list[str] = field(default_factory=list)  # converted .mc basenames
    skipped: list[str] = field(default_factory=list)     # "name: reason" notes
    missing_assets: list[str] = field(default_factory=list)


# --- conversion helpers ---------------------------------------------------

def _ms(beats, bpm, offset):
    return 1000 * (60 / bpm) * beats + offset


def _beat(b):  # beats = [measure, nth beat, divisor]
    return b[0] + b[1] / b[2]


def _col(column, keys):
    return int(512 * (2 * column + 1) / (2 * keys))


def _asset_reference(name: str, mc_path: str, root: Path) -> tuple[str, str | None]:
    """Resolve chart resources only within the uploaded chart/package."""
    if not name:
        return "", None
    normalized = name.replace("\\", "/")
    if Path(normalized).is_absolute() or PureWindowsPath(name).drive:
        raise NotAValidMcError(f"{os.path.basename(mc_path)}: 资源必须使用包内相对路径")
    path = (Path(mc_path).parent / normalized).resolve()
    try:
        relative = path.relative_to(root)
    except ValueError as exc:
        raise NotAValidMcError(f"{os.path.basename(mc_path)}: 资源路径超出上传文件范围") from exc
    return relative.as_posix(), str(path)


def convert_mc_file(mc_path: str, asset_root: str | None = None) -> ChartResult:
    """Convert a single .mc file into a sibling .osu file.

    Raises :class:`NotAValidMcError` or :class:`NotKeyModeError` for charts that
    should be skipped (matching the CLI's FileWarning / KeyWarning behaviour).
    """
    try:
        with open(mc_path, encoding='utf-8-sig') as mc:
            mc_file = json.loads(mc.read())
        mc_file['meta']['mode']
    except Exception as exc:  # noqa: BLE001 - any parse failure means "skip it"
        raise NotAValidMcError(os.path.basename(mc_path)) from exc

    if mc_file['meta']['mode'] != 0:
        raise NotKeyModeError(os.path.basename(mc_path))

    try:
        line = sorted(mc_file['time'], key=lambda entry: _beat(entry['beat']))
        meta = mc_file['meta']
        note = mc_file['note']
        sv = mc_file.get('effect') or []
        keys = meta['mode_ext']['column']
        if not isinstance(keys, int) or keys < 1 or not line:
            raise ValueError('无效键数或缺少 BPM')
        for entry in line:
            if not math.isfinite(entry['bpm']) or entry['bpm'] <= 0:
                raise ValueError('BPM 必须为正数')
        for n in note:
            _beat(n['beat'])
            if n.get('type', 0) == 0:
                if not isinstance(n['column'], int) or not 0 <= n['column'] < keys:
                    raise ValueError('音符列超出键数范围')
                if n.get('endbeat') is not None and _beat(n['endbeat']) < _beat(n['beat']):
                    raise ValueError('长条结束时间早于开始时间')
        title = meta['song']['title']
        artist = meta['song']['artist']
        creator = meta['creator']
        version = meta['version']
    except (KeyError, TypeError, ValueError, IndexError, ZeroDivisionError) as exc:
        raise NotAValidMcError(os.path.basename(mc_path)) from exc

    soundnote = {}
    for x in note:
        if x.get('type', 0):
            soundnote = x

    bpm = [line[0]['bpm']]
    bpmoffset = [-soundnote.get('offset', 0)]

    if len(line) > 1:
        j = 0
        lastbeat = line[0]['beat']
        for x in line[1:]:
            bpm.append(x['bpm'])
            bpmoffset.append(_ms(_beat(x['beat']) - _beat(lastbeat), line[j]['bpm'], bpmoffset[j]))
            j += 1
            lastbeat = x['beat']

    preview = meta.get('preview', -1)
    titleorg = meta['song'].get('titleorg', title)
    artistorg = meta['song'].get('artistorg', artist)

    root = Path(asset_root or os.path.dirname(os.path.abspath(mc_path))).resolve()
    assets: dict[str, str] = {}

    def asset(name):
        package_name, path = _asset_reference(name, mc_path, root)
        if path:
            assets[package_name] = path
        return package_name, path

    background, bg_path = asset(meta.get('background', ''))
    sound, sound_path = asset(soundnote.get('sound', ''))
    for n in note:
        if n.get('type', 0) == 0 and n.get('sound'):
            n['sound'], _ = asset(n['sound'])

    beats = [_beat(entry['beat']) for entry in line]

    def timestamp(beat):
        value = _beat(beat)
        index = max(0, bisect_right(beats, value) - 1)
        return _ms(value - beats[index], bpm[index], bpmoffset[index]), index

    playable = [
        n for n in note
        if n.get('type', 0) == 0 and timestamp(n['beat'])[0] >= 0
    ]
    if not playable:
        raise EmptyChartError(f"{os.path.basename(mc_path)}: 没有可玩音符，请检查音符和音频偏移。")

    osu_path = f'{os.path.splitext(mc_path)[0]}.osu'
    with open(osu_path, mode='w', encoding='utf-8') as osu:
        osuformat = ['osu file format v14',
                     '',
                     '[General]',
                     f'AudioFilename: {sound}',
                     'AudioLeadIn: 0',
                     f'PreviewTime: {preview}',
                     'Countdown: 0',
                     'SampleSet: Soft',
                     'StackLeniency: 0.7',
                     'Mode: 3',
                     'LetterboxInBreaks: 0',
                     'SpecialStyle: 0',
                     'WidescreenStoryboard: 0',
                     '',
                     '[Editor]',
                     'DistanceSpacing: 1.2',
                     'BeatDivisor: 4',
                     'GridSize: 8',
                     'TimelineZoom: 2.4',
                     '',
                     '[Metadata]',
                     f'Title:{title}',
                     f'TitleUnicode:{titleorg}',
                     f'Artist:{artist}',
                     f'ArtistUnicode:{artistorg}',
                     f'Creator:{creator}',
                     f'Version:{version}',
                     'Source:Malody',
                     'Tags:Malody Convert by Jakads',
                     'BeatmapID:0',
                     'BeatmapSetID:-1',
                     '',
                     '[Difficulty]',
                     'HPDrainRate:8',
                     f'CircleSize:{keys}',
                     'OverallDifficulty:8',
                     'ApproachRate:5',
                     'SliderMultiplier:1.4',
                     'SliderTickRate:1',
                     '',
                     '[Events]',
                     '//Background and Video events',
                     f'0,0,\"{background}\",0,0',
                     '',
                     '[TimingPoints]\n']
        osu.write('\n'.join(osuformat))

        timing_points = []
        for x in range(len(bpm)):
            timing_points.append((bpmoffset[x], 0,
                f'{bpmoffset[x]},{60000 / bpm[x]},{int(line[x].get("sign", 4))},1,0,0,1,0\n'))
        for n in sv:
            if 'scroll' not in n:
                continue
            time, j = timestamp(n['beat'])
            if time >= bpmoffset[0]:
                timing_points.append((time, 1,
                    f'{time},-{100 / abs(n["scroll"]) if n["scroll"] != 0 else "1E+308"},'
                    f'{int(line[j].get("sign", 4))},1,0,0,0,0\n'))
        for _, _, text in sorted(timing_points, key=lambda point: point[:2]):
            osu.write(text)

        osu.write('\n\n[HitObjects]')

        for n in sorted(playable, key=lambda entry: _beat(entry['beat'])):
            time, _ = timestamp(n['beat'])
            osu.write(
                f'\n{_col(n["column"], keys)},192,'
                f'{int(time)}'
            )

            if n.get('endbeat') is None:  # Regular Note
                osu.write(',1,0,0:0:0:')
            else:  # Long Note
                osu.write(
                    f',128,0,{int(timestamp(n["endbeat"])[0])}:0:0:0:'
                )

            if n.get('sound') is None:
                osu.write('0:')
            else:  # Hitsound Note
                osu.write('{0}:{1}'.format(n.get('vol', 100), n['sound']))

    return ChartResult(
        mc_path=mc_path,
        osu_path=osu_path,
        title=title,
        artist=artist,
        background=bg_path,
        sound=sound_path,
        assets=assets,
    )


def _build_osz(osz_path: str, charts: list[ChartResult]) -> tuple[list[str], list[str]]:
    """Pack converted .osu files plus their (deduplicated) assets into ``osz_path``.

    Returns (compressed_names, missing_asset_names).
    """
    compressed: list[str] = []
    missing: list[str] = []

    assets = {name: path for chart in charts for name, path in chart.assets.items()}
    used_names = set(assets)

    with zipfile.ZipFile(osz_path, 'w', zipfile.ZIP_DEFLATED) as osz:
        for chart in charts:
            arcname = f'{os.path.basename(chart.mc_path)}.osu'
            suffix = 1
            while arcname in used_names:
                arcname = f'{os.path.basename(chart.mc_path)} ({suffix}).osu'
                suffix += 1
            used_names.add(arcname)
            osz.write(chart.osu_path, arcname)
            compressed.append(arcname)
        for name, path in sorted(assets.items()):
            if os.path.isfile(path):
                osz.write(path, name)
            else:
                missing.append(name)

    return compressed, missing


def _unique_osz_path(base_path_no_ext: str) -> str:
    """Return ``<base>.osz``, appending ``(n)`` if that file already exists."""
    candidate = base_path_no_ext
    suffix = 1
    while os.path.isfile(f'{candidate}.osz'):
        candidate = f'{base_path_no_ext} ({suffix})'
        suffix += 1
    return f'{candidate}.osz'


def _iter_mc_files(root: str):
    for dirpath, _dirs, files in os.walk(root):
        for name in files:
            if os.path.splitext(name)[1].lower() == '.mc':
                yield os.path.join(dirpath, name)


def convert_to_osz(
    input_path: str,
    file_name: str,
    output_dir: str,
    max_extracted_size_bytes: int = 500 * 1024 * 1024,
) -> OszResult:
    """Convert an uploaded ``.mc`` / ``.mcz`` / ``.zip`` into one ``.osz`` mapset.

    ``input_path`` is the local path of the uploaded file, ``file_name`` its
    original name (used to decide the type and to name the output), and
    ``output_dir`` a working directory the .osz (and, for archives, the
    extracted charts) are written into. Raises :class:`ValueError` when nothing
    convertible is found.
    """
    os.makedirs(output_dir, exist_ok=True)
    ext = os.path.splitext(file_name)[1].lower()

    if ext == '.mc':
        return _convert_single(input_path, file_name, output_dir)
    if ext in ('.mcz', '.zip'):
        return _convert_archive(
            input_path,
            file_name,
            output_dir,
            max_extracted_size_bytes,
        )
    raise ValueError("仅支持 .mc / .mcz / .zip 文件。")


def _convert_single(input_path: str, file_name: str, output_dir: str) -> OszResult:
    # Work on a copy inside output_dir so the .osu lands next to it and the
    # caller can clean up everything by removing output_dir.
    work_mc = os.path.join(output_dir, sanitize_filename(os.path.basename(file_name)))
    if os.path.abspath(work_mc) != os.path.abspath(input_path):
        with open(input_path, 'rb') as src, open(work_mc, 'wb') as dst:
            dst.write(src.read())

    result = OszResult(osz_path="")
    try:
        chart = convert_mc_file(work_mc)
    except NotAValidMcError as e:
        raise ValueError(f"{e} 不是有效的 .mc 文件。") from e
    except NotKeyModeError as e:
        raise ValueError(f"{e} 不是 Key 模式谱面，无法转换为 osu!mania。") from e

    result.title = chart.title
    result.artist = chart.artist
    osz_path = _unique_osz_path(
        os.path.join(output_dir, sanitize_filename(f'{chart.artist} - {chart.title}'))
    )
    compressed, missing = _build_osz(osz_path, [chart])
    result.osz_path = osz_path
    result.converted = compressed
    result.missing_assets = missing
    return result


def _safe_extract_archive(
    archive: zipfile.ZipFile,
    extract_dir: str,
    max_extracted_size_bytes: int,
) -> None:
    """Extract a Malody archive without path traversal, links, or zip bombs."""
    root = Path(extract_dir).resolve()
    total_size = 0

    for info in archive.infolist():
        total_size += max(0, info.file_size)
        if total_size > max_extracted_size_bytes:
            raise ValueError(
                "压缩包解压后过大，超过 "
                f"{max_extracted_size_bytes / 1024 / 1024:.0f} MB 限制。"
            )

        normalized_name = info.filename.replace("\\", "/")
        target = (root / normalized_name).resolve()
        try:
            target.relative_to(root)
        except ValueError as exc:
            raise ValueError(f"压缩包包含不安全路径：{info.filename}") from exc

        unix_mode = info.external_attr >> 16
        if stat.S_ISLNK(unix_mode):
            raise ValueError(f"压缩包包含不支持的符号链接：{info.filename}")

        if info.is_dir():
            target.mkdir(parents=True, exist_ok=True)
            continue

        target.parent.mkdir(parents=True, exist_ok=True)
        with archive.open(info) as source, target.open("wb") as destination:
            shutil.copyfileobj(source, destination)


def _convert_archive(
    input_path: str,
    file_name: str,
    output_dir: str,
    max_extracted_size_bytes: int,
) -> OszResult:
    extract_dir = os.path.join(output_dir, 'extracted')
    os.makedirs(extract_dir, exist_ok=True)
    with zipfile.ZipFile(input_path) as archive:
        _safe_extract_archive(archive, extract_dir, max_extracted_size_bytes)

    charts: list[ChartResult] = []
    skipped: list[str] = []
    for mc_path in _iter_mc_files(extract_dir):
        try:
            charts.append(convert_mc_file(mc_path, extract_dir))
        except NotAValidMcError as e:
            skipped.append(f'{e}: 不是有效的 .mc 文件')
        except NotKeyModeError as e:
            skipped.append(f'{e}: 不是 Key 模式谱面')
        except EmptyChartError as e:
            skipped.append(str(e))
        except Exception:  # noqa: BLE001 - keep going through the rest
            skipped.append(f'{os.path.basename(mc_path)}: 转换出错，请检查文件格式')

    if not charts:
        raise ValueError("压缩包内没有可转换的 Key 模式 .mc 谱面。")

    stem = os.path.splitext(os.path.basename(file_name))[0]
    osz_path = _unique_osz_path(os.path.join(output_dir, sanitize_filename(stem)))
    compressed, missing = _build_osz(osz_path, charts)

    return OszResult(
        osz_path=osz_path,
        title=charts[0].title,
        artist=charts[0].artist,
        converted=compressed,
        skipped=skipped,
        missing_assets=missing,
    )
