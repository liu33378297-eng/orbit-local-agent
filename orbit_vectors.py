"""Local vector index, OpenAI-compatible embedding client, and hybrid retrieval."""
import hashlib
import json
import math
from pathlib import Path
from urllib.request import Request, urlopen
import os


def content_hash(text):
    return hashlib.sha256((text or '').encode('utf8')).hexdigest()[:16]


def cosine_similarity(a, b):
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na <= 0 or nb <= 0:
        return 0.0
    return dot / (na * nb)


class EmbeddingClient:
    """Independent local embedding client that never alters chat/agent routing."""

    def __init__(self, config=None):
        cfg = config or {}
        self.enabled = bool(cfg.get('enabled', False))
        self.url = (cfg.get('url') or 'http://127.0.0.1:1234/v1').rstrip('/')
        self.model = (cfg.get('model') or 'nomic-embed-text-v1.5').strip()
        self.key_env = (cfg.get('keyEnv') or '').strip()
        self.dimensions = int(cfg.get('dimensions') or 0)

    def embed(self, texts, timeout=10):
        if isinstance(texts, str):
            texts = [texts]
        if not self.enabled or not self.url or not self.model:
            raise RuntimeError('本地向量模型未启用')
        endpoint = self.url if self.url.endswith('/embeddings') else f'{self.url}/embeddings'
        headers = {'Content-Type': 'application/json'}
        if self.key_env and self.key_env.startswith('ORBIT_API_'):
            token = os.environ.get(self.key_env, '')
            if token:
                headers['Authorization'] = f'Bearer {token}'
        body = json.dumps({'model': self.model, 'input': texts}, ensure_ascii=False).encode('utf8')
        req = Request(endpoint, data=body, headers=headers, method='POST')
        with urlopen(req, timeout=timeout) as resp:
            payload = json.load(resp)
        rows = sorted(payload.get('data', []), key=lambda x: x.get('index', 0))
        vectors = [row.get('embedding') for row in rows]
        if len(vectors) != len(texts) or any(not isinstance(v, list) or not v for v in vectors):
            raise ValueError('Embedding 返回向量无效')
        dims = len(vectors[0])
        if any(len(v) != dims for v in vectors):
            raise ValueError('Embedding 返回向量维度不一致')
        self.dimensions = dims
        return vectors


class VectorIndex:
    """Persistent local vector store with permission-first filtering."""

    def __init__(self, path):
        self.path = Path(path)
        self.data = {'model': '', 'dimensions': 0, 'items': {}}
        self.load()

    def load(self):
        try:
            raw = json.loads(self.path.read_text('utf8'))
            if isinstance(raw, dict) and isinstance(raw.get('items'), dict):
                self.data = {
                    'model': str(raw.get('model') or ''),
                    'dimensions': int(raw.get('dimensions') or 0),
                    'items': raw['items'],
                }
        except (OSError, ValueError):
            self.data = {'model': '', 'dimensions': 0, 'items': {}}

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix('.tmp')
        tmp.write_text(json.dumps(self.data, ensure_ascii=False), 'utf8')
        tmp.replace(self.path)

    def upsert(self, item, project_id, session_id, embed_fn, model_id):
        mid = item['id']
        h = content_hash(item['content'])
        existing = self.data['items'].get(mid)
        if (
            existing
            and existing.get('hash') == h
            and self.data.get('model') == model_id
            and existing.get('scope') == item['scope']
            and existing.get('projectId') == ('' if item['scope'] == 'global' else project_id)
            and existing.get('sessionId') == (session_id if item['scope'] == 'session' else '')
            and isinstance(existing.get('vector'), list)
            and len(existing['vector']) == self.data.get('dimensions')
        ):
            return False
        vec = embed_fn([item['content']])[0]
        dims = len(vec)
        if self.data['dimensions'] and (self.data['dimensions'] != dims or self.data['model'] != model_id):
            # Dimension or model changed: caller should rebuild, reset store cleanly
            self.data['items'] = {}
        self.data['model'] = model_id
        self.data['dimensions'] = dims
        self.data['items'][mid] = {
            'scope': item['scope'],
            'projectId': '' if item['scope'] == 'global' else project_id,
            'sessionId': session_id if item['scope'] == 'session' else '',
            'hash': h,
            'vector': vec,
        }
        self.save()
        return True

    def delete(self, mem_id):
        if mem_id in self.data['items']:
            del self.data['items'][mem_id]
            self.save()
            return True
        return False

    def rebuild(self, records, embed_fn, model_id):
        """Rebuild entire vector index from [(item, project_id, session_id), ...]."""
        self.data = {'model': model_id, 'dimensions': 0, 'items': {}}
        if not records:
            self.save()
            return 0
        texts = [item['content'] for item, _pid, _sid in records]
        vectors = embed_fn(texts)
        dims = len(vectors[0]) if vectors else 0
        self.data['dimensions'] = dims
        for (item, pid, sid), vec in zip(records, vectors):
            self.data['items'][item['id']] = {
                'scope': item['scope'],
                'projectId': '' if item['scope'] == 'global' else pid,
                'sessionId': sid if item['scope'] == 'session' else '',
                'hash': content_hash(item['content']),
                'vector': vec,
            }
        self.save()
        return len(records)

    def search(self, query_vec, project_id, session_id, top_k=20, model_id=None):
        """Filter by model identity and project/session permission FIRST, then rank by cosine similarity."""
        if model_id and self.data.get('model') and self.data['model'] != model_id:
            return {}
        if not query_vec or len(query_vec) != self.data.get('dimensions'):
            return {}
        scores = {}
        for mid, entry in self.data['items'].items():
            sc = entry.get('scope')
            if sc == 'global':
                allowed = True
            elif sc == 'project':
                allowed = entry.get('projectId') == project_id
            elif sc == 'session':
                allowed = entry.get('projectId') == project_id and entry.get('sessionId') == session_id
            else:
                allowed = False
            if not allowed:
                continue
            sim = cosine_similarity(query_vec, entry.get('vector'))
            if sim > 0:
                scores[mid] = round(sim, 4)
        if top_k and len(scores) > top_k:
            top = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)[:top_k]
            return dict(top)
        return scores
