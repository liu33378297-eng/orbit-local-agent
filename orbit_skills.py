"""Local SKILL.md scanner, parser, and on-demand skill selector."""
import hashlib
from pathlib import Path
import re
import orbit_memory

MAX_SKILL_BODY = 8000


def _skill_id(scope, path_str):
    return hashlib.sha1(f'{scope}:{path_str}'.encode('utf8')).hexdigest()[:12]


def parse_skill_file(path):
    """Parse SKILL.md frontmatter without executing any scripts."""
    p = Path(path)
    try:
        raw = p.read_text('utf-8-sig')
    except OSError as exc:
        return None, f'无法读取文件: {exc}'
    if not raw.strip():
        return None, '文件为空'
    m = re.match(r'^---\s*\r?\n(.*?)\r?\n---\s*(?:\r?\n|$)(.*)$', raw, re.S)
    if not m:
        return None, '缺少 YAML frontmatter (---)'
    fm, body = m.group(1), m.group(2).strip()
    meta = {}
    for line in fm.splitlines():
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        if ':' in line:
            k, v = line.split(':', 1)
            meta[k.strip().lower()] = v.strip().strip('"').strip("'")
    name = meta.get('name', '').strip()
    desc = meta.get('description', '').strip()
    if not name:
        return None, '缺少 name 字段'
    if not desc:
        return None, '缺少 description 字段'
    return {'name': name, 'description': desc, 'body': body[:MAX_SKILL_BODY]}, None


def scan_skills(global_dirs=None, project_dirs=None, disabled_ids=None):
    """Scan global and project skill directories for SKILL.md files."""
    disabled = set(disabled_ids or ())
    found = {}
    invalid = []

    def _scan_dir(dir_path, scope):
        if not dir_path:
            return
        root = Path(str(dir_path).strip().strip('"')).expanduser()
        if not root.is_dir():
            invalid.append({'path': str(root), 'scope': scope, 'reason': '目录不存在'})
            return
        candidates = sorted(root.rglob('SKILL.md'))[:200]
        for file_path in candidates:
            parsed, err = parse_skill_file(file_path)
            if err:
                invalid.append({'path': str(file_path), 'scope': scope, 'reason': err})
                continue
            name = parsed['name']
            sid = _skill_id(scope, str(file_path.resolve()))
            entry = {
                'id': sid,
                'name': name,
                'description': parsed['description'],
                'path': str(file_path.resolve()),
                'scope': scope,
                'enabled': sid not in disabled,
            }
            if name in found:
                prev = found[name]
                if prev['scope'] == 'global' and scope == 'project':
                    invalid.append({'path': prev['path'], 'scope': prev['scope'], 'reason': f'重名技能 "{name}"，已被项目技能覆盖'})
                    found[name] = entry
                else:
                    invalid.append({'path': entry['path'], 'scope': scope, 'reason': f'重名技能 "{name}"，已忽略重复项'})
            else:
                found[name] = entry

    for d in (global_dirs or []):
        _scan_dir(d, 'global')
    for d in (project_dirs or []):
        _scan_dir(d, 'project')

    return {'skills': list(found.values()), 'invalid': invalid}


def load_skill_body(skill):
    """Read skill body on demand from disk."""
    parsed, err = parse_skill_file(skill['path'])
    if err or not parsed:
        return ''
    return parsed['body']


def select_skills(skills, query, manual_ids=None, max_skills=2):
    """Select enabled skills (manual first, else keyword match) and load body on demand."""
    enabled_skills = [sk for sk in (skills or []) if sk.get('enabled', True)]
    by_id = {sk['id']: sk for sk in enabled_skills}
    manual = [by_id[sid] for sid in (manual_ids or []) if sid in by_id]

    selected = []
    if manual:
        for sk in manual[:max_skills]:
            body = load_skill_body(sk)
            if body:
                selected.append({
                    'id': sk['id'],
                    'name': sk['name'],
                    'scope': sk['scope'],
                    'path': sk['path'],
                    'reason': '手动指定',
                    'body': body,
                })
    else:
        q_text = (query or '').strip()
        q_tokens = orbit_memory.tokenize(q_text)
        if q_tokens:
            scored = []
            for sk in enabled_skills:
                target = f"{sk.get('name', '')} {sk.get('description', '')}"
                score = orbit_memory.score_memory(q_text, q_tokens, target)
                if score >= 0.15:
                    scored.append((score, sk))
            scored.sort(key=lambda r: r[0], reverse=True)
            for score, sk in scored[:max_skills]:
                body = load_skill_body(sk)
                if body:
                    selected.append({
                        'id': sk['id'],
                        'name': sk['name'],
                        'scope': sk['scope'],
                        'path': sk['path'],
                        'reason': f'自动匹配任务 (相关度 {score:.2f})',
                        'body': body,
                    })

    text = '\n\n'.join(f"### 技能: {s['name']}\n{s['body']}" for s in selected)
    trace = [{'id': s['id'], 'name': s['name'], 'scope': s['scope'], 'reason': s['reason']} for s in selected]
    return text, trace
