"""Tiered memory schema, migration, keyword retrieval, and injection trace."""
import json
import re
import secrets
import time

SCOPES = ('global', 'project', 'session')
SCOPE_LABELS = {'global': '全局', 'project': '项目', 'session': '会话'}
MAX_MEMORY_CHARS = 2000


def uid():
    return secrets.token_hex(10)


def normalize_scope(scope):
    if scope not in SCOPES:
        raise ValueError('记忆作用域仅支持 global、project 或 session')
    return scope


def clean_content(content):
    if not isinstance(content, str):
        raise ValueError('记忆内容必须为文本')
    text = content.strip()
    if not text:
        raise ValueError('记忆内容不能为空')
    if len(text) > MAX_MEMORY_CHARS:
        raise ValueError(f'单条记忆最多 {MAX_MEMORY_CHARS} 字符')
    return text


def make_item(scope, content, source='手动添加', updated=None, item_id=None):
    return {
        'id': item_id or uid(),
        'scope': normalize_scope(scope),
        'content': clean_content(content),
        'source': (source or '手动添加').strip()[:80],
        'updated': float(time.time() if updated is None else updated),
    }


def migrate_project_memory(project_dict):
    """Migrate legacy plain-text project['memory'] into tiered project['memories'] idempotently."""
    memories = project_dict.setdefault('memories', [])
    if project_dict.get('memory_migrated'):
        return False
    legacy = (project_dict.get('memory') or '').strip()
    changed = False
    if legacy:
        exists = any(
            isinstance(m, dict) and m.get('scope') == 'project' and m.get('content', '').strip() == legacy
            for m in memories
        )
        if not exists:
            memories.append(make_item('project', legacy, source='迁移自旧项目记忆'))
            changed = True
    project_dict['memory_migrated'] = True
    return changed or True


def join_project_memory(memories):
    return '\n'.join(m['content'] for m in memories if m.get('content'))


def tokenize(text):
    """Extract lowercase ASCII words and CJK unigrams/bigrams for bilingual keyword matching."""
    if not text:
        return set()
    lowered = text.casefold()
    tokens = set(re.findall(r'[a-z0-9_]+', lowered))
    for seq in re.findall(r'[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]+', lowered):
        if len(seq) == 1:
            tokens.add(seq)
        else:
            for i in range(len(seq)):
                tokens.add(seq[i])
                if i + 1 < len(seq):
                    tokens.add(seq[i:i + 2])
    return tokens


def score_memory(query_text, query_tokens, content):
    """Score relevance between a query and a memory entry in [0, 1+]."""
    if not query_tokens or not content:
        return 0.0
    mem_tokens = tokenize(content)
    if not mem_tokens:
        return 0.0
    overlap = query_tokens & mem_tokens
    if not overlap:
        return 0.0
    # Weight bigrams/words higher than single CJK characters
    weight = sum(2.0 if len(tok) >= 2 else 1.0 for tok in overlap)
    denom = sum(2.0 if len(tok) >= 2 else 1.0 for tok in query_tokens)
    score = weight / max(1.0, denom)
    q_norm = query_text.strip().casefold()
    c_norm = content.strip().casefold()
    if len(q_norm) >= 2 and (q_norm in c_norm or c_norm in q_norm):
        score += 0.5
    return round(score, 4)


def format_memory_line(item):
    label = SCOPE_LABELS.get(item.get('scope'), item.get('scope', ''))
    return f'[{label}] {item.get("content", "")}'


def select_memories(memories_by_scope, query, size_fn, budget, vector_scores=None, conflict_ids=None):
    """Select relevant memories within token budget and return (text, trace)."""
    all_items = []
    for scope in ('session', 'project', 'global'):
        for item in (memories_by_scope or {}).get(scope, []):
            if isinstance(item, dict) and item.get('content'):
                all_items.append(item)

    q_text = (query or '').strip()
    q_tokens = tokenize(q_text)
    vec_map = vector_scores or {}
    blocked_conflicts = set(conflict_ids or ())

    scored = []
    for item in all_items:
        kw = score_memory(q_text, q_tokens, item['content']) if q_tokens else 0.0
        vs = max(0.0, float(vec_map.get(item.get('id', ''), 0.0)))
        if vec_map:
            score = round(0.45 * min(1.0, kw) + 0.55 * vs, 4) if (kw > 0 or vs > 0.25) else 0.0
        else:
            score = kw
        # Session scope slightly preferred on tie over project, global
        scope_rank = {'session': 3, 'project': 2, 'global': 1}.get(item.get('scope'), 0)
        if score > 0:
            score = round(score + {'session': 0.15, 'project': 0.05, 'global': 0.0}.get(item.get('scope'), 0.0), 4)
        scored.append((score, scope_rank, float(item.get('updated') or 0.0), item, kw, vs))

    scored.sort(key=lambda row: (row[0], row[1], row[2]), reverse=True)

    selected = []
    selected_items = []
    omitted = []
    used = 0
    lines = []

    for score, _rank, _updated, item, kw, vs in scored:
        line = format_memory_line(item)
        tokens = size_fn(line) + 2
        entry = {
            'id': item.get('id', ''),
            'scope': item.get('scope', 'project'),
            'scopeLabel': SCOPE_LABELS.get(item.get('scope'), ''),
            'source': item.get('source', ''),
            'content': item.get('content', ''),
            'updated': item.get('updated', 0),
            'tokens': tokens,
            'score': score,
        }
        if not q_tokens:
            entry['reason'] = '输入为空，未触发检索'
            omitted.append(entry)
        elif item.get('id') in blocked_conflicts:
            entry['reason'] = '存在未解决冲突，暂不同时注入'
            omitted.append(entry)
        elif score <= 0:
            entry['reason'] = '与当前输入无关'
            omitted.append(entry)
        elif any(are_conflicting(item['content'], chosen['content']) for chosen in selected_items):
            entry['reason'] = '与更高优先级记忆冲突，未同时注入'
            omitted.append(entry)
        elif budget <= 0 or used + tokens > budget:
            entry['reason'] = f'超出记忆预算 ({used + tokens}/{max(0, budget)} tokens)'
            omitted.append(entry)
        else:
            used += tokens
            mode_tag = '混合检索' if vs > 0 else '关键词'
            entry['reason'] = f'命中{mode_tag} (相关度 {score:.2f})'
            selected.append(entry)
            selected_items.append(item)
            lines.append(line)

    trace = {
        'budget': max(0, budget),
        'used': used,
        'total': len(all_items),
        'selected': selected,
        'omitted': omitted,
    }
    return '\n'.join(lines), trace


SECRET_PATTERNS = [
    re.compile(r'-----BEGIN [A-Z ]*PRIVATE KEY-----', re.I),
    re.compile(r'\bsk-[A-Za-z0-9_-]{12,}\b'),
    re.compile(r'\bgh[pousr]_[A-Za-z0-9]{16,}\b'),
    re.compile(r'\bAKIA[0-9A-Z]{16}\b'),
    re.compile(r'\bAIza[0-9A-Za-z_-]{20,}\b'),
    re.compile(r'(?i)(?:api[_-]?key|secret|password|passwd|token|credential|密钥|密码|口令)\s*[:=]\s*\S{4,}'),
    re.compile(r'\bORBIT_API_[A-Z0-9_]+\s*=\s*\S+'),
]


def contains_secret(text):
    if not text:
        return False
    return any(p.search(text) for p in SECRET_PATTERNS)


def normalize_key(text):
    return re.sub(r'[\s\W_]+', '', (text or '').casefold())


_CONFLICT_PAIRS = [
    ('空格', 'tab'),
    ('中文', '英文'),
    ('sqlite', 'postgresql'),
    ('sqlite', 'mysql'),
    ('不要', '必须'),
    ('禁止', '允许'),
    ('开启', '关闭'),
    ('always', 'never'),
]


def are_conflicting(text_a, text_b):
    """Detect whether two memory statements likely express conflicting rules/preferences."""
    ka, kb = normalize_key(text_a), normalize_key(text_b)
    if not ka or not kb or ka == kb:
        return False
    a_low, b_low = text_a.casefold(), text_b.casefold()
    # Check opposing value pairs with shared topic tokens
    ta, tb = tokenize(text_a), tokenize(text_b)
    shared = {t for t in (ta & tb) if len(t) >= 2}
    for x, y in _CONFLICT_PAIRS:
        if ((x in a_low and y in b_low) or (y in a_low and x in b_low)) and shared:
            return True
    # Check same prefix/subject with different numeric or quoted values (e.g., "缩进 2 空格" vs "缩进 4 空格")
    nums_a = re.findall(r'\d+', a_low)
    nums_b = re.findall(r'\d+', b_low)
    if nums_a and nums_b and nums_a != nums_b and len(shared) >= max(2, min(len(ta), len(tb)) // 2):
        return True
    return False


def add_or_merge_memory(buckets, new_item, conflicts):
    """Insert or deduplicate in-scope, and record conflicts instead of silently overwriting."""
    scope = new_item['scope']
    bucket = buckets[scope]
    new_key = normalize_key(new_item['content'])
    for existing in bucket:
        if normalize_key(existing.get('content', '')) == new_key:
            existing['updated'] = max(float(existing.get('updated') or 0), float(new_item.get('updated') or time.time()))
            return {'status': 'merged', 'item': existing}
    # Check same-scope conflict
    for existing in bucket:
        if are_conflicting(existing.get('content', ''), new_item['content']):
            conflict = {
                'id': uid(),
                'scope': scope,
                'old': dict(existing),
                'new': dict(new_item),
            }
            conflicts.append(conflict)
            return {'status': 'conflict', 'conflict': conflict}
    # Session exception does NOT overwrite global/project; simply append
    bucket.append(new_item)
    return {'status': 'added', 'item': new_item}


_EXTRACT_TRIGGERS = re.compile(r'(以后都|默认使用|请始终|不要使用|必须|偏好|约定|决定使用|prefer|always|never|must)', re.I)


def extract_candidates(history, enabled=True, complete_fn=None, existing_items=None, rejected=None):
    """Extract preference/decision/constraint candidates from completed history, filtering secrets."""
    if not enabled or not history:
        return []
    existing_keys = {normalize_key(m.get('content', '')) for m in (existing_items or [])}
    rejected_keys = {normalize_key(x) for x in (rejected or [])}
    raw_candidates = []

    if complete_fn is not None:
        transcript = '\n'.join(f"{m['role']}: {m['content']}" for m in history[-6:])
        schema = {
            'type': 'object',
            'properties': {
                'candidates': {
                    'type': 'array',
                    'items': {
                        'type': 'object',
                        'properties': {
                            'scope': {'type': 'string', 'enum': ['global', 'project', 'session']},
                            'content': {'type': 'string'},
                            'quote': {'type': 'string'},
                        },
                        'required': ['scope', 'content', 'quote'],
                        'additionalProperties': False,
                    },
                }
            },
            'required': ['candidates'],
            'additionalProperties': False,
        }
        messages = [
            {'role': 'system', 'content': 'Extract durable user preferences, decisions, or constraints with exact source quote. Never include secrets, passwords, or API keys. Return JSON.'},
            {'role': 'user', 'content': transcript},
        ]
        try:
            data = json.loads(complete_fn(messages, schema=schema, limit=512))
            for c in data.get('candidates', []):
                raw_candidates.append((c.get('scope', 'project'), c.get('content', ''), c.get('quote', '')))
        except Exception:
            raw_candidates = []

    if not raw_candidates:
        for msg in history:
            if msg.get('role') != 'user':
                continue
            for line in re.split(r'[。\n;；]+', msg.get('content', '')):
                text = line.strip()
                if len(text) >= 4 and _EXTRACT_TRIGGERS.search(text):
                    scope = 'global' if any(k in text.lower() for k in ('所有项目', '全局', '以后都', 'always')) else 'project'
                    raw_candidates.append((scope, text, text))

    results = []
    seen = set()
    for scope, content, quote in raw_candidates:
        if scope not in SCOPES:
            scope = 'project'
        text = (content or '').strip()
        if not text or len(text) > MAX_MEMORY_CHARS:
            continue
        if contains_secret(text) or contains_secret(quote):
            continue
        key = normalize_key(text)
        if not key or key in existing_keys or key in rejected_keys or key in seen:
            continue
        seen.add(key)
        results.append({
            'id': uid(),
            'scope': scope,
            'content': text,
            'quote': (quote or text).strip()[:300],
            'source': '对话提取',
            'updated': time.time(),
        })
    return results
