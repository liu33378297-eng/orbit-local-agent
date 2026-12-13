"""Small bounded GGUF metadata reader. Does not load tensor data."""
import base64
import os
import re
import struct
import subprocess
from functools import lru_cache
from pathlib import Path

GIB=1024**3
TYPES={'f16':2,'q8_0':1.0625,'q4_0':.5625}
DEFAULTS=dict(k='f16',v='f16',spec='none',draft='',depth=3,vision='',autoCtx=False,embdOffload='auto',loadMode='auto')
EMBD_MODES=('auto','per_layer_cpu','all_embd_cpu')
LOAD_MODES=('auto','mmap','no_mmap','mmap_lazy')

# (elements_per_block, bytes_per_block) from ggml_type enum
GGML_TYPES={
    0:(1,4), 1:(1,2), 2:(32,18), 3:(32,20), 6:(32,22), 7:(32,24),
    8:(32,34), 9:(32,36), 10:(256,84), 11:(256,110), 12:(256,144),
    13:(256,176), 14:(256,210), 15:(256,292), 16:(256,66), 17:(256,74),
    18:(256,98), 19:(256,50), 20:(32,18), 21:(256,110), 22:(256,82),
    23:(256,136), 24:(1,1), 25:(1,2), 26:(1,4), 27:(1,8), 28:(1,8),
    29:(256,56), 30:(1,2), 34:(256,54), 35:(256,66), 39:(32,17),
}


def _tensor_bytes(dims, ttype):
    spec=GGML_TYPES.get(ttype)
    if not spec or not dims:
        return None
    elems=1
    for d in dims:
        elems*=d
    blk,bsize=spec
    if elems%blk:
        return None
    return (elems//blk)*bsize


SHARD_RE=re.compile(r'^(?P<prefix>.+)-(?P<idx>\d+)-of-(?P<total>\d+)\.gguf$',re.I)


def _inspect_gguf_full(path):
    """Read GGUF KV metadata, bounded tensor directory, and exact header counts without loading tensor data."""
    formats=['B','b','H','h','I','i','f','?','','','Q','q','d']
    with Path(path).open('rb') as f:
        def get(fmt):
            sz=struct.calcsize('<'+fmt)
            raw=f.read(sz)
            if len(raw)!=sz:
                raise ValueError('GGUF 文件头截断')
            return struct.unpack('<'+fmt,raw)[0]
        def string(skip=False):
            n=get('Q')
            if n>2**30:
                raise ValueError
            if skip or n>4096:
                f.seek(n,1)
                return ''
            return f.read(n).decode('utf8','replace')
        def value(t):
            if t==8:
                return string()
            if t==9:
                k,n=get('I'),get('Q')
                if n>3000000 or k==9:
                    raise ValueError
                if k==8:
                    for _ in range(n):
                        string(True)
                elif n<=256:
                    return [get(formats[k]) for _ in range(n)]
                else:
                    f.seek(n*struct.calcsize('<'+formats[k]),1)
                return None
            return get(formats[t])
        if f.read(4)!=b'GGUF' or get('I') not in (2,3):
            raise ValueError('非有效 GGUF v2/v3 文件')
        ntensors,count=get('Q'),get('Q')
        kv={}
        for _ in range(min(count,5000)):
            key=string()
            val=value(get('I'))
            if not key.startswith('tokenizer.') and val is not None:
                kv[key]=val
        tensors=[]
        if count<=5000:
            for _ in range(min(ntensors,20000)):
                name=string()
                ndim=get('I')
                if ndim>8:
                    raise ValueError
                dims=[get('Q') for _ in range(ndim)]
                ttype=get('I')
                offset=get('Q')
                tensors.append((name,dims,ttype,_tensor_bytes(dims,ttype),offset))
        return kv,tensors,ntensors,count


def inspect_gguf(path):
    """Read GGUF KV metadata and bounded tensor directory without loading tensor data."""
    kv,tensors,_,_=_inspect_gguf_full(path)
    return kv,tensors


def metadata(path):
    kv,_=inspect_gguf(path)
    return kv


def _scan_nonstandard_candidates(dirpath):
    out=[]
    try:
        entries=sorted(Path(dirpath).iterdir())
    except OSError:
        return out
    for f in entries:
        if not f.is_file():
            continue
        low=f.name.lower()
        if low.endswith('.gguf'):
            continue
        if '.gguf_' not in low and not low.endswith('.gguf.part'):
            continue
        rec=dict(file=f.name,path=str(f),size=f.stat().st_size,gguf=False,
                 split_no=None,split_count=None,split_tensors_count=None,ntensors=None,
                 note='非标准 GGUF 扩展名候选文件（未自动认领或修改）')
        try:
            kv,tensors,ntensors,_=_inspect_gguf_full(f)
            rec.update(
                gguf=True,
                split_no=kv.get('split.no'),
                split_count=kv.get('split.count'),
                split_tensors_count=kv.get('split.tensors.count'),
                ntensors=ntensors,
                tensors=[t[0] for t in tensors[:6]],
            )
            if rec['split_count'] is not None or rec['split_no'] is not None:
                rec['note']=(f"非标准扩展名候选（split.no={rec['split_no']}, split.count={rec['split_count']}, "
                             f"split.tensors.count={rec['split_tensors_count']}, ntensors={ntensors}；未自动认领）")
        except Exception as exc:
            rec['note']=f'非标准扩展名文件（读取失败: {exc}）'
        out.append(rec)
    return out


def _group_gguf_files(root):
    groups={}
    for p in sorted(Path(root).rglob('*.gguf')):
        m=SHARD_RE.match(p.name)
        if m:
            key=(p.parent,'shard',m.group('prefix').lower())
            groups.setdefault(key,dict(prefix=m.group('prefix'),sharded=True,paths=[])).get('paths').append(p)
        else:
            key=(p.parent,'single',str(p).lower())
            groups[key]=dict(prefix=p.stem,sharded=False,paths=[p])
    for g in groups.values():
        if g['sharded']:
            g['paths'].sort(key=lambda x:(int(SHARD_RE.match(x.name).group('idx')),0 if len(SHARD_RE.match(x.name).group('idx'))==5 else 1,x.name))
    return list(groups.values())


def _file_stamp(path):
    st=path.stat()
    return st.st_size,st.st_mtime_ns,st.st_ctime_ns,st.st_dev,st.st_ino


def _validate_shard_group(paths, prefix=None, *, include_candidates=True):
    finfos=[]
    for p in paths:
        p=Path(p)
        err=''
        kv,tensors,ntensors,kv_count={},[],None,0
        try:
            kv,tensors,ntensors,kv_count=_inspect_gguf_full(p)
        except Exception as exc:
            err=str(exc) or exc.__class__.__name__
        try:
            stamp=_file_stamp(p)
            size=stamp[0]
        except OSError as exc:
            size,stamp=0,None
            err=err or str(exc)
        finfos.append(dict(
            path_obj=p,file=p.name,path=str(p),size=size,stamp=stamp,ntensors=ntensors,kv_count=kv_count,
            split_no=kv.get('split.no'),split_count=kv.get('split.count'),
            split_tensors_count=kv.get('split.tensors.count'),error=err,kv=kv,tensors=tensors,
        ))
    found_size=sum(x['size'] for x in finfos)
    candidates=_scan_nonstandard_candidates(Path(paths[0]).parent) if paths and include_candidates else []
    issues,missing,duplicates=[],[],[]
    m0=SHARD_RE.match(finfos[0]['file']) if finfos else None
    sharded=bool(m0 or len(finfos)>1)
    expected_shards=1
    actual_tensors=sum(x['ntensors'] or 0 for x in finfos if not x['error'])
    declared_tensors=None
    if not sharded:
        it=finfos[0]
        if it['error']:
            issues.append(f"{it['file']} GGUF 头部解析失败: {it['error']}")
        else:
            sno,scnt,stcnt=it['split_no'],it['split_count'],it['split_tensors_count']
            if (scnt is not None and scnt!=1) or (sno is not None and sno!=0):
                issues.append(f"{it['file']} 为单文件命名，但内部声明 split.no={sno}, split.count={scnt}（期望 0 / 1）")
            elif stcnt is not None and stcnt!=it['ntensors']:
                issues.append(f"{it['file']} 头部声明 split.tensors.count={stcnt}，实际张量数为 {it['ntensors']}")
        if issues:
            status,verified,reason='invalid',False,issues[0]
        elif it['split_count']==1 and it['split_no']==0 and it['kv_count']<=5000:
            status,verified,reason='complete',True,f"已验证单文件完整，共 {it['ntensors']} 个张量"
            declared_tensors=it['split_tensors_count']
        elif it['kv_count']>5000:
            status,verified,reason='unverified',False,f"{it['file']} KV 元数据超过 5000 项，未完全校验 split.*（允许加载）"
        else:
            status,verified,reason='unverified',False,'单文件未包含 split.* 元数据（兼容旧版 GGUF，允许加载）'
        files_diag=[dict(file=it['file'],size=it['size'],expected_idx=0,split_no=it['split_no'],
                         split_count=it['split_count'],split_tensors_count=it['split_tensors_count'],
                         ntensors=it['ntensors'],error=it['error'])]
    else:
        for it in finfos:
            m=SHARD_RE.match(it['file'])
            if not m:
                issues.append(f"{it['file']} 分片命名异常")
                it['idx'],it['total']=0,0
                continue
            idx_s,total_s=m.group('idx'),m.group('total')
            it['idx'],it['total']=int(idx_s),int(total_s)
            if len(idx_s)!=5 or len(total_s)!=5:
                issues.append(f"{it['file']} 分片编号非标准 5 位格式（实际 {idx_s}-of-{total_s}）")
            if it['total']<2:
                issues.append(f"{it['file']} 文件名总片数无效（期望 >= 2，实际 {it['total']}）")
            if it['idx']<1 or it['idx']>it['total']:
                issues.append(f"{it['file']} 文件名分片序号越界（期望 1–{it['total']}，实际 {it['idx']}）")
        totals=sorted({it['total'] for it in finfos if it.get('total',0)>=1})
        if len(totals)>1:
            issues.append(f"同组文件名总片数不一致（发现 {totals}）")
        expected_shards=max(totals) if totals else len(finfos)
        by_idx={}
        for it in finfos:
            if it.get('idx'):
                by_idx.setdefault(it['idx'],[]).append(it)
        for idx_k,items_k in sorted(by_idx.items()):
            if len(items_k)>1:
                names=[x['file'] for x in items_k]
                duplicates.extend(names)
                issues.append(f"第 {idx_k} 片存在重复文件: {', '.join(names)}")
        use_prefix=prefix or (m0.group('prefix') if m0 else finfos[0]['path_obj'].stem)
        missing_idxs=[i for i in range(1,expected_shards+1) if i not in by_idx]
        missing=[f"{use_prefix}-{i:05d}-of-{expected_shards:05d}.gguf" for i in missing_idxs]
        if missing:
            if 1 in missing_idxs:
                issues.append(f"缺少首片 {use_prefix}-00001-of-{expected_shards:05d}.gguf（孤立分片组，实际仅发现 {', '.join(x['file'] for x in finfos)}）")
            else:
                issues.append(f"缺少分片 {', '.join(missing)}（期望 {expected_shards} 片，实际 {len(finfos)} 个文件）")
        for it in finfos:
            if it['error']:
                issues.append(f"{it['file']} GGUF 头部解析失败: {it['error']}")
        seen_sno={}
        decl_set=set()
        all_have_split=True
        for it in finfos:
            if it['error']:
                all_have_split=False
                continue
            sno,scnt,stcnt=it['split_no'],it['split_count'],it['split_tensors_count']
            if sno is None or scnt is None or stcnt is None:
                all_have_split=False
            if sno is not None:
                exp_no=it['idx']-1 if it.get('idx') else 0
                if isinstance(sno,bool) or not isinstance(sno,int) or sno!=exp_no:
                    issues.append(f"{it['file']} 内部 split.no 不匹配（期望 {exp_no}，实际 {sno}）")
                seen_sno.setdefault(sno,[]).append(it['file'])
            if scnt is not None:
                if isinstance(scnt,bool) or not isinstance(scnt,int) or scnt!=expected_shards:
                    issues.append(f"{it['file']} 内部 split.count 不匹配（期望 {expected_shards}，实际 {scnt}）")
            if stcnt is not None:
                decl_set.add(stcnt)
        for sno,fnames in seen_sno.items():
            if len(fnames)>1:
                issues.append(f"多个分片声明相同的内部 split.no={sno}: {', '.join(fnames)}")
        if len(decl_set)>1:
            issues.append(f"各片声明的 split.tensors.count 不一致（发现 {sorted(decl_set)}）")
        elif len(decl_set)==1:
            declared_tensors=next(iter(decl_set))
            if not missing and not duplicates and not any(it['error'] for it in finfos):
                if actual_tensors!=declared_tensors:
                    issues.append(f"全局张量总数不匹配（声明 split.tensors.count={declared_tensors}，各片实际张量之和 {actual_tensors}）")
            elif actual_tensors>declared_tensors:
                issues.append(f"已扫描分片张量之和 ({actual_tensors}) 超过声明总数 ({declared_tensors})")
        if issues:
            status,verified,reason='invalid',False,issues[0]
        elif any(it['kv_count']>5000 for it in finfos):
            status,verified,reason='unverified',False,'存在 KV 超过 5000 项的分片，分片头未完全校验'
        elif all_have_split and len(decl_set)==1:
            status,verified,reason='complete',True,f"已验证 {expected_shards}/{expected_shards} 片，共 {actual_tensors} 个张量"
        else:
            status,verified,reason='unverified',False,'文件名分片连续但缺少完整 split.* 元数据，无法校验内部分片索引与全局张量数'
        files_diag=[dict(file=it['file'],size=it['size'],expected_idx=(it['idx']-1 if it.get('idx') else None),
                         split_no=it['split_no'],split_count=it['split_count'],
                         split_tensors_count=it['split_tensors_count'],ntensors=it['ntensors'],error=it['error'])
                    for it in finfos]
    for entry,file_info in zip(files_diag,finfos):
        entry['stamp']=file_info['stamp']
    shard_check=dict(
        status=status,verified=verified,reason=reason,issues=issues,missing=missing,duplicates=duplicates,
        expected_shards=expected_shards,found_shards=len(finfos),declared_tensors=declared_tensors,
        actual_tensors=actual_tensors,found_size=found_size,size_complete=(status!='invalid'),
        files=files_diag,candidates=candidates,
    )
    return finfos,shard_check


def _current_shard_paths(path):
    p=Path(path)
    m=SHARD_RE.match(p.name)
    if not m:
        return [p]
    prefix=m.group('prefix').lower()
    found=[x for x in sorted(p.parent.glob('*.gguf'))
           if (mm:=SHARD_RE.match(x.name)) and mm.group('prefix').lower()==prefix]
    if not found:
        found=[p]
    found.sort(key=lambda x:(int(SHARD_RE.match(x.name).group('idx')),0 if len(SHARD_RE.match(x.name).group('idx'))==5 else 1,x.name))
    return found


def _shard_paths(path):
    paths=_current_shard_paths(path)
    _,check=_validate_shard_group(paths)
    return paths,check['status']=='invalid'


@lru_cache(maxsize=256)
def info(p,mtime,group_key=None):
    paths=tuple(Path(x) for x in group_key) if group_key else None
    try:
        if paths:
            finfos,shard_check=_validate_shard_group(paths)
        else:
            shards,_=_shard_paths(p)
            finfos,shard_check=_validate_shard_group(shards)
        kv={}
        for it in finfos:
            if not it['error'] and 'general.architecture' in it['kv']:
                kv=it['kv']
                break
        if not kv:
            for it in finfos:
                if not it['error'] and it['kv']:
                    kv=it['kv']
                    break
        all_tensors=[]
        for it in finfos:
            if not it['error']:
                all_tensors.extend(it['tensors'])
        invalid=shard_check['status']=='invalid'
        per_layer=0
        token_embd=0
        per_layer_names=[]
        token_names=[]
        unknown=False
        for tname,dims,ttype,tbytes,_ in all_tensors:
            low=tname.lower()
            if 'per_layer_token_embd' in low:
                per_layer_names.append(tname)
                if tbytes is None:
                    unknown=True
                else:
                    per_layer+=tbytes
            elif low.startswith('token_embd.'):
                token_names.append(tname)
                if tbytes is None:
                    unknown=True
                else:
                    token_embd+=tbytes
        if 'general.architecture' in kv:
            arch=kv['general.architecture']
            def prop(k,default=0):
                return kv.get(arch+'.'+k,default)
            def maximum(v):
                return max(v) if isinstance(v,list) else v
            heads=maximum(prop('attention.head_count',1)) or 1
            dim=prop('embedding_length')//heads
            count=prop('attention.head_count_kv',heads)
            n=sum(count) if isinstance(count,list) else prop('block_count')*count
            return dict(
                arch=arch,mtp=bool(prop('nextn_predict_layers')),limit=prop('context_length',4096),
                key=n*maximum(prop('attention.key_length',dim)),
                value=n*maximum(prop('attention.value_length',dim)),
                status=shard_check['status'],statusReason=shard_check['reason'],shardCheck=shard_check,
                embd=dict(per_layer=per_layer,token=token_embd,per_layer_names=per_layer_names[:8],
                          token_names=token_names[:8],unknown=unknown,shards=len(finfos),missing_shards=invalid),
            )
        return dict(
            arch='未知',mtp=False,limit=4096,key=0,value=0,
            status=shard_check['status'],statusReason=shard_check['reason'],shardCheck=shard_check,
            embd=dict(per_layer=per_layer,token=token_embd,per_layer_names=per_layer_names[:8],
                      token_names=token_names[:8],unknown=True,shards=len(finfos),missing_shards=invalid),
        )
    except (KeyError,TypeError,ValueError,IndexError,OverflowError,OSError,struct.error):
        fallback_sc=dict(status='invalid',verified=False,reason='GGUF 元数据读取失败',issues=['GGUF 元数据读取失败'],
                         missing=[],duplicates=[],expected_shards=1,found_shards=1,declared_tensors=None,
                         actual_tensors=0,found_size=0,size_complete=False,files=[],candidates=[])
        return dict(arch='未知',mtp=False,limit=4096,key=0,value=0,
                    status='invalid',statusReason=fallback_sc['reason'],shardCheck=fallback_sc,
                    embd=dict(per_layer=0,token=0,per_layer_names=[],token_names=[],unknown=True,shards=1,missing_shards=True))


def catalog(root):
    models,aux={},{}
    for grp in _group_gguf_files(root):
        paths=grp['paths']
        primary=next((x for x in paths if SHARD_RE.match(x.name) and int(SHARD_RE.match(x.name).group('idx'))==1),paths[0])
        cands=_scan_nonstandard_candidates(primary.parent)
        sig=(tuple((str(x),_file_stamp(x)) for x in paths),
             tuple((c['file'],c['size']) for c in cands))
        meta=info(primary,sig,tuple(str(x) for x in paths))
        name=primary.name.lower()
        kind=''
        if meta['arch']=='clip' or 'mmproj' in name:
            kind='vision'
        elif meta['arch'].endswith('-assistant') or name.startswith('mtp-'):
            kind='draft-mtp'
        elif name.startswith('dspark-') or meta['arch']=='dflash':
            kind='draft-dspark' if name.startswith('dspark-') else 'draft-dflash'
        size=meta['shardCheck']['found_size'] or sum(x.stat().st_size for x in paths)
        if kind:
            aux[str(primary)]=dict(kind=kind,size=size,status=meta['status'],statusReason=meta['statusReason'],shardCheck=meta['shardCheck'])
        else:
            models[str(primary)]=dict(name=primary.parent.name,size=size,**meta)
    for path,m in models.items():
        parent=Path(path).parent
        m['aux']={a:v['kind'] for a,v in aux.items() if Path(a).parent==parent}
        m['auxInfo']={a:v for a,v in aux.items() if Path(a).parent==parent}
    return models,aux


def weight_issue(entry, role):
    if not entry:
        return ''
    sc=entry.get('shardCheck') or {}
    st=entry.get('status') or sc.get('status')
    if st=='invalid' or (sc and sc.get('status')=='invalid'):
        detail=entry.get('statusReason') or sc.get('reason') or '分片不完整或头部冲突'
        return f'{role} 分片异常，禁止加载：{detail}'
    return ''


def _ensure_valid_entry(entry, role):
    if issue:=weight_issue(entry,role):
        raise ValueError(issue)


def selected_weights(c, models):
    main=c.get('model')
    model=models.get(main)
    if main:
        yield '主模型',main,model
    mode=c.get('spec','none')
    draft=c.get('draft')
    if mode=='draft-simple' and draft:
        yield '草稿模型',draft,models.get(draft)
    if model is None:
        return
    aux=model.get('aux') or {}
    info=model.get('auxInfo') or {}
    vision=c.get('vision')
    if vision:
        yield '视觉投影',vision,(info.get(vision,{}) if aux.get(vision)=='vision' else None)
    if mode in ('draft-mtp','draft-dspark','draft-dflash') and draft:
        yield '草稿权重',draft,(info.get(draft,{}) if aux.get(draft)==mode else None)


def recheck_weights(c, models):
    for role,path,entry in selected_weights(c,models):
        primary=Path(path)
        if not primary.is_file():
            raise ValueError(f'{role} 缺少文件 {primary.name}，请重新扫描')
        try:
            paths=_current_shard_paths(primary)
            _,check=_validate_shard_group(paths,include_candidates=False)
        except OSError as exc:
            raise ValueError(f'{role} {primary.name} 无法重新校验：{exc}') from exc
        _ensure_valid_entry({'shardCheck':check},role)
        if primary not in paths:
            raise ValueError(f'{role} 缺少文件 {primary.name}，请重新扫描')
        scanned={f['file']:f.get('stamp') for f in ((entry or {}).get('shardCheck') or {}).get('files',[])}
        for file in check['files']:
            before=scanned.get(file['file'])
            if before is not None and tuple(before)!=file['stamp']:
                raise ValueError(f'{role} {file["file"]} 在扫描后发生变化，请重新扫描')


def normalize(c,models,engines):
    base=dict(DEFAULTS,**{k:c[k] for k in DEFAULTS if k in c})
    base.update({k:c[k] for k in ('model','engine','ctx','layers','fa')})
    c=base
    if c['engine'] not in engines or c['model'] not in models:
        raise ValueError('请重新扫描模型与引擎')
    for key,lo,hi in [('ctx',1024,262144),('depth',1,16),('layers',0,999)]:
        if type(c[key])!=int or not lo<=c[key]<=hi:
            raise ValueError(f'{key} 范围为 {lo}–{hi}')
    if (c['fa'] not in ('auto','on','off') or c['k'] not in TYPES or c['v'] not in TYPES
            or type(c['autoCtx'])!=bool or c['embdOffload'] not in EMBD_MODES or c['loadMode'] not in LOAD_MODES):
        raise ValueError('无效推理参数')
    if c['v']!='f16' and c['fa']=='off':
        raise ValueError('量化 V 缓存需要 Flash Attention')
    model=models[c['model']]
    _ensure_valid_entry(model,'主模型')
    aux_info=model.get('auxInfo') or {}
    if c['vision']:
        if model['aux'].get(c['vision'])!='vision':
            raise ValueError('视觉投影与模型目录不匹配')
        _ensure_valid_entry(aux_info.get(c['vision']),'视觉投影')
    mode=c['spec']
    if mode in ('none','ngram-simple'):
        c['draft']=''
    elif mode=='draft-simple':
        if c['draft'] not in models or c['draft']==c['model']:
            raise ValueError('请选择另一个词表兼容的草稿模型')
        _ensure_valid_entry(models[c['draft']],'草稿模型')
    elif mode=='draft-mtp' and not c['draft'] and model['mtp']:
        pass
    elif mode not in ('draft-mtp','draft-dspark','draft-dflash') or model['aux'].get(c['draft'])!=mode:
        raise ValueError('未找到匹配的投机解码权重')
    else:
        _ensure_valid_entry(aux_info.get(c['draft']),'草稿权重')
    return c


def _aux_or_model_bytes(path, role, m, models=None):
    if not path:
        return 0
    aux_info=(m.get('auxInfo') or {}).get(path)
    if aux_info and aux_info.get('size') is not None:
        return int(aux_info['size'] or 0)
    if role=='draft' and models and path in models:
        return int(models[path].get('size',0) or 0)
    p=Path(path)
    if SHARD_RE.match(p.name):
        shards,_=_shard_paths(p)
        return sum(x.stat().st_size for x in shards if x.exists())
    return p.stat().st_size if p.exists() else 0


def estimate_vram(c, m, help_text='', models=None):
    main_bytes=int(m.get('size',0) or 0)
    vision_bytes=_aux_or_model_bytes(c['vision'],'vision',m,models) if c.get('vision') else 0
    spec=c.get('spec','none')
    if spec in ('none','ngram-simple') or (spec=='draft-mtp' and not c.get('draft')):
        draft_bytes=0
    elif c.get('draft'):
        draft_bytes=_aux_or_model_bytes(c['draft'],'draft',m,models)
    else:
        draft_bytes=0
    total_weights=main_bytes+vision_bytes+draft_bytes
    embd=m.get('embd') or {}
    offload=c.get('embdOffload','auto')
    cpu_embd=0
    reason=''
    invalid=(m.get('status')=='invalid' or (m.get('shardCheck') or {}).get('status')=='invalid')
    if invalid:
        reason=m.get('statusReason') or (m.get('shardCheck') or {}).get('reason') or '分片不完整或异常，禁止估算'
    if offload!='auto':
        if c.get('layers',99)==0:
            reason=reason or 'GPU 层数为 0，全部权重已在 CPU，不重复扣减嵌入表'
        elif not help_text or '--override-tensor' not in help_text:
            reason=reason or '当前后端未确认支持 --override-tensor，保守按全权重估算'
        elif embd.get('missing_shards') or invalid:
            reason=reason or '分片 GGUF 不完整，无法确定嵌入张量分布，保守估算'
        elif m.get('status')=='unverified':
            reason='无法验证分片元数据，保守按全权重估算'
        elif embd.get('unknown'):
            reason=reason or '存在未识别量化类型的嵌入张量，保守按全权重估算'
        else:
            per_layer=int(embd.get('per_layer',0) or 0)
            tok=int(embd.get('token',0) or 0)
            if offload=='per_layer_cpu':
                cpu_embd=min(per_layer,main_bytes)
                if not cpu_embd:
                    reason='模型未包含 per_layer_token_embd 张量，未扣减'
            elif offload=='all_embd_cpu':
                cpu_embd=min(per_layer+tok,main_bytes)
                if not cpu_embd:
                    reason='模型未包含可识别的嵌入张量，未扣减'
    gpu_weights=max(0,total_weights-cpu_embd)
    key_dim=m.get('key',0) or 0
    val_dim=m.get('value',0) or 0
    if key_dim and val_dim:
        per_token=key_dim*TYPES[c['k']]+val_dim*TYPES[c['v']]
        kv_bytes=int(c['ctx']*per_token*1.15)
        estimable=not invalid
    else:
        kv_bytes=None
        estimable=False
        reason=' · '.join(filter(None,(reason,'模型缺少注意力 KV 元数据，无法估算 KV 显存')))
    if c.get('loadMode') in ('mmap','mmap_lazy') and not reason:
        reason='mmap 本身不扣减预计 GPU 占用'
    return dict(
        main_bytes=main_bytes,
        vision_bytes=vision_bytes,
        draft_bytes=draft_bytes,
        total_weights=total_weights,
        gpu_weights=gpu_weights,
        cpu_embd=cpu_embd,
        kv_bytes=kv_bytes,
        safety_margin=2*GIB,
        estimable=estimable,
        reason=reason,
    )


def fit(c,m,available,help_text='',models=None):
    _ensure_valid_entry(m,'主模型')
    if models and c.get('spec')=='draft-simple' and c.get('draft'):
        _ensure_valid_entry(models.get(c['draft']),'草稿模型')
    if not c['autoCtx']:
        return c
    if available is None or not m['key'] or not m['value']:
        raise ValueError('无显存或模型元数据，请使用手动上下文')
    est=estimate_vram(c,m,help_text,models=models)
    per_token=m['key']*TYPES[c['k']]+m['value']*TYPES[c['v']]
    allowance=available-est['gpu_weights']-est['safety_margin']
    maximum=min(c['ctx'],m['limit'],allowance/(per_token*1.15))
    ctx=int(maximum//512)*512
    if ctx<1024:
        raise ValueError('预留 2 GiB 后预计显存不足，请尝试手动配置、将嵌入表放 CPU 或使用更小模型')
    return dict(c,ctx=ctx)


def preview_estimate(norm, models, help_text='', available=None, applied=None):
    m=models[norm['model']]
    used=norm
    fitted_ctx=None
    fit_error=''
    if norm.get('autoCtx'):
        try:
            used=applied if applied is not None else fit(norm,m,available,help_text,models=models)
            fitted_ctx=used['ctx']
        except ValueError as exc:
            fit_error=str(exc)
    est=estimate_vram(used,m,help_text,models=models)
    return dict(
        est,
        config=used,
        ctx=used['ctx'],
        requested_ctx=norm['ctx'],
        fitted_ctx=fitted_ctx,
        fit_error=fit_error,
        spec_active=used['spec'],
    )


@lru_cache(maxsize=64)
def capabilities(exe,mtime,vendor):
    env=os.environ.copy()
    if vendor:
        env['PATH']=vendor+os.pathsep+env['PATH']
    r=subprocess.run([str(exe),'--help'],cwd=exe.parent,env=env,timeout=20,stdout=subprocess.PIPE,
                     stderr=subprocess.STDOUT,creationflags=subprocess.CREATE_NO_WINDOW)
    return r.stdout.decode('utf8','replace')


def engine_caps(help_text):
    return dict(
        overrideTensor='--override-tensor' in help_text,
        loadMode='--load-mode' in help_text,
        lazyMode='--lazy-mode' in help_text,
        mmap='--mmap' in help_text and '--no-mmap' in help_text,
    )


def flags(c,help_text):
    result=[]
    def add(flag,value):
        if flag not in help_text:
            raise ValueError('该引擎不支持 '+flag)
        result.extend([flag,str(value)])
    if c['fa']!='auto':
        add('--flash-attn',c['fa'])
    for k in ('k','v'):
        if c[k]!='f16':
            add('--cache-type-'+k,c[k])
    if c['vision']:
        add('--mmproj',c['vision'])
    elif '--no-mmproj-auto' in help_text:
        result.append('--no-mmproj-auto')
    if c['spec']!='none':
        if c['spec'] not in help_text:
            raise ValueError('该版本未声明支持 '+c['spec'])
        add('--spec-type',c['spec'])
        if c['draft']:
            add('--model-draft',c['draft'])
        if c['spec'].startswith('draft-'):
            add('--spec-draft-n-max',c['depth'])
    offload=c.get('embdOffload','auto')
    if offload=='per_layer_cpu':
        add('--override-tensor','per_layer_token_embd=CPU')
    elif offload=='all_embd_cpu':
        add('--override-tensor','(?:per_layer_token_embd|token_embd\\.weight)=CPU')
    lm=c.get('loadMode','auto')
    if lm=='mmap':
        if '--load-mode' in help_text:
            add('--load-mode','mmap')
        elif '--mmap' in help_text:
            result.append('--mmap')
        else:
            raise ValueError('该引擎不支持 --load-mode / --mmap')
    elif lm=='no_mmap':
        if '--load-mode' in help_text:
            add('--load-mode','none')
        elif '--no-mmap' in help_text:
            result.append('--no-mmap')
        else:
            raise ValueError('该引擎不支持 --load-mode / --no-mmap')
    elif lm=='mmap_lazy':
        if '--load-mode' not in help_text or '--lazy-mode' not in help_text:
            raise ValueError('该引擎不支持 --load-mode mmap 与 --lazy-mode on')
        add('--load-mode','mmap')
        add('--lazy-mode','on')
    return result


def candidate_plan_groups(cfg,names,search,models,engines):
    if not isinstance(names,list) or not names or len(names)>32:
        raise ValueError('选择 1 到 32 个引擎')
    base_cfg=normalize(dict(cfg,engine=names[0]),models,engines)
    base_variants=[base_cfg]
    extra_variants=[]
    if search:
        for kv,fa in [('f16','auto'),('f16','on'),('q8_0','on')]:
            extra_variants.append(dict(base_cfg,k=kv,v=kv,fa=fa))
        model=models[base_cfg['model']]
        mtp=next((p for p,t in model['aux'].items() if t=='draft-mtp'),'')
        if model['mtp'] or mtp:
            extra_variants.append(dict(base_cfg,spec='draft-mtp',draft=mtp,depth=3))
        if base_cfg['spec']!='none':
            extra_variants.append(dict(base_cfg,spec='none',draft=''))
    plans=[]
    skipped=[]
    for name in dict.fromkeys(names):
        for v in base_variants:
            plan=normalize(dict(v,engine=name),models,engines)
            if plan not in plans:
                plans.append(plan)
        for v in extra_variants:
            cand=dict(v,engine=name)
            try:
                plan=normalize(cand,models,engines)
                if plan not in plans:
                    plans.append(plan)
            except ValueError as exc:
                skipped.append(dict(plan=cand,error=str(exc)))
    return plans,skipped


def candidates(cfg,names,search,models,engines):
    if not isinstance(names,list) or not names or len(names)>32:
        raise ValueError('选择 1 到 32 个引擎')
    variants=[cfg]
    if search:
        for kv,fa in [('f16','auto'),('f16','on'),('q8_0','on')]:
            variants.append(dict(cfg,k=kv,v=kv,fa=fa))
        model=models[cfg['model']]
        mtp=next((p for p,t in model['aux'].items() if t=='draft-mtp'),'')
        if model['mtp'] or mtp:
            variants.append(dict(cfg,spec='draft-mtp',draft=mtp,depth=3))
        if cfg['spec']!='none':
            variants.append(dict(cfg,spec='none',draft=''))
    plans=[]
    for name in dict.fromkeys(names):
        for v in variants:
            plan=normalize(dict(v,engine=name),models,engines)
            if plan not in plans:
                plans.append(plan)
    return plans


def best(rows,objective):
    if objective not in ('tg','pp'):
        raise ValueError('未知优化目标')
    valid=[r for r in rows if r.get('tg',0)>0 and r.get('pp',0)>0]
    if not valid:
        return None
    return max(valid,key=lambda r:(r[objective],-(r.get('used') or 0)))


def image_url(value):
    if not isinstance(value,str) or len(value)>5600000:
        raise ValueError('图片最多 4 MiB')
    header,sep,data=value.partition(',')
    raw=base64.b64decode(data,validate=True)
    if len(raw)>4*1024**2 or not ((header=='data:image/png;base64' and raw.startswith(b'\x89PNG\r\n\x1a\n'))
        or (header=='data:image/jpeg;base64' and raw.startswith(b'\xff\xd8\xff'))):
        raise ValueError('仅接受 4 MiB 内的 JPG 或 PNG 图片')
    return value
