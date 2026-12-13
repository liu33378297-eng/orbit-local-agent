import struct
import tempfile
import unittest
from pathlib import Path
import tuning as t
from unittest.mock import patch
from test_hardware import sample


def _pack_gguf_str(s):
    b = s.encode('utf8')
    return struct.pack('<Q', len(b)) + b


def write_synthetic_gguf(path, arch='qwen4exp', kv_extra=None, tensors=None, pad_bytes=0):
    kv = {
        'general.architecture': ('str', arch),
        f'{arch}.attention.head_count': ('u32', 8),
        f'{arch}.attention.head_count_kv': ('u32', 2),
        f'{arch}.embedding_length': ('u32', 1024),
        f'{arch}.block_count': ('u32', 8),
        f'{arch}.context_length': ('u32', 8192),
    }
    if kv_extra:
        kv.update(kv_extra)
    tensors = tensors or []
    parts = [b'GGUF', struct.pack('<IQQ', 3, len(tensors), len(kv))]
    for k, (kind, val) in kv.items():
        parts.append(_pack_gguf_str(k))
        if kind == 'str':
            parts.append(struct.pack('<I', 8) + _pack_gguf_str(val))
        elif kind == 'u32':
            parts.append(struct.pack('<II', 4, val))
    offset = 0
    for name, dims, ttype in tensors:
        parts.append(_pack_gguf_str(name))
        parts.append(struct.pack('<I', len(dims)))
        for d in dims:
            parts.append(struct.pack('<Q', d))
        parts.append(struct.pack('<IQ', ttype, offset))
        offset += 64
    if pad_bytes:
        parts.append(b'\0' * pad_bytes)
    Path(path).write_bytes(b''.join(parts))

class Tuning(unittest.TestCase):
    def setUp(self):
        self.models={'A':dict(mtp=True,aux={'vision.gguf':'vision'},size=4*t.GIB,
                              limit=131072,key=40960,value=40960)}
        self.engines=['gpu1','gpu2']
        self.cfg=t.normalize(dict(model='A',engine='gpu1',ctx=131072,layers=99,fa='auto',autoCtx=True),
                             self.models,self.engines)

    def test_context(self):
        a=t.fit(self.cfg,self.models['A'],10*t.GIB)
        b=t.fit(dict(self.cfg,k='q8_0',v='q8_0'),self.models['A'],10*t.GIB)
        self.assertLess(a['ctx'],b['ctx'])
        self.assertEqual(a['ctx']%512,0)
        self.assertLessEqual(b['ctx'],131072)
        with self.assertRaises(ValueError):
            t.fit(self.cfg,self.models['A'],5*t.GIB)

    def test_modes(self):
        plans=t.candidates(self.cfg,self.engines,True,self.models,self.engines)
        self.assertEqual(len(plans),8)
        self.assertEqual(sum(x['spec']=='draft-mtp' for x in plans),2)
        for extras in [dict(vision='wrong'),dict(draft='X',spec='draft-simple'),
                       dict(spec='bad'),dict(v='q4_0',fa='off'),dict(k='unknown')]:
            with self.assertRaises(ValueError):
                t.normalize(dict(self.cfg,**extras),self.models,self.engines)
        with self.assertRaises(ValueError):
            t.flags(dict(self.cfg,spec='draft-mtp'),'')

    def test_goal(self):
        rows=[dict(tg=50,pp=900),dict(tg=60,pp=700),dict(tg=100,pp=0)]
        self.assertEqual(t.best(rows,'tg'),rows[1])
        self.assertEqual(t.best(rows,'pp'),rows[0])
        self.assertIsNone(t.best([],'tg'))

    def test_image(self):
        self.assertEqual(t.image_url(sample()),sample())
        for v in ['file:///test','https://example.com','data:image/png;base64,YQ==']:
            with self.assertRaises(ValueError):
                t.image_url(v)

    def test_partial_failure(self):
        import manager as m
        s=dict(profiles={},winners={},prefs={})
        def run(cfg,*args):
            if cfg['engine']=='gpu1':
                raise ValueError('incompatible')
            return dict(cfg,pp=900,tg=50,stamp='test')
        with patch.multiple(m,models=self.models,engines=self.engines,state=s,
                            bench=run,stop=lambda:None,save=lambda *_:None):
            m.batch(self.cfg,dict(names=self.engines))
        self.assertEqual(s['winners']['A']['config']['engine'],'gpu2')
        self.assertEqual(len(s['batch']['errors']),1)
        self.assertNotIn('gpu1',s['profiles']['A'])

    def test_synthetic_gguf_sharded_embd_inspection_and_vram_fit(self):
        # Build a 2-shard synthetic GGUF with token_embd (F16) in shard 1 and per_layer_token_embd (Q4_0) in shard 2
        # F16 [1024, 1024] = 2 MiB; Q4_0 [1024, 2048] = (2097152 // 32) * 18 = 1179648 bytes
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mdir = root / 'SynthModel'
            mdir.mkdir()
            s1 = mdir / 'synth-00001-of-00002.gguf'
            s2 = mdir / 'synth-00002-of-00002.gguf'
            write_synthetic_gguf(s1, tensors=[('token_embd.weight', [1024, 1024], 1)], pad_bytes=1024)
            write_synthetic_gguf(s2, tensors=[('per_layer_token_embd.weight', [1024, 2048], 2)], pad_bytes=1024)
            models, _ = t.catalog(root)
            self.assertIn(str(s1), models)
            m = models[str(s1)]
            self.assertEqual(m['embd']['token'], 1024 * 1024 * 2)
            self.assertEqual(m['embd']['per_layer'], (1024 * 2048 // 32) * 18)
            self.assertEqual(m['embd']['shards'], 2)
            self.assertFalse(m['embd']['missing_shards'])

            # Missing shard 2 -> detected as missing_shards and conservatively not deducted
            s2.unlink()
            t.info.cache_clear()
            models2, _ = t.catalog(root)
            self.assertTrue(models2[str(s1)]['embd']['missing_shards'])

    def test_embd_offload_mmap_flags_conservative_and_legacy_preset_compat(self):
        help_full = '--flash-attn --cache-type-k --cache-type-v --override-tensor --load-mode --lazy-mode'
        help_basic = '--flash-attn --cache-type-k --cache-type-v --mmap --no-mmap'
        pl_bytes = 12 * t.GIB
        tk_bytes = 1 * t.GIB
        big_m = dict(
            mtp=False, aux={}, size=24 * t.GIB, limit=32768, key=40960, value=40960,
            embd=dict(per_layer=pl_bytes, token=tk_bytes, per_layer_names=['per_layer_token_embd.weight'],
                      token_names=['token_embd.weight'], unknown=False, shards=1, missing_shards=False),
        )
        plain_m = dict(
            mtp=False, aux={}, size=24 * t.GIB, limit=32768, key=40960, value=40960,
            embd=dict(per_layer=0, token=tk_bytes, per_layer_names=[], token_names=['token_embd.weight'],
                      unknown=False, shards=1, missing_shards=False),
        )
        models = {'big': big_m, 'plain': plain_m}
        engines = ['ROCm 2.86.1']

        # Legacy preset missing embdOffload/loadMode normalizes cleanly to 'auto' and emits no new flags
        legacy = t.normalize(dict(model='big', engine='ROCm 2.86.1', ctx=4096, layers=99, fa='auto'), models, engines)
        self.assertEqual(legacy['embdOffload'], 'auto')
        self.assertEqual(legacy['loadMode'], 'auto')
        self.assertEqual(t.flags(legacy, help_full), [])

        # Without CPU offload, 20 GiB VRAM cannot fit 24 GiB + 2 GiB safety margin
        with self.assertRaises(ValueError):
            t.fit(dict(legacy, autoCtx=True), big_m, 20 * t.GIB, help_full)

        # With per_layer_cpu (12 GiB on CPU) + supported engine, GPU weights drop to 12 GiB -> fits in 20 GiB!
        off_cfg = t.normalize(dict(legacy, autoCtx=True, embdOffload='per_layer_cpu', loadMode='mmap_lazy'), models, engines)
        fitted = t.fit(off_cfg, big_m, 20 * t.GIB, help_full)
        self.assertGreaterEqual(fitted['ctx'], 1024)
        fl = t.flags(fitted, help_full)
        self.assertIn('--override-tensor', fl)
        self.assertIn('per_layer_token_embd=CPU', fl)
        self.assertIn('--load-mode', fl)
        self.assertIn('--lazy-mode', fl)

        # Target tensor absent in plain model -> conservative: NO deduction -> still fails in 20 GiB
        off_plain = t.normalize(dict(legacy, model='plain', autoCtx=True, embdOffload='per_layer_cpu'), models, engines)
        est_plain = t.estimate_vram(off_plain, plain_m, help_full)
        self.assertEqual(est_plain['cpu_embd'], 0)
        self.assertIn('未包含 per_layer_token_embd', est_plain['reason'])
        with self.assertRaises(ValueError):
            t.fit(off_plain, plain_m, 20 * t.GIB, help_full)

        # Engine without --override-tensor -> conservative (no deduction) & flags() rejects
        est_nosup = t.estimate_vram(off_cfg, big_m, help_basic)
        self.assertEqual(est_nosup['cpu_embd'], 0)
        self.assertIn('--override-tensor', est_nosup['reason'])
        with self.assertRaises(ValueError):
            t.flags(off_cfg, help_basic)

        # layers == 0 -> does not double-deduct CPU embedding on top of -ngl 0
        est_cpu = t.estimate_vram(dict(off_cfg, layers=0), big_m, help_full)
        self.assertEqual(est_cpu['cpu_embd'], 0)
        self.assertIn('不重复扣减', est_cpu['reason'])

        # mmap alone NEVER reduces GPU weight estimate
        mmap_only = t.normalize(dict(legacy, loadMode='mmap'), models, engines)
        est_mmap = t.estimate_vram(mmap_only, big_m, help_full)
        self.assertEqual(est_mmap['gpu_weights'], big_m['size'])
        self.assertEqual(t.flags(mmap_only, help_basic), ['--mmap'])
        self.assertEqual(t.flags(t.normalize(dict(legacy, loadMode='no_mmap'), models, engines), help_basic), ['--no-mmap'])
        with self.assertRaises(ValueError):
            t.normalize(dict(legacy, embdOffload='bad_mode'), models, engines)
        with self.assertRaises(ValueError):
            t.normalize(dict(legacy, loadMode='bad_mode'), models, engines)

    def test_r51_shard_validation_states_and_rescan(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # 1) Legacy single-file without split.* -> unverified (reason given), NOT invalid, allowed to normalize & fit
            leg_dir = root / 'LegacySingle'
            leg_dir.mkdir()
            leg = leg_dir / 'model-Q8_0.gguf'
            write_synthetic_gguf(leg, tensors=[('token_embd.weight', [1024, 1024], 1)], pad_bytes=4096)
            models, _ = t.catalog(root)
            lm = models[str(leg)]
            self.assertEqual(lm['status'], 'unverified')
            self.assertFalse(lm['shardCheck']['verified'])
            self.assertTrue(lm['statusReason'])
            cfg_leg = t.normalize(dict(model=str(leg), engine='ROCm 1', ctx=4096, layers=99, fa='auto', autoCtx=True), models, ['ROCm 1'])
            self.assertEqual(t.fit(cfg_leg, lm, 8 * t.GIB)['ctx'], 4096)

            # 2) Verified single-file with split.no=0, split.count=1, split.tensors.count=1 -> complete
            ver_dir = root / 'VerifiedSingle'
            ver_dir.mkdir()
            ver = ver_dir / 'model-ver.gguf'
            write_synthetic_gguf(
                ver,
                kv_extra={'split.no': ('u32', 0), 'split.count': ('u32', 1), 'split.tensors.count': ('u32', 1)},
                tensors=[('token_embd.weight', [1024, 1024], 1)],
            )
            models, _ = t.catalog(root)
            self.assertEqual(models[str(ver)]['status'], 'complete')
            self.assertTrue(models[str(ver)]['shardCheck']['verified'])

            # 3) Standard 2-shard broken dir: missing shard 2 + non-standard .gguf_file + mmproj + other quant
            q_dir = root / 'BrokenMulti'
            q_dir.mkdir()
            s1 = q_dir / 'Demo-IQ2_XS-00001-of-00002.gguf'
            s2 = q_dir / 'Demo-IQ2_XS-00002-of-00002.gguf'
            other_q = q_dir / 'Demo-Q8_0.gguf'
            mmproj = q_dir / 'Demo-mmproj-Q8_0.gguf'
            engram = q_dir / 'engram-Q5_1.gguf_file'
            write_synthetic_gguf(
                s1,
                kv_extra={'split.no': ('u32', 0), 'split.count': ('u32', 2), 'split.tensors.count': ('u32', 3)},
                tensors=[('t0', [32, 32], 1), ('t1', [32, 32], 1)],
                pad_bytes=2048,
            )
            write_synthetic_gguf(other_q, tensors=[('t0', [32, 32], 1)], pad_bytes=1024)
            write_synthetic_gguf(mmproj, arch='clip', tensors=[('v.weight', [32, 32], 1)], pad_bytes=512)
            write_synthetic_gguf(
                engram,
                kv_extra={'split.no': ('u32', 0), 'split.count': ('u32', 1), 'split.tensors.count': ('u32', 882)},
                tensors=[('per_layer_token_embd.weight', [128, 32], 1)],
                pad_bytes=4096,
            )
            t.info.cache_clear()
            models, aux = t.catalog(root)
            self.assertIn(str(s1), models)
            self.assertIn(str(other_q), models)
            self.assertIn(str(mmproj), aux)
            self.assertNotIn(str(engram), models)
            self.assertNotIn(str(engram), aux)
            self.assertTrue(engram.exists())  # never renamed or deleted
            bm = models[str(s1)]
            self.assertEqual(bm['status'], 'invalid')
            self.assertFalse(bm['shardCheck']['verified'])
            self.assertEqual(bm['size'], s1.stat().st_size)  # partial size only, not forged full
            self.assertIn('Demo-IQ2_XS-00002-of-00002.gguf', ' '.join(bm['shardCheck']['missing']))
            self.assertTrue(any(c['file'] == 'engram-Q5_1.gguf_file' and c['split_count'] == 1 for c in bm['shardCheck']['candidates']))
            # Other quant & mmproj in same directory remain unmerged & valid
            self.assertEqual(models[str(other_q)]['status'], 'unverified')

            # 4) Name matches 00002-of-00002, but internal split.no is wrong (0 instead of 1)
            write_synthetic_gguf(
                s2,
                kv_extra={'split.no': ('u32', 0), 'split.count': ('u32', 2), 'split.tensors.count': ('u32', 3)},
                tensors=[('t2', [32, 32], 1)],
                pad_bytes=1024,
            )
            t.info.cache_clear()
            models, _ = t.catalog(root)
            self.assertEqual(models[str(s1)]['status'], 'invalid')
            self.assertIn('split.no', models[str(s1)]['statusReason'])

            # 5) Fix shard 2 header -> rescan flips to complete!
            write_synthetic_gguf(
                s2,
                kv_extra={'split.no': ('u32', 1), 'split.count': ('u32', 2), 'split.tensors.count': ('u32', 3)},
                tensors=[('t2', [32, 32], 1)],
                pad_bytes=1024,
            )
            t.info.cache_clear()
            models, _ = t.catalog(root)
            self.assertEqual(models[str(s1)]['status'], 'complete')
            self.assertTrue(models[str(s1)]['shardCheck']['verified'])
            self.assertEqual(models[str(s1)]['size'], s1.stat().st_size + s2.stat().st_size)

            # 6) Mismatched split.count and mismatched split.tensors.count -> invalid
            write_synthetic_gguf(
                s2,
                kv_extra={'split.no': ('u32', 1), 'split.count': ('u32', 3), 'split.tensors.count': ('u32', 3)},
                tensors=[('t2', [32, 32], 1)],
            )
            t.info.cache_clear()
            models, _ = t.catalog(root)
            self.assertEqual(models[str(s1)]['status'], 'invalid')
            self.assertIn('split.count', models[str(s1)]['statusReason'])

            write_synthetic_gguf(
                s2,
                kv_extra={'split.no': ('u32', 1), 'split.count': ('u32', 2), 'split.tensors.count': ('u32', 4)},
                tensors=[('t2', [32, 32], 1)],
            )
            t.info.cache_clear()
            models, _ = t.catalog(root)
            self.assertEqual(models[str(s1)]['status'], 'invalid')

            # 7) Orphan group missing shard 1 (delete s1, keep valid s2) -> still surfaced & marked invalid
            write_synthetic_gguf(
                s2,
                kv_extra={'split.no': ('u32', 1), 'split.count': ('u32', 2), 'split.tensors.count': ('u32', 3)},
                tensors=[('t2', [32, 32], 1)],
            )
            s1.unlink()
            t.info.cache_clear()
            models, _ = t.catalog(root)
            self.assertIn(str(s2), models)
            self.assertEqual(models[str(s2)]['status'], 'invalid')
            self.assertIn('Demo-IQ2_XS-00001-of-00002.gguf', ' '.join(models[str(s2)]['shardCheck']['missing']))

            # 8) Non-contiguous 3-shard (00001 + 00003 missing 00002) and duplicate shard index
            gap_dir = root / 'Gap3'
            gap_dir.mkdir()
            g1 = gap_dir / 'G-00001-of-00003.gguf'
            g3 = gap_dir / 'G-00003-of-00003.gguf'
            g1_dup = gap_dir / 'G-1-of-00003.gguf'
            write_synthetic_gguf(g1, kv_extra={'split.no': ('u32', 0), 'split.count': ('u32', 3), 'split.tensors.count': ('u32', 3)}, tensors=[('t0', [32, 32], 1)])
            write_synthetic_gguf(g3, kv_extra={'split.no': ('u32', 2), 'split.count': ('u32', 3), 'split.tensors.count': ('u32', 3)}, tensors=[('t2', [32, 32], 1)])
            t.info.cache_clear()
            models, _ = t.catalog(root)
            self.assertEqual(models[str(g1)]['status'], 'invalid')
            self.assertIn('G-00002-of-00003.gguf', ' '.join(models[str(g1)]['shardCheck']['missing']))
            write_synthetic_gguf(g1_dup, kv_extra={'split.no': ('u32', 0), 'split.count': ('u32', 3), 'split.tensors.count': ('u32', 3)}, tensors=[('t0', [32, 32], 1)])
            t.info.cache_clear()
            models, _ = t.catalog(root)
            self.assertEqual(models[str(g1)]['status'], 'invalid')

    def test_r51_invalid_main_or_draft_rejected_before_stop_fit_popen(self):
        import manager as m
        import subprocess
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gdir = root / 'Good'
            gdir.mkdir()
            good = gdir / 'good.gguf'
            write_synthetic_gguf(good, kv_extra={'split.no': ('u32', 0), 'split.count': ('u32', 1), 'split.tensors.count': ('u32', 1)}, tensors=[('token_embd.weight', [1024, 1024], 1)])
            bdir = root / 'Bad'
            bdir.mkdir()
            bad1 = bdir / 'bad-00001-of-00002.gguf'
            write_synthetic_gguf(bad1, kv_extra={'split.no': ('u32', 0), 'split.count': ('u32', 2), 'split.tensors.count': ('u32', 2)}, tensors=[('t0', [32, 32], 1)])
            ddir = root / 'BadDraft'
            ddir.mkdir()
            bd1 = ddir / 'draft-00001-of-00002.gguf'
            write_synthetic_gguf(bd1, kv_extra={'split.no': ('u32', 0), 'split.count': ('u32', 2), 'split.tensors.count': ('u32', 2)}, tensors=[('t0', [32, 32], 1)])
            bad_mtp = gdir / 'mtp-bad-00001-of-00002.gguf'
            write_synthetic_gguf(bad_mtp, arch='qwen4exp-assistant', kv_extra={'split.no': ('u32', 0), 'split.count': ('u32', 2), 'split.tensors.count': ('u32', 2)}, tensors=[('t0', [32, 32], 1)])

            t.info.cache_clear()
            models, _ = t.catalog(root)
            engines = {'ROCm 2.86.1': root / 'llama-server.exe'}
            running_cfg = dict(model=str(good), engine='ROCm 2.86.1', ctx=4096, layers=99, fa='auto')
            fake_state = dict(
                active=dict(running_cfg), requested=dict(running_cfg), capability='native',
                sessionId='s1', projectId='p1', busy=False, error='', lastRoute='', failover='',
                presets={'broken_route': dict(config=dict(model=str(bad1), engine='ROCm 2.86.1', ctx=4096, layers=99, fa='auto'), sampling={})},
                routes={'agent': 'broken_route'}, profiles={}, winners={}, prefs={}, sampling={},
                memories={}, memory='', skills=[], manualSkills=[], history=[],
            )
            fake_lib = SimpleNamespace(change=lambda d: None)
            fake_rt = SimpleNamespace(
                tasks=SimpleNamespace(t=dict(id='t1', sessionId='s1', status='已暂停', pending=None, prompt='go', mode='human'), key='k', check=lambda: None),
                bind=lambda **kw: None, logkey='lk',
            )
            bad_main_cfg = dict(model=str(bad1), engine='ROCm 2.86.1', ctx=4096, layers=99, fa='auto', autoCtx=True)
            bad_draft_cfg = dict(model=str(good), engine='ROCm 2.86.1', ctx=4096, layers=99, fa='auto', spec='draft-simple', draft=str(bd1))
            bad_mtp_cfg = dict(model=str(good), engine='ROCm 2.86.1', ctx=4096, layers=99, fa='auto', spec='draft-mtp', draft=str(bad_mtp))

            with patch.multiple(m, models=models, engines=engines, state=fake_state, library=fake_lib, runtime=fake_rt, persist=lambda *a: None, save=lambda *a: None), \
                 patch.object(m, 'stop') as stop_mock, \
                 patch.object(t, 'fit') as fit_mock, \
                 patch.object(subprocess, 'Popen') as popen_mock:
                for act_name, payload in [
                    ('load', dict(config=bad_main_cfg, sampling={})),
                    ('load', dict(config=bad_draft_cfg, sampling={})),
                    ('load', dict(config=bad_mtp_cfg, sampling={})),
                    ('batch', dict(config=bad_main_cfg, names=['ROCm 2.86.1'], sampling={})),
                    ('batch', dict(config=bad_draft_cfg, names=['ROCm 2.86.1'], sampling={})),
                    ('send', dict(config=dict(running_cfg), agent=True, text='hi', mode='human', sampling={}, budget={})),
                    ('resume', dict(id='t1', session='s1', config=dict(running_cfg), sampling={}, budget={})),
                ]:
                    fake_state['error'] = ''
                    m.work(act_name, payload)
                    self.assertTrue(fake_state['error'], f'Expected rejection for {act_name}')
                    stop_mock.assert_not_called()
                    fit_mock.assert_not_called()
                    popen_mock.assert_not_called()
                    self.assertEqual(fake_state['active'], running_cfg)

                # Saving preset with broken model also rejected
                fake_state['error'] = ''
                m.work('library', dict(op='preset', name='badp', config=bad_main_cfg, sampling={}))
                self.assertTrue(fake_state['error'])

                # Batch with valid base model + search=True records broken candidate failure and continues valid candidate
                valid_main_cfg = dict(model=str(good), engine='ROCm 2.86.1', ctx=4096, layers=99, fa='auto')
                good_row = dict(valid_main_cfg, pp=800, tg=60, stamp='now', used=1000)
                with patch.object(m, 'bench', return_value=good_row):
                    m.batch(valid_main_cfg, dict(names=['ROCm 2.86.1'], search=True))
                self.assertEqual(fake_state['batch']['status'], '已完成')
                self.assertTrue(any('mtp' in str(e.get('plan', {}).get('spec', '')) or e.get('error') for e in fake_state['batch']['errors']))

    def test_r51_qwen4_dir_readonly_diagnostic(self):
        qdir = Path(r'F:\.lmstudio\models\Qwen4-35B-A3B')
        if not qdir.exists():
            self.skipTest('Qwen4-35B-A3B directory not present')
        before = sorted((p.name, p.stat().st_size, p.stat().st_mtime_ns) for p in qdir.iterdir())
        t.info.cache_clear()
        models, _ = t.catalog(qdir.parent)
        after = sorted((p.name, p.stat().st_size, p.stat().st_mtime_ns) for p in qdir.iterdir())
        self.assertEqual(before, after)
        q_entries = [v for k, v in models.items() if Path(k).parent == qdir]
        self.assertTrue(q_entries)
        for m_info in q_entries:
            self.assertIn(m_info['status'], ('complete', 'invalid', 'unverified'))
            self.assertIn('shardCheck', m_info)

    def test_r51_rechecks_live_weights_before_unloading_another_model(self):
        import manager as m
        from unittest.mock import Mock

        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            main=root/'main-00001-of-00002.gguf'
            second=root/'main-00002-of-00002.gguf'
            draft=root/'draft-00001-of-00002.gguf'
            draft_second=root/'draft-00002-of-00002.gguf'
            vision=root/'mmproj.gguf'
            def shard(path,index,pad=0):
                write_synthetic_gguf(path,kv_extra={
                    'split.no':('u32',index),'split.count':('u32',2),'split.tensors.count':('u32',2)
                },tensors=[('weight',[32,32],1)],pad_bytes=pad)
            for first,last in ((main,second),(draft,draft_second)):
                shard(first,0)
                shard(last,1)
            write_synthetic_gguf(vision,arch='clip')
            models,_=t.catalog(root)
            engine='Test'
            cfg=dict(model=str(main),engine=engine,ctx=4096,layers=99,fa='auto',autoCtx=True)
            previous=dict(cfg,model='already-running')
            state=dict(active=previous,requested=previous)
            running=Mock()
            running.poll.return_value=None
            with patch.multiple(m,models=models,engines={engine:root/'llama-server.exe'},
                                state=state,proc=running,runtime=None), \
                 patch.object(m,'stop',side_effect=AssertionError('运行中的引擎被停止')) as stop, \
                 patch.object(t,'fit') as fit, \
                 patch.object(m.subprocess,'Popen') as popen:
                for change,restore,config,reason in (
                    (second.unlink,lambda:shard(second,1),cfg,'缺少分片.*main-00002'),
                    (lambda:shard(draft_second,0),lambda:shard(draft_second,1),
                     dict(cfg,spec='draft-simple',draft=str(draft)),'草稿模型.*split.no'),
                    (vision.unlink,lambda:write_synthetic_gguf(vision,arch='clip'),
                     dict(cfg,vision=str(vision)),'视觉投影.*mmproj'),
                    (lambda:shard(second,1,pad=1),lambda:shard(second,1),cfg,'main-00002.*重新扫描'),
                ):
                    # Each case starts from a fresh scan. The mutation happens afterwards.
                    current,_=t.catalog(root)
                    models.update(current)
                    change()
                    with self.assertRaisesRegex(ValueError,reason):
                        m.load(config)
                    restore()
                second.unlink()
                with self.assertRaisesRegex(ValueError,'所有组合均未完成'):
                    m.batch(cfg,dict(names=[engine]))
                self.assertIn('main-00002',state['batch']['errors'][0]['error'])
                self.assertIs(state['active'],previous)
                self.assertIs(m.proc,running)
                stop.assert_not_called()
                fit.assert_not_called()
                popen.assert_not_called()

    def test_r51_scan_reports_specific_preset_weight_errors(self):
        import manager as m
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            model=root/'main.gguf'
            draft=root/'draft-00001-of-00002.gguf'
            missing=root/'missing.gguf'
            write_synthetic_gguf(model,kv_extra={'split.no':('u32',0),'split.count':('u32',1)})
            write_synthetic_gguf(draft,kv_extra={'split.no':('u32',0),'split.count':('u32',2)})
            engine=root/'engine'/'llama.cpp-win-x86_64-avx2-1'
            engine.mkdir(parents=True)
            (engine/'llama-server.exe').touch()
            base=dict(engine='CPU 1',model=str(model))
            presets={
                'broken':dict(base,spec='draft-simple',draft=str(draft)),
                'missing':dict(base,spec='draft-simple',draft=str(missing)),
                'disabled':dict(base,spec='none',draft=str(missing)),
                'external':dict(base,external=True,spec='draft-simple',draft=str(missing)),
                'engine':dict(base,engine='Unavailable'),
            }
            library=SimpleNamespace(p={'presets':{key:dict(config=cfg) for key,cfg in presets.items()}})
            state={}
            with patch.multiple(m,MODEL_ROOT=root,ROOT=engine.parent,CUSTOM=root/'custom',
                                state=state,models={},engines={},library=library), \
                 patch.object(m.registry,'scan',return_value={}), \
                 patch.object(t,'capabilities',return_value=''):
                m.scan()
            issues={item['preset']:item for item in state['stalePresets']}
            self.assertEqual(set(issues),{'broken','missing','engine'})
            self.assertIn('草稿模型',issues['broken']['reason'])
            self.assertIn('draft-00002-of-00002.gguf',issues['broken']['reason'])
            self.assertIn('草稿模型',issues['missing']['reason'])
            self.assertIn('missing.gguf',issues['missing']['reason'])
            self.assertIn('引擎',issues['engine']['reason'])

    def test_r52_unified_vram_estimate_exact_bytes_and_fit_consistency(self):
        import manager as m
        import json
        from http.server import ThreadingHTTPServer
        from urllib.request import Request, urlopen
        import threading

        half_gib = t.GIB // 2
        qtr3_gib = (t.GIB * 3) // 4
        one25_gib = (t.GIB * 5) // 4
        help_full = '--flash-attn --cache-type-k --cache-type-v --override-tensor --spec-type --model-draft --spec-draft-n-max --mmproj'

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mdir = root / 'Main10'
            mdir.mkdir()
            main_p = mdir / 'main-00001-of-00001.gguf'
            vis_p = mdir / 'main-mmproj-Q8_0.gguf'
            main_p.write_bytes(b'm')
            vis_p.write_bytes(b'v')

            ddir = root / 'Draft2'
            ddir.mkdir()
            d1_p = ddir / 'draft-00001-of-00002.gguf'
            d2_p = ddir / 'draft-00002-of-00002.gguf'
            d1_p.write_bytes(b'd1')
            d2_p.write_bytes(b'd2')

            sc_ok = dict(status='complete', verified=True, reason='ok', issues=[], missing=[], duplicates=[],
                         expected_shards=1, found_shards=1, declared_tensors=1, actual_tensors=1,
                         found_size=10 * t.GIB, size_complete=True, files=[], candidates=[])
            models = {
                str(main_p): dict(
                    name='Main10', arch='qwen4exp', mtp=True, size=10 * t.GIB, limit=32768,
                    key=40960, value=40960, status='complete', statusReason='ok', shardCheck=sc_ok,
                    embd=dict(per_layer=3 * t.GIB, token=t.GIB, per_layer_names=['per_layer_token_embd.weight'],
                              token_names=['token_embd.weight'], unknown=False, shards=1, missing_shards=False),
                    aux={str(vis_p): 'vision'},
                    auxInfo={str(vis_p): dict(kind='vision', size=half_gib, status='complete', statusReason='ok', shardCheck=sc_ok)},
                ),
                str(d1_p): dict(
                    name='Draft2', arch='qwen4exp', mtp=False, size=qtr3_gib + one25_gib, limit=32768,
                    key=4096, value=4096, status='complete', statusReason='ok',
                    shardCheck=dict(sc_ok, expected_shards=2, found_shards=2, found_size=qtr3_gib + one25_gib),
                    embd=dict(per_layer=0, token=0, per_layer_names=[], token_names=[], unknown=False, shards=2, missing_shards=False),
                    aux={}, auxInfo={},
                ),
            }
            engines = {'ROCm 2.86.1': root / 'llama-server.exe'}
            engines['ROCm 2.86.1'].write_bytes(b'exe')

            # 1) All ON: main 10 + vision 0.5 + 2-shard draft (0.75 + 1.25 = 2.0) = 12.5 GiB; cpu_embd = 3 GiB; gpu = 9.5 GiB
            cfg_all = t.normalize(dict(
                model=str(main_p), engine='ROCm 2.86.1', ctx=4096, layers=99, fa='auto',
                vision=str(vis_p), spec='draft-simple', draft=str(d1_p), embdOffload='per_layer_cpu',
            ), models, engines)
            est_all = t.estimate_vram(cfg_all, models[str(main_p)], help_full, models=models)
            self.assertEqual(est_all['main_bytes'], 10 * t.GIB)
            self.assertEqual(est_all['vision_bytes'], half_gib)
            self.assertEqual(est_all['draft_bytes'], qtr3_gib + one25_gib)
            self.assertEqual(est_all['total_weights'], 10 * t.GIB + half_gib + qtr3_gib + one25_gib)
            self.assertEqual(est_all['cpu_embd'], 3 * t.GIB)
            self.assertEqual(est_all['gpu_weights'], 9 * t.GIB + half_gib)
            self.assertEqual(est_all['safety_margin'], 2 * t.GIB)
            unverified = dict(models[str(main_p)], status='unverified', statusReason='缺少分片元数据')
            estimate = t.estimate_vram(cfg_all, unverified, help_full, models=models)
            self.assertEqual(estimate['cpu_embd'], 0)
            self.assertEqual(estimate['gpu_weights'], estimate['total_weights'])
            self.assertIn('无法验证', estimate['reason'])

            # 2) Vision OFF & Speculative NONE (even if stale draft string passed before normalize) -> 10 GiB total, 7 GiB GPU
            cfg_off = t.normalize(dict(cfg_all, vision='', spec='none', draft=str(d1_p)), models, engines)
            self.assertEqual(cfg_off['draft'], '')
            est_off = t.estimate_vram(cfg_off, models[str(main_p)], help_full, models=models)
            self.assertEqual(est_off['main_bytes'], 10 * t.GIB)
            self.assertEqual(est_off['vision_bytes'], 0)
            self.assertEqual(est_off['draft_bytes'], 0)
            self.assertEqual(est_off['total_weights'], 10 * t.GIB)
            self.assertEqual(est_off['cpu_embd'], 3 * t.GIB)
            self.assertEqual(est_off['gpu_weights'], 7 * t.GIB)

            # 3) Built-in MTP adds zero extra weights
            cfg_mtp = t.normalize(dict(cfg_off, spec='draft-mtp', draft=''), models, engines)
            est_mtp = t.estimate_vram(cfg_mtp, models[str(main_p)], help_full, models=models)
            self.assertEqual(est_mtp['draft_bytes'], 0)
            self.assertEqual(est_mtp['total_weights'], 10 * t.GIB)

            # 4) Adding draft shrinks autoCtx or explicitly rejects when VRAM tight
            avail_tight = 12 * t.GIB
            fit_no_draft = t.fit(dict(cfg_off, ctx=32768, autoCtx=True), models[str(main_p)], avail_tight, help_full, models=models)
            fit_with_draft = t.fit(dict(cfg_off, spec='draft-simple', draft=str(d1_p), ctx=32768, autoCtx=True), models[str(main_p)], avail_tight, help_full, models=models)
            self.assertLess(fit_with_draft['ctx'], fit_no_draft['ctx'])
            with self.assertRaises(ValueError):
                t.fit(dict(cfg_off, spec='draft-simple', draft=str(d1_p), ctx=32768, autoCtx=True), models[str(main_p)], 10 * t.GIB + half_gib, help_full, models=models)

            # 5) Preview /estimate endpoint matches estimate_vram & fit bit-for-bit without calling stop() or load()
            fake_state = dict(sessionId='sess-r52', busy=False, used=4 * t.GIB, engineCaps={'ROCm 2.86.1': t.engine_caps(help_full)})
            srv = ThreadingHTTPServer(('127.0.0.1', 0), m.Handler)
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            self.addCleanup(srv.server_close)
            self.addCleanup(th.join)
            self.addCleanup(srv.shutdown)
            url = f'http://127.0.0.1:{srv.server_port}/estimate'

            with patch.multiple(m, models=models, engines=engines, state=fake_state, capacity=16 * t.GIB, ORIGIN=f'http://127.0.0.1:{srv.server_port}'), \
                 patch.object(t, 'capabilities', return_value=help_full), \
                 patch.object(m, 'stop') as stop_mock, \
                 patch.object(m, 'load') as load_mock:
                hdrs = {'Content-Type': 'application/json', 'X-Local': m.TOKEN, 'Origin': f'http://127.0.0.1:{srv.server_port}'}
                req = Request(url, data=json.dumps({'session': 'sess-r52', 'config': dict(cfg_all, autoCtx=False)}).encode(),
                              headers=hdrs)
                with urlopen(req, timeout=5) as resp:
                    body = json.loads(resp.read())
                for k in ('main_bytes', 'vision_bytes', 'draft_bytes', 'total_weights', 'cpu_embd', 'gpu_weights', 'kv_bytes', 'safety_margin'):
                    self.assertEqual(body[k], est_all[k])
                # AutoCtx preview uses exact same ctx and kv_bytes as fit()
                req2 = Request(url, data=json.dumps({'session': 'sess-r52', 'config': dict(cfg_off, spec='draft-simple', draft=str(d1_p), ctx=32768, autoCtx=True)}).encode(),
                               headers=hdrs)
                with urlopen(req2, timeout=5) as resp:
                    body2 = json.loads(resp.read())
                fit_same = t.fit(dict(cfg_off, spec='draft-simple', draft=str(d1_p), ctx=32768, autoCtx=True),
                                 models[str(main_p)], 12 * t.GIB, help_full, models=models)
                est_fit = t.estimate_vram(fit_same, models[str(main_p)], help_full, models=models)
                self.assertEqual(body2['ctx'], fit_same['ctx'])
                self.assertEqual(body2['kv_bytes'], est_fit['kv_bytes'])
                self.assertEqual(body2['gpu_weights'], est_fit['gpu_weights'])
                fake_state.update(active=fit_same, requested=t.normalize(
                    dict(cfg_off, spec='draft-simple', draft=str(d1_p), ctx=32768, autoCtx=True), models, engines),
                    used=15*t.GIB)
                with urlopen(req2, timeout=5) as resp:
                    applied = json.load(resp)
                self.assertEqual(applied['fitted_ctx'], fit_same['ctx'])
                self.assertEqual(applied['kv_bytes'], est_fit['kv_bytes'])
                # Reject unscanned model and mismatched auxiliary weights in /estimate
                req_bad = Request(url, data=json.dumps({'session': 'sess-r52', 'config': dict(cfg_off, model=str(root / 'unscanned.gguf'))}).encode(),
                                  headers=hdrs)
                with urlopen(req_bad, timeout=5) as resp:
                    err_body = json.loads(resp.read())
                self.assertTrue(err_body.get('error'))
                wrong_vision = dict(cfg_off, vision=str(d1_p))
                req_wrong_vision = Request(url, data=json.dumps({'session': 'sess-r52', 'config': wrong_vision}).encode(),
                                           headers=hdrs)
                with urlopen(req_wrong_vision, timeout=5) as resp:
                    self.assertIn('视觉投影与模型目录不匹配', json.load(resp)['error'])
                stop_mock.assert_not_called()
                load_mock.assert_not_called()

if __name__=='__main__':
    unittest.main()

