import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import manager as m
import orbit_context
import orbit_memory
import orbit_tools
import orbit_vectors
import projects


class FakeContext(orbit_context.Context):
    def __init__(self, state):
        self.s = state

    def check(self):
        return None

    def size(self, text):
        return orbit_context.estimate(text)


class MemoryTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        for obj, key, val in [(m, 'DATA', self.root), (orbit_tools, 'WORK', self.root)]:
            p = patch.object(obj, key, val)
            p.start()
            self.addCleanup(p.stop)
        self.s = dict(
            history=[
                dict(role='user', content='你好，帮我配置数据库'),
                dict(role='assistant', content='好的，请问使用什么数据库？'),
            ],
            memory='旧项目记忆：默认使用 UTF-8 编码',
            prefs={'sampling': {}},
            active={'ctx': 4096, 'external': True, 'model': 'test-model'},
        )
        self.lib = projects.Library(self.s, m.read, m.save)

    def test_4_6_01_tiered_isolation_and_idempotent_migration(self):
        # Migration created exactly 1 project memory with scope/source/updated
        self.assertEqual(len(self.s['memories']['project']), 1)
        migrated = self.s['memories']['project'][0]
        self.assertEqual(migrated['scope'], 'project')
        self.assertEqual(migrated['content'], '旧项目记忆：默认使用 UTF-8 编码')
        self.assertTrue(migrated['source'])
        self.assertIsInstance(migrated['updated'], float)

        # Repeated migration must not create duplicates
        self.assertFalse(self.lib.migrate_memories())
        projects.Library(self.s, m.read, m.save)
        self.assertEqual(len(self.s['memories']['project']), 1)

        # Two projects, two sessions each
        p1_id = self.s['projectId']
        p1_s1 = self.s['sessionId']
        self.lib.change(dict(op='new'))
        p1_s2 = self.s['sessionId']

        self.lib.change(dict(op='addMemory', scope='global', content='全局记忆：回答保持简洁', source='全局设置'))
        self.lib.change(dict(op='addMemory', scope='session', content='P1S2 会话记忆：调试登录接口', source='手动添加'))

        self.lib.change(dict(op='open', id=p1_s1))
        self.lib.change(dict(op='addMemory', scope='session', content='P1S1 会话记忆：只看 SQLite', source='手动添加'))

        self.lib.change(dict(op='createProject', name='项目二', folder=str(self.root)))
        p2_id = self.s['projectId']
        p2_s1 = self.s['sessionId']
        self.lib.change(dict(op='new'))
        p2_s2 = self.s['sessionId']
        self.lib.change(dict(op='addMemory', scope='project', content='项目二记忆：使用 PostgreSQL', source='手动添加'))

        # Verify visibility in P2S2: only global + P2 project, no P1 or P1S1/P1S2
        self.assertEqual([x['content'] for x in self.s['memories']['global']], ['全局记忆：回答保持简洁'])
        self.assertEqual([x['content'] for x in self.s['memories']['project']], ['项目二记忆：使用 PostgreSQL'])
        self.assertEqual(self.s['memories']['session'], [])

        # Restart and verify all scopes intact
        restarted = projects.Library(self.s, m.read, m.save)
        self.assertEqual(self.s['projectId'], p2_id)
        self.assertEqual(self.s['sessionId'], p2_s2)
        self.assertEqual([x['content'] for x in self.s['memories']['global']], ['全局记忆：回答保持简洁'])

        restarted.change(dict(op='project', id=p1_id))
        restarted.change(dict(op='open', id=p1_s1))
        self.assertEqual([x['content'] for x in self.s['memories']['session']], ['P1S1 会话记忆：只看 SQLite'])
        restarted.change(dict(op='open', id=p1_s2))
        self.assertEqual([x['content'] for x in self.s['memories']['session']], ['P1S2 会话记忆：调试登录接口'])
        restarted.change(dict(op='project', id=p2_id))
        restarted.change(dict(op='open', id=p2_s1))
        self.assertEqual([x['content'] for x in self.s['memories']['global']], ['全局记忆：回答保持简洁'])

    def test_4_6_02_manage_edit_search_delete_without_touching_history(self):
        orig_history = list(self.s['history'])
        self.lib.change(dict(op='addMemory', scope='global', content='全局偏好：使用 Python 3.11', source='手动添加'))
        self.lib.change(dict(op='addMemory', scope='session', content='当前任务：检查索引性能', source='手动添加'))

        # Search by keyword and scope
        found = self.lib.search_memories('Python', scope='global')
        self.assertEqual(len(found), 1)
        gid = found[0]['id']

        # Edit single memory
        self.lib.change(dict(op='editMemory', scope='global', id=gid, content='全局偏好：使用 Python 3.12'))
        self.assertEqual(self.lib.search_memories('3.12')[0]['content'], '全局偏好：使用 Python 3.12')

        # Delete single memory
        sid = self.s['memories']['session'][0]['id']
        self.lib.change(dict(op='deleteMemory', scope='session', id=sid))
        self.assertEqual(self.s['memories']['session'], [])

        # Switch session & restart -> consistent, history untouched
        old_sid = self.s['sessionId']
        self.lib.change(dict(op='new'))
        self.lib.change(dict(op='open', id=old_sid))
        projects.Library(self.s, m.read, m.save)
        self.assertEqual(self.s['memories']['session'], [])
        self.assertEqual(self.lib.search_memories('3.12')[0]['content'], '全局偏好：使用 Python 3.12')
        self.assertEqual(self.s['history'], orig_history)

    def test_4_6_03_retrieval_trace_budget_and_review_isolation(self):
        # Clear migrated item to test clean controlled set
        old_id = self.s['memories']['project'][0]['id']
        self.lib.change(dict(op='deleteMemory', scope='project', id=old_id))

        self.lib.change(dict(op='addMemory', scope='global', content='GLOBAL_SENTINEL 数据库连接池上限为 20', source='全局规则'))
        self.lib.change(dict(op='addMemory', scope='project', content='PROJECT_SENTINEL 本项目主数据库是 SQLite', source='项目约定'))
        self.lib.change(dict(op='addMemory', scope='session', content='SESSION_SENTINEL 今天天气不错适合散步', source='闲聊'))

        ctx = FakeContext(self.s)
        messages = ctx.context('请检查数据库 SQLite 连接池配置', preview=True)
        system_msg = messages[0]['content']
        trace = self.s['memoryTrace']

        # Relevant memories injected, irrelevant omitted
        selected_contents = [x['content'] for x in trace['selected']]
        omitted = trace['omitted']
        self.assertIn('PROJECT_SENTINEL 本项目主数据库是 SQLite', selected_contents)
        self.assertIn('GLOBAL_SENTINEL 数据库连接池上限为 20', selected_contents)
        self.assertNotIn('SESSION_SENTINEL 今天天气不错适合散步', selected_contents)
        self.assertEqual(len(omitted), 1)
        self.assertEqual(omitted[0]['reason'], '与当前输入无关')

        # Item-by-item check against actual system message and contextView
        for item in trace['selected']:
            self.assertIn(item['content'], system_msg)
            self.assertIn(item['content'], self.s['contextView'][0]['content'])
        for item in omitted:
            self.assertNotIn(item['content'], system_msg)

        # Budget overflow test: tight ctx=512 -> reserve=256 -> budget=96 -> small memory budget
        self.s['active']['ctx'] = 512
        # Add another long relevant memory to force budget omission
        self.lib.change(dict(
            op='addMemory',
            scope='project',
            content='数据库 SQLite 索引与连接池超长说明 ' + ('详细参数' * 40),
            source='文档',
        ))
        ctx.context('请检查数据库 SQLite 连接池', reserve=256, preview=True)
        overflow_trace = self.s['memoryTrace']
        self.assertTrue(any('超出记忆预算' in x['reason'] for x in overflow_trace['omitted']))

        # Review & Explain isolation: none of the three memory tiers may appear
        captured = []

        def fake_complete(msgs, schema=None, limit=512):
            captured.append(msgs)
            if schema and 'verdict' in schema.get('properties', {}):
                return json.dumps({'verdict': 'ALLOW', 'reason': 'read-only'})
            return json.dumps({'effect': '查看目录', 'risk': '无风险'})

        orbit_tools.review('Get-Location', 'review', fake_complete)
        orbit_tools.review('Get-Location', 'explain', fake_complete)
        self.assertEqual(len(captured), 2)
        for msgs in captured:
            joined = json.dumps(msgs, ensure_ascii=False)
            self.assertNotIn('GLOBAL_SENTINEL', joined)
            self.assertNotIn('PROJECT_SENTINEL', joined)
            self.assertNotIn('SESSION_SENTINEL', joined)

    def test_4_6_04_extract_switch_accept_reject_and_secret_filter(self):
        # Populate history with preferences, constraints, and secrets
        self.lib.sync('history.json', [
            dict(role='user', content='以后都默认使用 pytest 运行测试。\n不要使用全局变量。\n我的密钥是 sk-1234567890abcdef123456，password=supersecret123'),
            dict(role='assistant', content='好的，已了解。'),
        ])
        # Disabled by default -> no candidates extracted
        self.assertFalse(self.s['memoryExtract'])
        self.lib.change(dict(op='extractMemories'))
        self.assertEqual(self.s['memoryCandidates'], [])

        # Enable and extract
        self.lib.change(dict(op='toggleMemoryExtract', enabled=True))
        self.lib.change(dict(op='extractMemories'))
        cands = self.s['memoryCandidates']
        self.assertEqual(len(cands), 2)
        joined = json.dumps(cands, ensure_ascii=False)
        self.assertNotIn('sk-1234567890abcdef123456', joined)
        self.assertNotIn('supersecret123', joined)

        # Accept first (with edit), reject second
        self.lib.change(dict(op='resolveCandidate', id=cands[0]['id'], action='accept', content='默认使用 pytest 运行测试'))
        self.lib.change(dict(op='resolveCandidate', id=cands[1]['id'], action='reject'))
        self.assertEqual(self.s['memoryCandidates'], [])

        # Re-extract does not re-add rejected item
        self.lib.change(dict(op='extractMemories'))
        self.assertEqual(self.s['memoryCandidates'], [])

        # Rejected item does not enter retrieval
        ctx = FakeContext(self.s)
        ctx.context('全局变量与 pytest 测试', preview=True)
        selected = [x['content'] for x in self.s['memoryTrace']['selected']]
        self.assertIn('默认使用 pytest 运行测试', selected)
        self.assertFalse(any('全局变量' in x for x in selected))

    def test_4_6_05_dedup_and_conflict_handling(self):
        # Same preference added 3 times -> only 1 kept
        for _ in range(3):
            self.lib.change(dict(op='addMemory', scope='global', content='代码缩进默认使用空格', source='用户'))
        self.assertEqual(len(self.s['memories']['global']), 1)

        # Conflicting preference in same scope -> recorded in memoryConflicts, not injected simultaneously
        self.lib.change(dict(op='addMemory', scope='global', content='代码缩进默认使用 Tab', source='新对话'))
        self.assertEqual(len(self.s['memoryConflicts']), 1)
        ctx = FakeContext(self.s)
        ctx.context('请格式化代码缩进', preview=True)
        self.assertFalse(any('缩进' in x['content'] for x in self.s['memoryTrace']['selected']))
        self.assertTrue(any('冲突' in x['reason'] for x in self.s['memoryTrace']['omitted']))

        # Resolve by scoping new value to session -> global stays intact, session exception wins without dual injection
        cid = self.s['memoryConflicts'][0]['id']
        self.lib.change(dict(op='resolveConflict', id=cid, resolution='scope', scope='session'))
        self.assertEqual(self.s['memoryConflicts'], [])
        self.assertEqual(self.s['memories']['global'][0]['content'], '代码缩进默认使用空格')
        self.assertEqual(self.s['memories']['session'][0]['content'], '代码缩进默认使用 Tab')

        ctx.context('请格式化代码缩进', preview=True)
        selected = [x['content'] for x in self.s['memoryTrace']['selected']]
        self.assertIn('代码缩进默认使用 Tab', selected)
        self.assertNotIn('代码缩进默认使用空格', selected)

    def test_4_6_06_embedding_zh_en_route_isolation_and_fallback(self):
        self.lib.change(dict(op='preset', name='chat_p', value=dict(config={'model': 'local'})))
        self.lib.change(dict(op='routes', routes=dict(chat='chat_p')))
        self.lib.change(dict(op='setEmbedding', enabled=True, url='http://127.0.0.1:1234/v1', model='nomic-embed-text-v1.5'))
        # Switching embedding model does not alter chat routes
        self.assertEqual(self.s['routes'], dict(chat='chat_p'))

        class FakeResp:
            def __init__(self, n):
                self.n = n
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def read(self):
                data = [{'index': i, 'embedding': [0.1 * (i + 1)] * 4} for i in range(self.n)]
                return json.dumps({'data': data}).encode('utf8')

        with patch('orbit_vectors.urlopen', return_value=FakeResp(2)):
            client = orbit_vectors.EmbeddingClient(self.s['embedding'])
            vecs = client.embed(['中文测试', 'english test'])
            self.assertEqual(len(vecs), 2)
            self.assertEqual(len(vecs[0]), 4)

        # Fallback to keyword retrieval when embedding service is unavailable
        self.lib.change(dict(op='addMemory', scope='project', content='使用 SQLite 存储本地数据', source='手动添加'))
        ctx = FakeContext(self.s)
        ctx.vector_scores = lambda q: None
        ctx.context('SQLite 本地数据', preview=True)
        self.assertTrue(any('SQLite' in x['content'] for x in self.s['memoryTrace']['selected']))

    def test_4_6_07_vector_index_isolation_delete_rebuild_and_restart(self):
        vpath = self.root / 'memory_vectors.json'
        idx = orbit_vectors.VectorIndex(vpath)

        # Deterministic fake embedder mapping semantic topics
        def fake_embed(texts):
            out = []
            for t in texts:
                if any(k in t for k in ('数据库', '持久化', '存储引擎', 'SQLite')):
                    out.append([1.0, 0.0, 0.0])
                elif '天气' in t:
                    out.append([0.0, 1.0, 0.0])
                else:
                    out.append([0.0, 0.0, 1.0])
            return out

        p1 = self.s['projectId']
        s1 = self.s['sessionId']
        self.lib.change(dict(op='addMemory', scope='project', content='本项目采用 SQLite 作为存储引擎', source='架构'))
        m1 = self.s['memories']['project'][-1]
        idx.upsert(m1, p1, s1, fake_embed, 'nomic-embed-text-v1.5')

        # Create project 2 and verify cross-project hits = 0
        self.lib.change(dict(op='createProject', name='P2', folder=str(self.root)))
        p2 = self.s['projectId']
        s2 = self.s['sessionId']
        q_vec = fake_embed(['持久化数据用什么'])[0]
        self.assertEqual(idx.search(q_vec, p2, s2), {})

        # Back to P1: synonymous paraphrase recalls m1!
        self.lib.change(dict(op='project', id=p1))
        scores = idx.search(q_vec, p1, s1)
        self.assertIn(m1['id'], scores)
        self.assertGreater(scores[m1['id']], 0.9)

        # Hybrid retrieval in Context.context recalls m1 even with zero keyword overlap
        self.lib.change(dict(op='setEmbedding', enabled=True, model='nomic-embed-text-v1.5'))
        ctx = FakeContext(self.s)
        ctx.vector_scores = lambda q: idx.search(fake_embed([q])[0], self.s['projectId'], self.s['sessionId'])
        ctx.context('持久化选型', preview=True)
        self.assertTrue(any(x['id'] == m1['id'] for x in self.s['memoryTrace']['selected']))

        # Restart VectorIndex from disk -> no rebuild needed, m1 still present
        idx2 = orbit_vectors.VectorIndex(vpath)
        self.assertIn(m1['id'], idx2.search(q_vec, p1, s1))

        # Rebuild after dimension change (3 -> 4)
        def fake_embed_4d(texts):
            return [v + [0.5] for v in fake_embed(texts)]

        idx2.rebuild([(m1, p1, s1)], fake_embed_4d, 'new-embed-v2')
        self.assertEqual(idx2.data['dimensions'], 4)
        self.assertIn(m1['id'], idx2.search(fake_embed_4d(['持久化'])[0], p1, s1))

        # Delete -> no longer recalled
        idx2.delete(m1['id'])
        self.assertEqual(idx2.search(fake_embed_4d(['持久化'])[0], p1, s1), {})

    def test_cross_project_candidate_conflict_isolation_and_auto_commit_extract(self):
        # Enable auto-extract and commit via Agent.commit -> auto extracts into Project A only
        self.lib.change(dict(op='toggleMemoryExtract', enabled=True))
        agent = __import__('orbit_agent').Agent(self.s, __import__('threading').RLock(), lambda: None, None, m.read, self.lib.sync)
        agent.commit('本项目默认使用 pytest 运行测试。', '好的。')
        self.assertEqual(len(self.s['memoryCandidates']), 1)
        cand_id = self.s['memoryCandidates'][0]['id']

        # Create conflict in Project A
        self.lib.change(dict(op='addMemory', scope='project', content='测试默认使用 SQLite', source='手动'))
        self.lib.change(dict(op='addMemory', scope='project', content='测试默认使用 PostgreSQL', source='手动'))
        self.assertEqual(len(self.s['memoryConflicts']), 1)
        conf_id = self.s['memoryConflicts'][0]['id']

        # Switch to Project B -> A's candidates & conflicts must NOT be visible or resolvable
        p1 = self.s['projectId']
        self.lib.change(dict(op='createProject', name='B', folder=str(self.root)))
        self.assertEqual(self.s['memoryCandidates'], [])
        self.assertEqual(self.s['memoryConflicts'], [])
        with self.assertRaises(ValueError):
            self.lib.change(dict(op='resolveCandidate', id=cand_id, action='accept'))
        with self.assertRaises(ValueError):
            self.lib.change(dict(op='resolveConflict', id=conf_id, resolution='keep'))

        # Switch back to A -> still intact
        self.lib.change(dict(op='project', id=p1))
        self.assertEqual(len(self.s['memoryCandidates']), 1)
        self.assertEqual(len(self.s['memoryConflicts']), 1)

    def test_vector_index_rejects_same_dim_different_model(self):
        vpath = self.root / 'vec_model_check.json'
        idx = orbit_vectors.VectorIndex(vpath)
        item = orbit_memory.make_item('global', '使用 pytest', source='test')
        idx.upsert(item, '', '', lambda texts: [[1.0, 0.0, 0.0]], 'model-a')
        self.assertIn(item['id'], idx.search([1.0, 0.0, 0.0], '', '', model_id='model-a'))
        # Same dimension (3), different model -> must return {}
        self.assertEqual(idx.search([1.0, 0.0, 0.0], '', '', model_id='model-b'), {})

    def test_unowned_legacy_migration_staged_and_idempotent(self):
        p_a = self.s['projectId']
        self.lib.change(dict(op='createProject', name='B', folder=str(self.root)))
        p_b = self.s['projectId']

        # Inject legacy top-level pools directly into library.json with B as current
        raw = m.read('library.json', {})
        raw['memoryCandidates'] = [
            {'id': 'cand_a', 'scope': 'project', 'content': 'A专属候选', 'quote': 'A', 'source': '对话提取', 'updated': 1.0, 'projectId': p_a},
            {'id': 'cand_unowned', 'scope': 'project', 'content': '无来源旧候选', 'quote': 'U', 'source': '对话提取', 'updated': 1.0},
            {'id': 'cand_ghost', 'scope': 'project', 'content': '未知项目候选', 'quote': 'G', 'source': '对话提取', 'updated': 1.0, 'projectId': 'missing_pid'},
        ]
        raw['memoryConflicts'] = [
            {'id': 'conf_unowned', 'scope': 'project', 'old': {'id': 'o1', 'scope': 'project', 'content': '旧值'}, 'new': {'id': 'n1', 'scope': 'project', 'content': '新值'}},
        ]
        m.save('library.json', raw)

        # Restart / migrate once (current is B)
        lib1 = projects.Library(self.s, m.read, m.save)
        self.assertEqual(self.s['projectId'], p_b)
        self.assertEqual(self.s['memoryCandidates'], [])
        self.assertEqual(self.s['memoryConflicts'], [])
        self.assertEqual(self.s['unassignedCounts'], {'candidates': 2, 'conflicts': 1})

        # Unowned records must NOT appear in A either, only cand_a in A
        lib1.change(dict(op='project', id=p_a))
        self.assertEqual([c['id'] for c in self.s['memoryCandidates']], ['cand_a'])
        self.assertEqual(self.s['memoryConflicts'], [])

        # Unowned records must NOT be injected into Context
        ctx = FakeContext(self.s)
        msgs = ctx.context('无来源旧候选 未知项目候选', preview=True)
        self.assertNotIn('无来源旧候选', msgs[0]['content'])
        self.assertNotIn('未知项目候选', msgs[0]['content'])

        # Repeated migration / restart does not duplicate or assign unowned entries
        lib2 = projects.Library(self.s, m.read, m.save)
        self.assertEqual(len(lib2.db['unassignedCandidates']), 2)
        self.assertEqual(len(lib2.db['unassignedConflicts']), 1)
        self.assertEqual([c['id'] for c in lib2.db['projects'][p_a]['memoryCandidates']], ['cand_a'])
        self.assertEqual(lib2.db['projects'][p_b]['memoryCandidates'], [])

        # Explicit confirmation claims into current project (A)
        lib2.change(dict(op='claimUnassignedCandidate', id='cand_unowned'))
        self.assertEqual(len(lib2.db['unassignedCandidates']), 1)
        self.assertEqual([c['id'] for c in self.s['memoryCandidates']], ['cand_a', 'cand_unowned'])
        lib2.change(dict(op='project', id=p_b))
        self.assertEqual(self.s['memoryCandidates'], [])


if __name__ == '__main__':
    unittest.main()
