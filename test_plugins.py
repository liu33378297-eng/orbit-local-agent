import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import manager as m
import orbit_agent
import orbit_plugins
import orbit_tools
import projects


class PluginTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        for obj, key, val in [(m, 'DATA', self.root), (orbit_tools, 'WORK', self.root)]:
            p = patch.object(obj, key, val)
            p.start()
            self.addCleanup(p.stop)
        self.s = dict(history=[], memory='', prefs={'sampling': {}}, active={'ctx': 4096, 'external': True, 'model': 'local'})
        self.lib = projects.Library(self.s, m.read, m.save)
        self.agent = orbit_agent.Agent(self.s, __import__('threading').RLock(), lambda: None, None, m.read, self.lib.sync)
        self.agent.tools.confirm = lambda e: True

    def test_4_7_07_sample_plugin_register_call_disable_invalid_crash_and_deny(self):
        # Sample plugin word_count is discovered but disabled by default
        wc = next((p for p in self.s['plugins'] if p['name'] == 'word_count'), None)
        self.assertIsNotNone(wc)
        self.assertFalse(wc['enabled'])
        with self.assertRaises(PermissionError):
            self.agent.tools.run('plugin.word_count', {'text': 'hi'}, 'human')

        # Enable explicitly -> appears in Agent.functions() and executes in isolated subprocess
        self.lib.change(dict(op='togglePlugin', name='word_count', enabled=True))
        fn_names = [f['function']['name'] for f in self.agent.functions()]
        self.assertIn('plugin_word_count', fn_names)

        out = json.loads(self.agent.tools.run('plugin.word_count', {'text': 'hello world\nsecond line'}, 'human'))
        self.assertEqual(out, {'chars': 23, 'lines': 2, 'words': 4})

        # Invalid arguments -> rejected BEFORE launching subprocess
        with patch('orbit_plugins.subprocess.Popen') as popen_mock:
            with self.assertRaises(ValueError):
                self.agent.tools.run('plugin.word_count', {'text': 123}, 'human')
            with self.assertRaises(ValueError):
                self.agent.tools.run('plugin.word_count', {'text': 'ok', 'extra': 'bad'}, 'human')
            popen_mock.assert_not_called()

        # Deny approval -> no side effects, subprocess never launched
        self.agent.tools.confirm = lambda e: False
        with patch('orbit_plugins.subprocess.Popen') as popen_mock:
            res = self.agent.tools.run('plugin.word_count', {'text': 'hello'}, 'human')
            self.assertIsNone(res)
            popen_mock.assert_not_called()

        # Disable again -> removed from functions() and rejected on call
        self.lib.change(dict(op='togglePlugin', name='word_count', enabled=False))
        fn_names = [f['function']['name'] for f in self.agent.functions()]
        self.assertNotIn('plugin_word_count', fn_names)
        with self.assertRaises(PermissionError):
            self.agent.tools.run('plugin.word_count', {'text': 'hi'}, 'human')

    def test_crash_and_timeout_isolation(self):
        pdir = self.root / 'plugins'
        crash_dir = pdir / 'crasher'
        crash_dir.mkdir(parents=True)
        (crash_dir / 'manifest.json').write_text(json.dumps({
            'name': 'crasher',
            'description': 'crash test',
            'entry': 'plugin.py',
            'timeout': 1,
            'parameters': {'type': 'object', 'properties': {'mode': {'type': 'string'}}, 'required': ['mode'], 'additionalProperties': False},
        }), 'utf8')
        (crash_dir / 'plugin.py').write_text(
            "import json, sys, time\n"
            "mode = json.load(sys.stdin)['arguments']['mode']\n"
            "if mode == 'crash': raise RuntimeError('boom')\n"
            "time.sleep(3)\n",
            'utf8',
        )
        scan = orbit_plugins.scan_plugins(pdir, ['crasher'])
        spec = scan['plugins'][0]

        with self.assertRaises(RuntimeError):
            orbit_plugins.run_plugin(spec, {'mode': 'crash'}, self.root, lambda: None)
        with self.assertRaises(TimeoutError):
            orbit_plugins.run_plugin(spec, {'mode': 'hang'}, self.root, lambda: None)


if __name__ == '__main__':
    unittest.main()
