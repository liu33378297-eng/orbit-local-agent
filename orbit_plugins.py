"""Isolated custom Python tool plugin loader, schema validator, and subprocess runner."""
import json
from pathlib import Path
import queue
import re
import subprocess
import sys
import threading
import time

NAME_RE = re.compile(r'^[a-zA-Z][a-zA-Z0-9_-]{0,39}$')


def validate_manifest(manifest, plugin_dir):
    if not isinstance(manifest, dict):
        raise ValueError('插件清单必须是 JSON 对象')
    name = str(manifest.get('name', '')).strip()
    if not NAME_RE.match(name):
        raise ValueError('插件名称无效（仅允许字母开头、字母/数字/_/-，最多 40 字符）')
    desc = str(manifest.get('description', '')).strip()
    if not desc:
        raise ValueError('插件清单缺少 description')
    entry_rel = str(manifest.get('entry', '')).strip()
    if not entry_rel:
        raise ValueError('插件清单缺少 entry')
    root = Path(plugin_dir).resolve()
    entry_path = (root / entry_rel).resolve()
    if not entry_path.is_relative_to(root) or entry_path == root or entry_path.suffix.lower() != '.py' or not entry_path.is_file():
        raise ValueError('插件入口必须是插件目录内的 .py 文件')
    params = manifest.get('parameters')
    if not isinstance(params, dict) or params.get('type') != 'object' or not isinstance(params.get('properties'), dict):
        raise ValueError('插件 parameters 必须是 type=object 的 JSON Schema')
    timeout = manifest.get('timeout', 15)
    if type(timeout) not in (int, float) or not (1 <= timeout <= 120):
        raise ValueError('插件 timeout 必须在 1–120 秒之间')
    return {
        'name': name,
        'description': desc[:200],
        'entry': str(entry_path),
        'dir': str(root),
        'timeout': float(timeout),
        'parameters': params,
    }


def validate_args(args, schema):
    if not isinstance(args, dict):
        raise ValueError('插件参数必须是 JSON 对象')
    props = schema.get('properties') or {}
    req = schema.get('required') or []
    for k in req:
        if k not in args:
            raise ValueError(f'缺少必填参数: {k}')
    if schema.get('additionalProperties') is False:
        extra = set(args) - set(props)
        if extra:
            raise ValueError(f'包含未定义参数: {", ".join(sorted(extra))}')
    type_map = {
        'string': str,
        'integer': int,
        'number': (int, float),
        'boolean': bool,
    }
    for k, val in args.items():
        if k not in props:
            continue
        expected = props[k].get('type')
        if expected == 'integer' and (type(val) is bool or not isinstance(val, int)):
            raise ValueError(f'参数 {k} 必须为整数')
        elif expected == 'number' and (type(val) is bool or not isinstance(val, (int, float))):
            raise ValueError(f'参数 {k} 必须为数字')
        elif expected in ('string', 'boolean') and not isinstance(val, type_map[expected]):
            raise ValueError(f'参数 {k} 类型不匹配，期望 {expected}')
    return args


def scan_plugins(plugins_root, enabled_names=None):
    root = Path(plugins_root)
    enabled = set(enabled_names or ())
    plugins = []
    invalid = []
    if not root.is_dir():
        return {'plugins': plugins, 'invalid': invalid}
    seen = set()
    for pdir in sorted(root.iterdir()):
        if not pdir.is_dir():
            continue
        mpath = pdir / 'manifest.json'
        if not mpath.is_file():
            continue
        try:
            raw = json.loads(mpath.read_text('utf-8-sig'))
            spec = validate_manifest(raw, pdir)
            if spec['name'] in seen:
                raise ValueError(f'重名插件: {spec["name"]}')
            seen.add(spec['name'])
            spec['enabled'] = spec['name'] in enabled
            plugins.append(spec)
        except Exception as exc:
            invalid.append({'dir': str(pdir), 'reason': str(exc)})
    return {'plugins': plugins, 'invalid': invalid}


def run_plugin(spec, args, work_dir, check):
    """Validate arguments first, then run Python plugin in an isolated subprocess."""
    validate_args(args, spec['parameters'])
    check()
    proc = subprocess.Popen(
        [sys.executable, '-I', spec['entry']],
        cwd=str(work_dir),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
    )
    payload = json.dumps({'arguments': args, 'workspace': str(work_dir)}, ensure_ascii=False).encode('utf8')
    q = queue.Queue()

    def _communicate():
        try:
            out, err = proc.communicate(payload)
            q.put((True, (proc.returncode, out, err)))
        except Exception as exc:
            q.put((False, exc))

    threading.Thread(target=_communicate, daemon=True).start()
    deadline = time.monotonic() + float(spec.get('timeout', 15))
    try:
        while time.monotonic() < deadline:
            check()
            try:
                ok, res = q.get(timeout=0.05)
            except queue.Empty:
                continue
            if not ok:
                raise res
            rc, out, err = res
            if rc != 0:
                msg = err.decode('utf8', 'replace').strip()[:400] or f'退出码 {rc}'
                raise RuntimeError(f'插件异常退出: {msg}')
            text = out.decode('utf8', 'replace').strip()
            try:
                parsed = json.loads(text)
                return json.dumps(parsed, ensure_ascii=False)[:8192]
            except ValueError:
                return text[:8192]
        raise TimeoutError('插件执行超时')
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=1.5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2)
        for s in (proc.stdin, proc.stdout, proc.stderr):
            if s:
                try:
                    s.close()
                except Exception:
                    pass
