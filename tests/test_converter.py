import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest
import zipfile

SPEC = importlib.util.spec_from_file_location('malody_converter', Path(__file__).parents[1] / 'converter.py')
converter = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = converter
SPEC.loader.exec_module(converter)


def chart():
    return {
        'meta': {'mode': 0, 'mode_ext': {'column': 4}, 'song': {'title': 'Test', 'artist': 'Test'},
                 'background': '', 'creator': 'Fixture', 'version': '4K'},
        'time': [{'beat': [0, 0, 1], 'bpm': 120}, {'beat': [4, 0, 1], 'bpm': 240}],
        'note': [{'beat': [0, 0, 1], 'type': 1, 'sound': 'audio.ogg', 'offset': 0},
                 {'beat': [3, 0, 1], 'endbeat': [6, 0, 1], 'column': 1}],
        'effect': [{'beat': [1, 0, 1], 'scroll': 2}],
    }


class ConversionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def write_chart(self, data):
        path = self.root / 'test.mc'
        path.write_text(json.dumps(data), encoding='utf-8')
        return path

    def convert(self, data):
        return converter.convert_mc_file(str(self.write_chart(data)))

    def archive(self, entries):
        source = self.root / 'input.mcz'
        with zipfile.ZipFile(source, 'w') as z:
            for name, data in entries.items():
                z.writestr(name, json.dumps(data) if isinstance(data, dict) else data)
        return converter.convert_to_osz(str(source), source.name, str(self.root / 'output'))

    def test_timing_points_are_chronological(self):
        result = self.convert(chart())
        text = Path(result.osu_path).read_text()
        times = [float(line.split(',')[0]) for line in text.split('[TimingPoints]')[1].split('[HitObjects]')[0].splitlines() if line.strip()]
        self.assertEqual(times, sorted(times))

    def test_long_note_crossing_bpm_change(self):
        result = self.convert(chart())
        text = Path(result.osu_path).read_text()
        self.assertIn('192,192,1500,128,0,2500:', text)

    def test_negative_note_uses_actual_section_relative_time(self):
        data = chart()
        data['note'][0]['offset'] = 3000
        data['note'][1] = {'beat': [4, 0, 1], 'column': 0}
        data['note'].append({'beat': [9, 0, 1], 'column': 1})
        rows = Path(self.convert(data).osu_path).read_text().split('[HitObjects]')[1].strip().splitlines()
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0].startswith('192,192,250,'))

    def test_empty_or_fully_clipped_difficulties_are_excluded(self):
        for kind in ('empty', 'audio', 'clipped'):
            data = chart()
            if kind == 'clipped':
                data['note'][0]['offset'] = 3000
            else:
                data['note'] = data['note'][:int(kind == 'audio')]
            with self.subTest(kind=kind), self.assertRaisesRegex(ValueError, '可玩音符'):
                converter.convert_to_osz(str(self.write_chart(data)), 'test.mc', str(self.root / kind))
        result = self.archive({'good.mc': chart(), 'clipped.mc': data})
        self.assertEqual(result.converted, ['good.mc.osu'])
        self.assertIn('可玩音符', result.skipped[0])

    def test_pack_nested_audio_background_and_custom_hitsound(self):
        data = chart()
        data['meta']['background'] = 'images/bg.jpg'
        data['note'][0]['sound'] = 'audio/song.ogg'
        data['note'][1]['sound'] = 'samples/tap.wav'
        data['note'][1]['vol'] = 80
        result = self.archive({'song/map.mc': data, 'song/images/bg.jpg': b'bg',
                               'song/audio/song.ogg': b'audio', 'song/samples/tap.wav': b'tap'})
        with zipfile.ZipFile(result.osz_path) as z:
            text = z.read(result.converted[0]).decode()
            audio = next(line.split(': ', 1)[1] for line in text.splitlines() if line.startswith('AudioFilename:'))
            background = next(line.split('"')[1] for line in text.splitlines() if line.startswith('0,0,"'))
            sample = text.split('[HitObjects]')[1].strip().split(':')[-1]
            self.assertEqual(z.read(audio), b'audio')
            self.assertEqual(z.read(background), b'bg')
            self.assertEqual(z.read(sample), b'tap')

    def test_duplicate_chart_and_asset_basenames_do_not_collide(self):
        result = self.archive({'a/map.mc': chart(), 'a/audio.ogg': b'one',
                               'b/map.mc': chart(), 'b/audio.ogg': b'two'})
        with zipfile.ZipFile(result.osz_path) as z:
            self.assertEqual(len(z.namelist()), len(set(z.namelist())))
            self.assertEqual(len(result.converted), 2)
            audios = []
            for name in result.converted:
                text = z.read(name).decode()
                audio = next(line.split(': ', 1)[1] for line in text.splitlines() if line.startswith('AudioFilename:'))
                audios.append(z.read(audio))
            self.assertEqual(set(audios), {b'one', b'two'})

    def test_asset_cannot_read_outside_uploaded_content(self):
        outside = self.root / 'private.txt'
        outside.write_text('synthetic private data')
        data = chart()
        data['meta']['background'] = str(outside)
        with self.assertRaises((ValueError, converter.NotAValidMcError)):
            self.archive({'map.mc': data, 'audio.ogg': b'audio'})

    def test_valid_parent_asset_reference_within_archive(self):
        data = chart()
        data['note'][0]['sound'] = '../shared/audio.ogg'
        result = self.archive({'charts/map.mc': data, 'shared/audio.ogg': b'audio'})
        with zipfile.ZipFile(result.osz_path) as z:
            text = z.read(result.converted[0]).decode()
            audio = next(line.split(': ', 1)[1] for line in text.splitlines() if line.startswith('AudioFilename:'))
            self.assertEqual(z.read(audio), b'audio')

    def test_path_traversal_archive_is_rejected(self):
        with self.assertRaises(ValueError):
            self.archive({'../outside.mc': chart()})

    def test_missing_time_is_reported_as_invalid_chart(self):
        data = chart()
        del data['time']
        with self.assertRaises(converter.NotAValidMcError):
            self.convert(data)


if __name__ == '__main__':
    unittest.main(verbosity=2)
