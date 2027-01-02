import asyncio
import base64
import io
import importlib.util
import json
import logging
from pathlib import Path
import sys
import tempfile
from types import ModuleType, SimpleNamespace
import unittest
import zipfile
from unittest.mock import AsyncMock


class File:
    def __init__(self, name='', file='', error=None):
        self.name, self.file, self.error = name, file, error

    async def get_file(self):
        if self.error:
            raise self.error
        return self.file


class Reply:
    def __init__(self, chain):
        self.chain = chain


for name in ('astrbot', 'astrbot.api', 'astrbot.api.event', 'astrbot.api.message_components',
             'astrbot.api.star', 'astrbot.core', 'astrbot.core.utils', 'astrbot.core.utils.astrbot_path'):
    sys.modules[name] = ModuleType(name)
sys.modules['astrbot.api'].AstrBotConfig = dict
sys.modules['astrbot.api'].logger = logging.getLogger('malody-test')
sys.modules['astrbot.api.event'].AstrMessageEvent = object
sys.modules['astrbot.api.event'].filter = SimpleNamespace(command=lambda *a, **k: lambda fn: fn)
sys.modules['astrbot.api.message_components'].File = File
sys.modules['astrbot.api.message_components'].Reply = Reply
sys.modules['astrbot.api.star'].Star = object
sys.modules['astrbot.api.star'].Context = object
sys.modules['astrbot.core.utils.astrbot_path'].get_astrbot_data_path = lambda: '/tmp'
sys.modules['test_malody'] = ModuleType('test_malody')
sys.modules['test_malody'].__path__ = [str(Path(__file__).parents[1])]
spec = importlib.util.spec_from_file_location('test_malody.main', Path(__file__).parents[1] / 'main.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class CommandTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.plugin = module.Malody2Osu.__new__(module.Malody2Osu)
        self.plugin.max_file_size_mb = 50
        self.plugin.max_extracted_size_mb = 500
        self.plugin.cleanup_delay_seconds = 120
        self.plugin.cache_dir = self.root / 'cache'
        self.plugin._cleanup_tasks = set()
        self.source = self.root / 'chart.mc'
        self.source.write_text(json.dumps({'meta': {'mode': 0, 'mode_ext': {'column': 4},
            'song': {'title': 'fixture', 'artist': 'fixture'}, 'creator': 'fixture',
            'version': '4K', 'background': ''}, 'time': [{'beat': [0, 0, 1], 'bpm': 120}],
            'note': [{'beat': [0, 0, 1], 'column': 0}]}))

    def event(self, components):
        return SimpleNamespace(message_obj=SimpleNamespace(message=components),
                               get_platform_name=lambda: 'other',
                               plain_result=lambda text: text, chain_result=lambda chain: chain)

    async def test_onebot_upload_is_self_contained_and_acknowledged(self):
        event = self.event([Reply([File(name='chart.mc', file=str(self.source))])])
        event.get_platform_name = lambda: 'aiocqhttp'
        event.send = AsyncMock()
        replies = [reply async for reply in self.plugin.malody2osu_cmd(event)]
        event.send.assert_awaited_once()
        part = event.send.await_args.args[0][0]
        data = (await part.to_dict())['data']
        self.assertTrue(data['name'].endswith('.osz'))
        self.assertTrue(data['file'].startswith('base64://'))
        with zipfile.ZipFile(io.BytesIO(base64.b64decode(data['file'][9:], validate=True))) as archive:
            self.assertIsNone(archive.testzip())
            self.assertIn(b'[HitObjects]', archive.read(archive.namelist()[0]))
        self.assertIn('已发送', replies[-1])
        event.send.side_effect = OSError('private upload detail')
        replies = [reply async for reply in self.plugin.malody2osu_cmd(event)]
        self.assertIn('发送失败', replies[-1])
        self.assertNotIn('private', str(replies))
        self.assertNotIn('已发送', str(replies))
        await self.plugin.terminate()

    async def test_failed_attachment_download_gets_user_reply(self):
        for error in (OSError('synthetic network failure'), ValueError('private URL'), None):
            event = self.event([File(name='chart.mc', error=error)])
            replies = [reply async for reply in self.plugin.malody2osu_cmd(event)]
            self.assertEqual(len(replies), 1)
            self.assertIn('获取文件失败', replies[0])
            self.assertIn('重新上传', replies[0])
            self.assertNotIn('private', replies[0])

    async def test_non_chart_attachment_does_not_hide_valid_chart(self):
        event = self.event([File(name='readme.txt'), File(name='chart.mc', file=str(self.source))])
        self.assertEqual(await self.plugin._get_attached_file(event), (str(self.source), 'chart.mc'))

    async def test_reply_chart_is_preferred_and_source_survives_cleanup(self):
        event = self.event([Reply([File(name='chart.mc', file=str(self.source))])])
        replies = [reply async for reply in self.plugin.malody2osu_cmd(event)]
        self.assertEqual(len(replies), 3)
        self.assertIn('转换完成', replies[1])
        result = Path(replies[2][0].file)
        self.assertTrue(result.exists())
        self.assertTrue(self.source.exists())
        await asyncio.sleep(0)
        await self.plugin.terminate()
        self.assertFalse(result.exists())
        self.assertTrue(self.source.exists())


if __name__ == '__main__':
    unittest.main(verbosity=2)
