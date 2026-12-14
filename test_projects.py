import unittest
from unittest.mock import patch
import io,json,tempfile
from pathlib import Path
import manager as m
import orbit_tools,projects,providers


class ProjectTests(unittest.TestCase):
    def setUp(self):
        root=tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root=Path(root.name)
        for obj,key,val in [(m,'DATA',self.root),(orbit_tools,'WORK',self.root)]:
            mock=patch.object(obj,key,val)
            mock.start()
            self.addCleanup(mock.stop)
        self.s=dict(history=[dict(role='user',content='blue'),dict(role='assistant',content='blue')],
                    memory='项目一',prefs={'sampling':{}})
        self.lib=projects.Library(self.s,m.read,m.save)

    def test_isolation(self):
        old=self.s['projectId']
        (self.root/'AGENTS.md').write_text('中文指令','utf8')
        self.lib.change(dict(op='createProject',name='P',folder=str(self.root)))
        self.assertEqual(self.s['history'],[])
        self.assertEqual(self.s['memory'],'')
        self.assertEqual(self.s['rules'],'')
        self.lib.change(dict(op='settings',folder=str(self.root),name='P',system='test',agents=True))
        self.assertEqual(self.s['rules'],'中文指令')
        orbit_tools.local_file('notes.txt','a\nb\nc')
        self.assertEqual(orbit_tools.local_file('notes.txt',start=2,lines=1).splitlines()[0],'b')
        self.lib.change(dict(op='project',id=old))
        self.assertEqual(self.s['memory'],'项目一')
        self.assertEqual(len(self.lib.search('BLUE')),1)
        # Project tree & cross-project open/new/search
        by_id={x['id']:x for x in self.s['projects']}
        self.assertTrue(by_id[old]['isDefault'])
        p_other=[pid for pid in by_id if pid!=old][0]
        self.assertFalse(by_id[p_other]['isDefault'])
        self.assertGreaterEqual(len(by_id[p_other]['sessions']),1)
        self.lib.change(dict(op='new',projectId=p_other))
        self.assertEqual(self.s['projectId'],p_other)
        new_sid=self.s['sessionId']
        self.lib.change(dict(op='open',projectId=old,id=by_id[old]['sessions'][0]['id']))
        self.assertEqual(self.s['projectId'],old)
        self.assertIn(new_sid,self.lib.p['sessions'] if self.s['projectId']==p_other else self.lib.db['projects'][p_other]['sessions'])

    def test_restart_branch_roll(self):
        old=self.s['sessionId']
        self.lib.change(dict(op='branch',turn=1))
        self.lib.sync('history.json',self.s['history']*2)
        self.lib.change(dict(op='rollback',turn=1))
        self.assertEqual(len(self.s['sessions']),3)
        self.assertTrue(any(r['archived'] and r['turns']==2 for r in self.s['sessions']))
        self.lib.change(dict(op='exclude',turn=0))
        projects.Library(self.s,m.read,m.save)
        self.assertEqual(self.s['exclude'],[0])
        self.lib.change(dict(op='open',id=old))
        self.assertEqual(self.s['exclude'],[])
        self.assertEqual(len(self.s['history']),2)
        self.lib.change(dict(op='rollback',turn=0))
        self.assertEqual(self.s['history'],[])
        self.assertTrue(any(r['archived'] and r['turns']==1 and '回滚前' in r['name'] for r in self.s['sessions']))

    def test_lifecycle(self):
        old=self.s['sessionId']
        self.lib.change(dict(op='rename',id=old,name='changed'))
        self.lib.change(dict(op='archive',id=old))
        self.assertNotEqual(self.s['sessionId'],old)
        self.lib.change(dict(op='open',id=old))
        self.assertEqual(self.s['sessionTitle'],'changed')
        self.lib.change(dict(op='import',item=dict(history=self.s['history'])))
        self.lib.change(dict(op='delete',id=old))
        self.assertNotIn(old,self.lib.p['sessions'])
        with self.assertRaises(ValueError):
            self.lib.change(dict(op='import',item=[{'role':'system','content':'invalid'},{}]))
        self.assertEqual(len(self.s['history']),2)

    def test_routes(self):
        self.lib.change(dict(op='preset',name='a',value=dict(config={'model':'local'})))
        self.lib.change(dict(op='routes',routes=dict(chat='a')))
        self.assertEqual(self.s['routes'],dict(chat='a'))
        self.lib.change(dict(op='deletePreset',name='a'))
        self.assertEqual(self.s['routes'],{})


class ProviderTests(unittest.TestCase):
    def test_provider_mapping(self):
        for kind in providers.KINDS:
            cfg=providers.normalize(dict(url='http://127.0.0.1:1234/v1/',engine=kind,ctx=2048,model='custom'))
            client=providers.Compatible(cfg)
            path,data=client.prepare('/v1/chat/completions',dict(model='local',cache_prompt=True))
            self.assertEqual((path,data),('/chat/completions',dict(model='custom')))
        for url in ['file:///test','http://example.org/v1','https://a:b@example.org/v1']:
            with self.assertRaises(ValueError):
                providers.normalize(dict(cfg,url=url))

    def test_probe_fallback(self):
        def response(path,payload,timeout):
            msg=dict(content='{"value":7}' if 'response_format' in payload else 'sorry')
            return io.BytesIO(json.dumps(dict(choices=[dict(message=msg)])).encode())
        self.assertEqual(providers.capability(response,lambda:None),'schema')

    def test_cache_isolation(self):
        adapter=providers.LlamaCpp('http://localhost','local','')
        self.assertTrue(adapter.prepare('/v1/chat/completions',{'stream':True})[1]['cache_prompt'])
        self.assertFalse(adapter.prepare('/v1/chat/completions',{'cache_prompt':False})[1]['cache_prompt'])

    def test_extended_sampling_and_thinking_params(self):
        defaults=providers.sampling({})
        self.assertEqual(defaults['topK'],40)
        self.assertEqual(defaults['minP'],0.05)
        self.assertEqual(defaults['repeatPenalty'],1.0)
        self.assertEqual(defaults['presencePenalty'],0.0)
        self.assertEqual(defaults['reasoningBudget'],0)
        self.assertEqual(defaults['reasoningEffort'],'')

        custom=providers.sampling(dict(temperature=0.7,topP=0.9,topK=60,minP=0.1,
                                       repeatPenalty=1.15,presencePenalty=0.5,
                                       maxOutput=0,reasoningBudget=2048,reasoningEffort='medium'))
        self.assertEqual(custom['maxOutput'],0)
        self.assertEqual(custom['reasoningBudget'],2048)
        self.assertEqual(custom['reasoningEffort'],'medium')

        for bad in [dict(topK=-1),dict(minP=1.5),dict(repeatPenalty=0.1),dict(presencePenalty=3.0),
                    dict(maxOutput=5),dict(reasoningBudget=-10),dict(reasoningEffort='extreme')]:
            with self.assertRaises(ValueError):
                providers.sampling(bad)

if __name__=='__main__':
    unittest.main()
