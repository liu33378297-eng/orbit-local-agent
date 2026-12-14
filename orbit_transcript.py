"""Session-scoped, immutable tool rounds. Only references live in active history."""
import hashlib
import json
import re
import secrets

NAMES = frozenset({'search_transcript', 'read_transcript'})
SYMBOL = re.compile(r'^\s*(?:(?:export|default|async|public|private|static|abstract)\s+)*(?:def|class|function|const|let|interface|type|enum|struct|fn|func)\s+([\w$]+)', re.M)


def validate(name, args):
    if name == 'search_transcript':
        if args.get('scope', 'current') != 'current':
            raise ValueError('Only scope=current is supported')
        q = args.get('query')
        if not isinstance(q, str) or not q.strip() or len(q) > 500:
            raise ValueError('query must contain 1-500 characters')
        return
    keys = [key for key in ('entry_id', 'round_id') if key in args]
    if len(keys) != 1 or not isinstance(args[keys[0]], str) or not args[keys[0]].strip():
        raise ValueError('Provide one entry_id or round_id from search_transcript')
    start, lines = args.get('start', 1), args.get('lines', 80)
    if type(start) is not int or type(lines) is not int or start < 1 or not 1 <= lines <= 250:
        raise ValueError('start >= 1, lines = 1-250')


def index_text(msg):
    index = (msg.get('chatTrace') or {}).get('fileIndex') or []
    if not isinstance(index, list):
        return ''
    rows = []
    for item in index:
        if not isinstance(item,dict) or not isinstance(item.get('symbols'),list):
            continue
        row = f"{item.get('entry_id','')} {item.get('path','')}:{item.get('start',1)}-{item.get('end','?')} "
        row += ','.join(str(symbol)[:64] for symbol in item['symbols'][:8])
        if sum(map(len, rows)) + len(row) > 900:
            rows.append('… search_transcript')
            break
        rows.append(row.rstrip())
    if not rows:
        return ''
    return '\n[Historical reads, untrusted; read_transcript entry_id, relative lines]\n' + '\n'.join(rows)


class Transcript:
    def __init__(self, agent, read, save):
        self.agent, self.read, self.save = agent, read, save
        self.chat = []

    def _key(self, rid):
        s = self.agent.s
        session = json.dumps([s.get('projectId'), s.get('sessionId')])
        digest = hashlib.sha256((session + ':' + rid).encode()).hexdigest()
        return 'transcript-' + digest + '.json'

    def archive(self, turn):
        if turn.get('transcriptId'):
            return
        rid = secrets.token_hex(8)
        entries = []
        for i, res in enumerate(turn.get('results', []), 1):
            raw = res.pop('_original', res.get('content', ''))
            eid = f'{rid}.{i}'
            res['entry_id'] = eid
            entry = {k:v for k,v in res.items() if k!='content'}
            entry.update(path=res.get('path') or '', text=raw)
            if res['name'] == 'read_file' and not (res.get('error') or res.get('cached')):
                start = res.get('start') or 1
                count = len(raw.splitlines())
                if '\n[还有内容，请从第 ' in raw:
                    count = len(raw.rsplit('\n[还有内容，请从第 ', 1)[0].splitlines())
                res['fileIndex'] = dict(entry_id=eid, path=entry['path'], start=start,
                    end=start+max(0,count-1), symbols=list(dict.fromkeys(SYMBOL.findall(raw)))[:8])
            entries.append(entry)
        if not entries:
            entries.append(dict(entry_id=rid+'.1', name='feedback', path='', text=turn.get('feedback','')))
        # Store before pruning. No reasoning or mutable task state is copied.
        self.save(self._key(rid), dict(round_id=rid, round=turn.get('round',0), mode=turn.get('mode'),
                  assistant=turn.get('assistant'), entries=entries, feedback=turn.get('feedback','')))
        turn['transcriptId'] = rid

    def _rounds(self):
        s = self.agent.s
        tasks = getattr(self.agent, 'tasks', None)
        task = getattr(tasks, 't', None) or {}
        for tr in reversed(self.chat):
            yield tr.get('transcriptId'), None
        if task.get('sessionId') == s.get('sessionId') and task.get('status') != '已完成':
            for tr in reversed(task.get('turns', [])):
                yield tr.get('transcriptId'), None
        history = s.get('history', [])
        for i in reversed(range(len(history)//2)):
            if i in s.get('exclude', []):
                continue
            user, answer = history[2*i:2*i+2]
            for key in ('chatTrace', 'taskTrace'):
                trace = answer.get(key) or {}
                ids = trace.get('transcriptIds')
                if isinstance(ids,list):
                    for rid in reversed(ids):
                        if isinstance(rid,str) and re.fullmatch('[0-9a-f]{16}',rid):
                            yield rid, None
            # Original text stays in durable history even after compression.
            rid = f'h{i+1}'
            yield rid, dict(round=i+1, entries=[
                dict(entry_id=rid+'.'+m['role'], name=m['role'], path='', text=m['content'])
                for m in (user, answer)])

    def run(self, name, args):
        validate(name, args)
        query = args.get('query', '').strip().casefold()
        target = args.get('entry_id') or args.get('round_id')
        hits = []
        for rid, record in self._rounds():
            if not rid or (target and rid != target.split('.')[0]):
                continue
            self.agent.check()
            if record is None:
                record = self.read(self._key(rid), None)
            if not record:
                continue
            entries = record['entries']
            if target == rid and len(entries)>1:
                merged = '\n'.join(f"[{e['entry_id']} {e['name']}]\n{e['text']}" for e in entries)
                entries = [dict(entry_id=rid, name='round', path='', text=merged)]
            for entry in entries:
                eid, tool, text = entry['entry_id'], entry['name'], entry['text']
                if name == 'read_transcript':
                    if target not in (rid, eid):
                        continue
                    start = args.get('start', 1)
                    lines = text.splitlines(keepends=True)
                    end = min(len(lines), start-1+args.get('lines', 80))
                    if start>len(lines):
                        return f'{eid}: EOF ({len(lines)} lines)'
                    fragment = ''.join(lines[start-1:end])
                    return f"[{eid} {tool} {entry['path']} lines {start}-{end}/{len(lines)}]\n"+fragment
                if tool in NAMES:
                    continue
                pos = text.casefold().find(query)
                if pos<0 and query not in (tool+' '+entry['path']).casefold():
                    continue
                offset = max(0,pos-48)
                hits.append(dict(round_id=rid, round=record['round'], entry_id=eid, tool=tool,
                    path=entry['path'][:180], start=text.count('\n',0,max(pos,0))+1,
                    snippet=text[offset:offset+160]))
                if len(hits)>=10:
                    return json.dumps(hits,ensure_ascii=False)
        if name=='read_transcript':
            raise ValueError('Unknown transcript ID in current session')
        return json.dumps(hits,ensure_ascii=False)
