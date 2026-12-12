import hashlib
import importlib.util
from http.client import IncompleteRead
import json
import os
import re
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

MODULE = Path(__file__).resolve().parents[1] / 'app/client/updater.py'


class UpdaterTest(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location('updater', MODULE)
        self.updater = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.updater)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name) / 'data # 测试'
        self.bundle = Path(tmp.name) / 'installed collector'
        self.bundle.mkdir()
        self.data.mkdir()
        self.url = 'https://board.example.test/team/'
        self.settings(self.url)
        self.calls = []
        self.time = 1234567890
        self.files = {'collector.py': b'import argparse\np=argparse.ArgumentParser(); p.add_argument("action"); p.parse_args()\n',
                      'updater.py': b'# next updater\n'}
        # Keep upgrade scenarios independent of the current release number.
        self.updater.BUNDLED_VERSION = 2
        self.publish(3)
        for name, fn in [('download', self.download), ('now', lambda:self.time)]:
            patcher = patch.object(self.updater,name,fn)
            patcher.start()
            self.addCleanup(patcher.stop)

    def settings(self,url):
        (self.data / 'device.json').write_text(json.dumps({'server':url,'credential':'never send this'}))

    def publish(self,version):
        self.version = version
        self.files['updater.py'] = re.sub(rb'BUNDLED_VERSION = \d+',f'BUNDLED_VERSION = {version}'.encode(),MODULE.read_bytes())
        self.manifest = {'version':version,'files':{
            name:{'sha256':hashlib.sha256(data).hexdigest(),'size':len(data)}
            for name,data in self.files.items()}}

    def download(self,url,cap):
        self.calls.append(url)
        if url==self.url+'downloads/collector-release.json':
            return json.dumps(self.manifest).encode()
        prefix = self.url+f'downloads/releases/{self.version}/'
        self.assertTrue(url.startswith(prefix))
        return self.files[url[len(prefix):]]

    def choice(self, *args, based=None):
        return self.updater.choose_program(list(args), based or self.bundle,self.data)

    def test_upgrade_recheck_rollback_and_board_isolation(self):
        self.assertEqual(self.choice('open'),self.bundle/'collector.py')
        self.assertEqual(self.calls,[])
        chosen=self.choice('sync')
        self.assertEqual(chosen.name,'updater.py')
        self.assertEqual(chosen.read_bytes(),self.files['updater.py'])
        self.assertEqual(len(self.calls),3)
        self.assertEqual(self.choice('sync',based=chosen.parent),chosen.with_name('collector.py'))
        self.assertEqual(len(self.calls),3)
        self.time += 22000
        self.files['collector.py'] += b'# v4\n'
        self.publish(4)
        new=self.choice('sync',based=chosen.parent)
        self.assertNotEqual(new,chosen)
        self.assertEqual(self.choice('open'),new)
        new.with_name('collector.py').write_bytes(b'corrupt')
        self.assertEqual(self.choice('approve'),chosen)
        self.settings('https://another.example.test/')
        self.assertEqual(self.choice('open'),self.bundle/'collector.py')

    def test_smoke_hash_or_network_failure_keeps_last_working_release(self):
        chosen=self.choice('sync')
        self.time += 22000
        self.files['collector.py']=b'raise SystemExit(17)\n'
        self.publish(4)
        self.assertEqual(self.choice('sync',based=chosen.parent),chosen.with_name('collector.py'))
        self.assertEqual(self.choice('open'),chosen)
        self.time += 22000
        self.manifest['files']['collector.py']['sha256']='0'*64
        self.assertEqual(self.choice('sync',based=chosen.parent),chosen.with_name('collector.py'))
        calls=len(self.calls)
        self.assertEqual(self.choice('sync',based=chosen.parent),chosen.with_name('collector.py'))
        self.assertEqual(len(self.calls),calls)
        self.time += 22000
        with patch.object(self.updater,'download',side_effect=OSError('offline')):
            self.assertEqual(self.choice('sync',based=chosen.parent),chosen.with_name('collector.py'))
        self.time += 22000
        with patch.object(self.updater,'download',side_effect=IncompleteRead(b'partial manifest')):
            self.assertEqual(self.choice('sync',based=chosen.parent),chosen.with_name('collector.py'))

    def test_rejects_unsafe_manifest_and_urls_and_older_release(self):
        for url in ('http://board.test/','https://me@board.test/','https://board.test/x?y','https://board.test/a/%2e%2e/'):
            self.settings(url)
            self.assertEqual(self.choice('sync'),self.bundle/'collector.py')
        self.assertEqual(self.calls,[])
        self.settings(self.url)
        self.manifest['files']['../other.py']=self.manifest['files']['updater.py']
        self.assertEqual(self.choice('sync'),self.bundle/'collector.py')
        self.assertEqual(len(self.calls),1)
        self.time += 22000
        self.publish(1)
        self.assertEqual(self.choice('sync'),self.bundle/'collector.py')
        self.assertEqual(len(self.calls),2)

    def test_cli_uses_downloaded_updater_and_preserves_arguments_and_exit(self):
        self.files['collector.py'] = (b'import sys\nif sys.argv[1:]==["--help"]: raise SystemExit(0)\n'
                                      b'print(repr(sys.argv[1:]))\nraise SystemExit(13)\n')
        self.publish(3)
        # Use a fixture-only device-data root for the actual child entry points.
        if os.name == 'nt':
            root = self.data.parent
            env = dict(os.environ, LOCALAPPDATA=str(root))
            target = root / 'CodexUsageSync'
        else:
            root = self.data.parent / 'home'
            env = dict(os.environ, HOME=str(root))
            target = root / '.local/share/CodexUsageSync'
        target.parent.mkdir(exist_ok=True, parents=True)
        self.data.rename(target)
        self.data = target
        self.choice('sync')
        (self.bundle/'updater.py').write_bytes(re.sub(rb'BUNDLED_VERSION = \d+',b'BUNDLED_VERSION = 2',MODULE.read_bytes()))
        (self.bundle/'collector.py').write_text('raise SystemExit(33)\n')
        args = ['open', 'multi word arg', '--extra-option']
        result = subprocess.run([sys.executable,'-I',str(self.bundle/'updater.py'),*args],
                                env=env,capture_output=True,text=True,timeout=20)
        self.assertEqual(result.returncode,13)
        self.assertEqual(result.stdout.strip(),repr(args))


if __name__=='__main__':
    unittest.main()
