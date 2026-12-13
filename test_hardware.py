"""Live tests against local models. Does not write to user chat or model directories."""
import tempfile,threading,json,struct,zlib,base64
import unittest
from pathlib import Path
from unittest.mock import patch
import manager as m


class VramComparisonTests(unittest.TestCase):
    def setUp(self):
        from test_tuning import write_synthetic_gguf

        folder=tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root=Path(folder.name)
        exe=self.root/'llama-server.exe'
        exe.touch()
        model=self.root/'synthetic.gguf'
        write_synthetic_gguf(model)
        self.cfg=dict(model=str(model),engine='ROCm test',ctx=4096,layers=99,fa='auto')
        self.state=dict(active=None)
        self.G=m.tuning.GIB
        self.enterContext(patch.multiple(m,DATA=self.root,state=self.state,proc=None,adapter=None,
                                        engines={self.cfg['engine']:exe},
                                        models=m.tuning.catalog(self.root)[0],runtime=None))
        self.enterContext(patch.object(m.registry,'stop'))
        self.enterContext(patch.object(m.tuning,'capabilities',return_value=''))
        self.enterContext(patch.object(m.tuning,'estimate_vram',return_value={
            'gpu_weights':11*self.G,'kv_bytes':self.G//2,'safety_margin':2*self.G}))
        self.spawn=self.enterContext(patch.object(m.subprocess,'Popen'))
        self.spawn.return_value.poll.return_value=None
        self.health=self.enterContext(patch.object(m,'request'))
        self.health.return_value.__enter__.return_value.read.return_value=b'{"status":"ok"}'
        self.enterContext(patch.object(m.time,'sleep'))
        self.sample=self.enterContext(patch.object(m.gpu,'sample_memory',create=True))

    def samples(self, baseline, stable):
        def take():
            if self.spawn.call_count==self.health.call_count:
                self.assertIsNone(self.state['active'])
            return next(readings)
        readings=iter([
            dict(bytes=baseline,time='2026-12-13T00:00:00Z',reason='' if baseline is not None else '计数器不可用'),
            dict(bytes=stable,time='2026-12-13T00:00:01Z',reason='' if stable is not None else '采样超时')
        ])
        self.sample.side_effect=take

    def test_r53_records_effective_config_and_signed_delta(self):
        self.samples(2*self.G,14*self.G)
        m.load(self.cfg)
        result=self.state['vramComparison']
        self.assertEqual((result['baseline']['bytes'],result['stable']['bytes']), (2*self.G,14*self.G))
        self.assertEqual(result['system_delta'],12*self.G)
        self.assertEqual(result['expected_total'],11*self.G+self.G//2)
        self.assertEqual(result['difference'],self.G//2)
        self.assertEqual(result['config'],self.state['active'])
        self.assertEqual(result['requested'],m.normalized(self.cfg))
        self.assertLess(result['baseline']['time'],result['stable']['time'])
        m.load(self.cfg)
        self.assertIs(self.state['vramComparison'],result)
        self.assertEqual(self.sample.call_count,2)

    def test_r53_clears_and_replaces_samples_on_restart_failure_and_external(self):
        self.samples(2*self.G,14*self.G)
        m.load(self.cfg)
        self.samples(3*self.G,2*self.G)
        m.load(self.cfg,force=True)
        result=self.state['vramComparison']
        self.assertEqual(result['system_delta'],-self.G)
        self.assertEqual(result['difference'],-(12*self.G+self.G//2))
        self.samples(2*self.G,None)
        m.load(dict(self.cfg,ctx=2048))
        self.assertEqual(self.state['vramComparison']['config']['ctx'],2048)
        self.assertIsNone(self.state['vramComparison']['system_delta'])
        self.assertIn('采样超时',self.state['vramComparison']['reason'])
        self.samples(None,None)
        self.spawn.side_effect=OSError('启动失败')
        with self.assertRaisesRegex(OSError,'启动失败'):
            m.load(self.cfg,force=True)
        self.assertIsNone(self.state['vramComparison'])
        self.spawn.side_effect=None
        self.samples(2*self.G,14*self.G)
        m.load(self.cfg)
        with patch.object(m.registry,'ensure'):
            m.load(dict(external=True,engine='OpenAI Compatible',model='external',
                        ctx=4096,url='http://127.0.0.1:8080/v1'))
        self.assertIsNone(self.state['vramComparison'])
        m.stop()
        self.assertIsNone(self.state['vramComparison'])

    def test_r53_auto_context_reports_baseline_failure_before_starting_engine(self):
        self.sample.return_value=dict(bytes=None,time='2026-12-13T00:00:00Z',reason='显存采样超时')
        with self.assertRaisesRegex(ValueError,'加载前显存采样失败.*显存采样超时'):
            m.load(dict(self.cfg,autoCtx=True))
        self.sample.assert_called_once_with(timeout=3)
        self.spawn.assert_not_called()
        self.assertIsNone(self.state['vramComparison'])


def sample():
    def chunk(key,data):
        return struct.pack('>I',len(data))+key+data+struct.pack('>I',zlib.crc32(key+data))
    png=b'\x89PNG\r\n\x1a\n'+chunk(b'IHDR',struct.pack('>IIBBBBB',256,256,8,2,0,0,0))
    png+=chunk(b'IDAT',zlib.compress((b'\0'+b'\xff\0\0'*256)*256))+chunk(b'IEND',b'')
    return 'data:image/png;base64,'+base64.b64encode(png).decode()


def exercise(prefix,spec='none',vision=False,kv='f16',engine='Vulkan 2.86.1'):
    model=next(k for k,v in m.models.items() if v['name'].startswith(prefix))
    aux=m.models[model]['aux']
    draft=next((p for p,t in aux.items() if t==spec),'')
    mm=next((p for p,t in aux.items() if t=='vision'),'') if vision else ''
    cfg=dict(model=model,engine=engine,spec=spec,draft=draft,vision=mm,fa='on',k=kv,v=kv,
             layers=99,ctx=4096,autoCtx=True)
    print(prefix,spec,vision,kv,flush=True)
    try:
        if vision:
            m.load(cfg)
            m.generate([dict(role='user',content='What is the dominant color of this image? Answer in one English word.')],m.tuning.image_url(sample()))
            print(m.history[-1]['content'][:100])
            assert 'red' in m.history[-1]['content'].lower()
        else:
            r=m.bench(cfg,'live',2)
            print(r['tg'],r['pp'],r['drafted'],r['accepted'],r['sensors'])
        return True
    except Exception as exc:
        print(str(exc), (m.DATA/'server.log').read_text('utf8',errors='replace')[-600:],flush=True)
        return False
    finally:
        m.stop()


if __name__=='__main__':
    guard=m.gpu.child_guard()
    m.scan()
    m.history.clear()
    threading.Thread(target=m.monitor,daemon=True).start()
    threading.Thread(target=m.telemetry,daemon=True).start()
    with tempfile.TemporaryDirectory() as folder:
        m.DATA=Path(folder)
        results=[exercise('Qwen3.5','draft-mtp'),exercise('Qwen3.5',vision=True),
                 exercise('Gemma','draft-mtp'),exercise('Granite',kv='q8_0'),
                 exercise('Granite','ngram-simple')]
        print(results)
        assert all(results)
