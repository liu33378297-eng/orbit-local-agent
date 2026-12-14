/* Safe Markdown renderer, reasoning/tool cards, and drag-drop/paste attachments. */
(function () {
 const TEXT_EXT = /\.(txt|md|markdown|py|js|ts|jsx|tsx|json|csv|log|yaml|yml|toml|ini|cfg|html|css|sql|sh|ps1|bat|cmd|xml|rs|go|java|c|cpp|h)$/i;
 const MAX_TEXT_BYTES = 256 * 1024;
 const MAX_IMAGE_BYTES = 4 * 1024 * 1024;
 window.attachedText = null;
 window.textAttachGen = 0;

 function getScope() {
  const st = typeof s !== 'undefined' ? s : window.s;
  return {
   pid: st?.projectId || (typeof activeProject !== 'undefined' ? activeProject : ''),
   sid: st?.sessionId || (typeof activeThread !== 'undefined' ? activeThread : ''),
  };
 }

 function applyTextAttachment(att) {
  window.attachedText = att;
  const box = document.getElementById('textAttachment');
  const nameEl = document.getElementById('textAttachName');
  if (box && nameEl) {
   nameEl.textContent = `${att.name} (${(att.size / 1024).toFixed(1)} KiB)`;
   box.hidden = false;
  }
 }

 window.removeTextAttachment = function removeTextAttachment() {
  window.textAttachGen++;
  window.attachedText = null;
  const box = document.getElementById('textAttachment');
  if (box) box.hidden = true;
 };

 window.restoreTextAttachment = function restoreTextAttachment(att) {
  if (!att) return;
  window.textAttachGen++;
  applyTextAttachment(att);
 };

 function mk(tag, cls, text) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text !== undefined) n.textContent = text;
  return n;
 }

 function appendInline(parent, text) {
  const re = /(`[^`\n]+`|\*\*[^*\n]+\*\*|\*[^*\n]+\*)/g;
  let last = 0, m;
  while ((m = re.exec(text)) !== null) {
   if (m.index > last) parent.append(document.createTextNode(text.slice(last, m.index)));
   const tok = m[0];
   if (tok.startsWith('`')) parent.append(mk('code', 'md-inline', tok.slice(1, -1)));
   else if (tok.startsWith('**')) parent.append(mk('strong', '', tok.slice(2, -2)));
   else parent.append(mk('em', '', tok.slice(1, -1)));
   last = re.lastIndex;
  }
  if (last < text.length) parent.append(document.createTextNode(text.slice(last)));
 }

 function highlightCode(codeEl, raw) {
  const re = /(#[^\n]*|\/\/[^\n]*|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|\b(?:def|class|return|import|from|if|elif|else|for|while|try|except|finally|with|as|async|await|function|const|let|var|true|false|null|None|True|False|SELECT|FROM|WHERE)\b|\b\d+(?:\.\d+)?\b)/g;
  let last = 0, m;
  while ((m = re.exec(raw)) !== null) {
   if (m.index > last) codeEl.append(document.createTextNode(raw.slice(last, m.index)));
   const tok = m[0];
   let cls = 'tok-kw';
   if (tok.startsWith('#') || tok.startsWith('//')) cls = 'tok-com';
   else if (tok.startsWith('"') || tok.startsWith("'")) cls = 'tok-str';
   else if (/^\d/.test(tok)) cls = 'tok-num';
   codeEl.append(mk('span', cls, tok));
   last = re.lastIndex;
  }
  if (last < raw.length) codeEl.append(document.createTextNode(raw.slice(last)));
 }

 function makeCodeBlock(lang, rawCode, closed) {
  const wrap = mk('div', 'md-code');
  const head = mk('div', 'md-code-head');
  head.append(mk('span', 'md-lang', (lang || 'code') + (closed ? '' : ' · 输入中')));
  const copyBtn = mk('button', 'plain md-copy', '复制');
  copyBtn.type = 'button';
  copyBtn.onclick = async () => {
   try {
    await navigator.clipboard.writeText(rawCode);
    copyBtn.textContent = '已复制';
    setTimeout(() => { copyBtn.textContent = '复制'; }, 1200);
   } catch (_) {
    copyBtn.textContent = '复制失败';
   }
  };
  head.append(copyBtn);
  const pre = mk('pre');
  const code = mk('code');
  highlightCode(code, rawCode);
  pre.append(code);
  wrap.append(head, pre);
  return wrap;
 }

 window.renderMarkdown = function renderMarkdown(text) {
  const frag = document.createDocumentFragment();
  const lines = String(text || '').replace(/\r\n/g, '\n').split('\n');
  let i = 0;
  while (i < lines.length) {
   const prevI = i;
   const line = lines[i];
   const fence = line.match(/^```\s*(.*)$/);
   if (fence) {
    const lang = (fence[1].trim().split(/\s+/)[0]) || '';
    const buf = [];
    i++;
    let closed = false;
    while (i < lines.length) {
     if (/^```\s*$/.test(lines[i])) { closed = true; i++; break; }
     buf.push(lines[i]);
     i++;
    }
    frag.append(makeCodeBlock(lang, buf.join('\n'), closed));
    continue;
   }
   const hd = line.match(/^(#{1,6})\s+(.+)$/);
   if (hd) {
    const h = mk('h' + Math.min(6, hd[1].length), 'md-h');
    appendInline(h, hd[2]);
    frag.append(h);
    i++;
    continue;
   }
   if (line.includes('|') && i + 1 < lines.length && /^\s*\|?[\s:-]+\|[\s|:-]*$/.test(lines[i + 1])) {
    const parseRow = r => r.replace(/^\s*\||\|\s*$/g, '').split('|').map(c => c.trim());
    const table = mk('table', 'md-table');
    const thead = table.createTHead().insertRow();
    for (const cell of parseRow(line)) { const th = mk('th'); appendInline(th, cell); thead.append(th); }
    i += 2;
    const tbody = table.createTBody();
    while (i < lines.length && lines[i].includes('|') && lines[i].trim()) {
     const tr = tbody.insertRow();
     for (const cell of parseRow(lines[i])) { const td = tr.insertCell(); appendInline(td, cell); }
     i++;
    }
    frag.append(table);
    continue;
   }
   if (/^\s*[-*]\s+/.test(line)) {
    const ul = mk('ul', 'md-list');
    while (i < lines.length && /^\s*[-*]\s+/.test(lines[i])) {
     const li = mk('li');
     appendInline(li, lines[i].replace(/^\s*[-*]\s+/, ''));
     ul.append(li);
     i++;
    }
    frag.append(ul);
    continue;
   }
   if (/^\s*\d+\.\s+/.test(line)) {
    const ol = mk('ol', 'md-list');
    while (i < lines.length && /^\s*\d+\.\s+/.test(lines[i])) {
     const li = mk('li');
     appendInline(li, lines[i].replace(/^\s*\d+\.\s+/, ''));
     ol.append(li);
     i++;
    }
    frag.append(ol);
    continue;
   }
   if (/^>\s?/.test(line)) {
    const bq = mk('blockquote', 'md-quote');
    const qbuf = [];
    while (i < lines.length && /^>\s?/.test(lines[i])) {
     qbuf.push(lines[i].replace(/^>\s?/, ''));
     i++;
    }
    appendInline(bq, qbuf.join('\n'));
    frag.append(bq);
    continue;
   }
   if (!line.trim()) { i++; continue; }
   const p = mk('p', 'md-p');
   const pbuf = [];
   while (
    i < lines.length &&
    lines[i].trim() &&
    !/^(```|#{1,6}\s|>\s?|\s*[-*]\s+|\s*\d+\.\s+)/.test(lines[i]) &&
    !(lines[i].includes('|') && i + 1 < lines.length && /^\s*\|?[\s:-]+\|[\s|:-]*$/.test(lines[i + 1]))
   ) {
    pbuf.push(lines[i]);
    i++;
   }
   if (i === prevI) {
    pbuf.push(lines[i]);
    i++;
   }
   appendInline(p, pbuf.join('\n'));
   frag.append(p);
  }
  return frag;
 };

 window.renderChatTrace = function renderChatTrace(trace, opts = {}) {
  const t = trace || {};
  const committed = !!opts.committed;
  const traceKey = opts.traceKey || (committed ? 'chat:committed' : 'chat:live');
  const det = mk('details', 'chat-trace');
  det.dataset.tlKey = traceKey;
  det.open = tlState.openMap.get(traceKey) === true;
  det.addEventListener('toggle', () => {
   tlState.openMap.set(traceKey, det.open);
  });
  const turns = Array.isArray(t.turns) ? t.turns : [];
  let toolCount = 0;
  for (const tr of turns) toolCount += (tr.results || []).length;
  if (!toolCount && t.tools) toolCount = Number(t.tools || 0);
  const rounds = Number(t.rounds || turns.length || 0);
  const sec = Math.floor(t.seconds || 0);
  const sum = mk('summary');
  sum.append(mk('span', 'ct-badge' + (committed ? '' : ' live'), committed ? 'Chat（工具）' : 'Chat（工具）中'));
  let sumText = committed
   ? `已探查 ${rounds} 轮 · ${toolCount} 次只读调用` + (sec ? ` · ${sec}s` : '')
   : `${t.stage || ('第 ' + (t.round || 1) + ' 轮')} · ${toolCount} 次只读调用` + (t.pending?.name ? ` · ${t.pending.name}` : '');
  sum.append(mk('span', 'ct-summary', sumText), mk('span', 'tl-chev', '›'));
  det.append(sum);

  const stepsBox = mk('div', 'ct-steps');
  const reasoningQueue = (Array.isArray(t.reasoningSteps) ? t.reasoningSteps : [])
   .filter(r => r && r.reasoning)
   .map((r, idx) => ({ ...r, _idx: idx, _used: false }));
  const appendReasoningNode = rs => {
   stepsBox.append(createTimelineNode({
    key: `${traceKey}:reason:r${rs.round ?? 0}:${rs._idx}`,
    iconCls: 'think',
    iconChar: '•',
    title: `第 ${rs.round || '?'} 轮思考 · ${rs.reasoning.length} 字`,
    hint: rs.action || '',
    bodyText: rs.reasoning,
   }));
  };
  turns.forEach((turn, ti) => {
   const rnd = turn.round || (ti + 1);
   for (const rs of reasoningQueue) {
    if (!rs._used && (rs.round || 0) <= rnd) {
     rs._used = true;
     appendReasoningNode(rs);
    }
   }
   const results = Array.isArray(turn.results) ? turn.results : [];
   const tcs = Array.isArray(turn.assistant?.tool_calls) ? turn.assistant.tool_calls : [];
   if (turn.feedback && !results.length) {
    stepsBox.append(createTimelineNode({
     key: `${traceKey}:err:${ti}`,
     iconCls: 'warn',
     iconChar: '!',
     title: `第 ${rnd} 轮调整 · ${oneLine(turn.assistant?.content || turn.feedback, 46)}`,
     hint: `第 ${rnd} 轮`,
     bodyText: [turn.assistant?.content, turn.feedback].filter(Boolean).join('\n\n'),
    }));
    return;
   }
   results.forEach((res, ri) => {
    const tc = tcs.find(c => c.id && c.id === res.tool_call_id) || tcs[ri] || null;
    const argsObj = parseToolArgs(tc, res);
    const info = describeToolStep(res, argsObj);
    const hints = [`第 ${rnd} 轮`, ...info.hints];
    stepsBox.append(createTimelineNode({
     key: `${traceKey}:t:${ti}:${res.tool_call_id || ri}`,
     iconCls: info.iconCls,
     iconChar: info.iconChar,
     title: info.title,
     hint: hints.join(' · '),
     bodyText: formatStepBody(argsObj, tc, res),
    }));
   });
  });
  for (const rs of reasoningQueue) {
   if (!rs._used) {
    rs._used = true;
    appendReasoningNode(rs);
   }
  }
  if (!committed) {
   const liveReason = String(opts.partialReasoning || '');
   const lastRecorded = reasoningQueue.length ? reasoningQueue[reasoningQueue.length - 1].reasoning : '';
   if (liveReason && liveReason !== lastRecorded) {
    stepsBox.append(createTimelineNode({
     key: `${traceKey}:live-reason`,
     iconCls: 'pending',
     iconChar: '⏳',
     title: `正在思考 · ${liveReason.length} 字…`,
     hint: `第 ${t.round || 1} 轮`,
     bodyText: liveReason,
    }));
   }
   if (t.pending) {
    stepsBox.append(createTimelineNode({
     key: `${traceKey}:live-pending`,
     iconCls: 'pending',
     iconChar: '⏳',
     title: `正在执行 ${t.pending.name || '工具'}…`,
     hint: `第 ${t.round || 1} 轮`,
     bodyText: typeof t.pending.args === 'string' ? t.pending.args : JSON.stringify(t.pending.args || t.pending, null, 2),
    }));
   }
  }
  det.append(stepsBox);
  return det;
 };

 window.renderAssistantBubble = function renderAssistantBubble(row, extraCls) {
  const bubble = mk('div', 'bubble assistant' + (extraCls ? ' ' + extraCls : ''));
  const trace = row.taskTrace || row.task;
  if (trace && typeof window.renderTaskTimeline === 'function') {
   bubble.append(window.renderTaskTimeline(trace, {
    committed: !!row.taskTrace,
    liveProgress: row.liveProgress,
    toolStream: row.toolStream,
    partialReasoning: row.partialReasoning,
    busy: !!row.busy,
   }));
  } else {
   const chatTrace = row.chatTrace || row.chatProgress;
   if (chatTrace && typeof window.renderChatTrace === 'function') {
    bubble.append(window.renderChatTrace(chatTrace, {
     committed: !!row.chatTrace,
     busy: !!row.busy,
     traceKey: row.traceKey,
     partialReasoning: row.reasoning || row.partialReasoning || '',
    }));
   }
   if (row.reasoning && row.reasoning.trim() && (row.chatTrace || !row.chatProgress)) {
    const det = mk('details', 'reasoning-card');
    det.append(mk('summary', '', '推理过程'), mk('pre', '', row.reasoning));
    bubble.append(det);
   }
  }
  const hasAnswer = !!(row.content && String(row.content).trim());
  if (hasAnswer || !trace) {
   const body = mk('div', 'md-body');
   body.append(window.renderMarkdown(row.content || ''));
   bubble.append(body);
  }
  return bubble;
 };

 window.renderToolEvent = function renderToolEvent(e, isLast) {
  const box = mk('details', 'tool-card');
  box.open = !!isLast;
  const dur = e.durationMs != null ? ` · ${e.durationMs} ms` : '';
  const statusCls = ({
   '已完成': 'ok',
   '人工拒绝': 'deny',
   '模型拒绝': 'deny',
   '失败': 'err',
   '已中止': 'err',
  })[e.status] || 'pending';
  const sum = mk('summary');
  sum.append(mk('span', 'tool-badge ' + statusCls, e.status), document.createTextNode(` ${e.name} · ${e.mode}${dur}`));
  box.append(sum);
  const srcLabel = e.reviewSource === 'rule' ? '规则预检' : e.reviewSource === 'model' ? '模型审核' : e.reviewSource === 'human' ? '人工确认' : '';
  const codeLabel = e.reviewCode ? `[${e.reviewCode}]` : '';
  const revLabel = e.reviewer ? (e.reviewer === 'policy-engine' ? '策略引擎' : '审核模型 ' + e.reviewer) : '';
  const metaParts = [e.scope, srcLabel, codeLabel, revLabel, e.reviewSuggestion ? '建议 ' + e.reviewSuggestion : ''].filter(Boolean);
  if (metaParts.length) box.append(mk('small', '', metaParts.join(' · ')));
  if (e.note) box.append(mk('div', 'tool-note', e.note));
  const argText = e.name === 'terminal' ? e.args?.command : JSON.stringify(e.args, null, 2);
  box.append(mk('pre', '', argText || ''));
  if (e.output) {
   box.append(mk('pre', e.status === '已中止' ? 'tool-err' : '', e.output));
   const copyOut = mk('button', 'plain', `复制原始输出 (${e.output.length} 字)`);
   copyOut.type = 'button';
   copyOut.style.fontSize = '11px';
   copyOut.onclick = async () => {
    try {
     await navigator.clipboard.writeText(e.output);
     copyOut.textContent = '已复制';
     setTimeout(() => { copyOut.textContent = `复制原始输出 (${e.output.length} 字)`; }, 1200);
    } catch (_) {
     copyOut.textContent = '复制失败';
    }
   };
   box.append(copyOut);
  }
  return box;
 };

 function checkVisionCapability() {
  const warnEl = document.getElementById('attachWarn');
  const st = typeof s !== 'undefined' ? s : window.s;
  if (!warnEl || !st) return;
  const cfg = typeof chosen === 'function' ? chosen() : {};
  const hasImage = typeof photo !== 'undefined' ? !!photo : !!window.attachedImage;
  if (hasImage && !cfg.external && !cfg.vision) {
   warnEl.textContent = '提示：当前选中的本机模型未配置视觉投影（mmproj），无法直接发送图片，请切换视觉模型或移除图片。';
   warnEl.hidden = false;
  } else {
   warnEl.textContent = '';
   warnEl.hidden = true;
  }
 }
 window.checkVisionCapability = checkVisionCapability;

 async function handleDroppedOrPastedFile(file) {
  if (!file) return;
  if (/^image\/(png|jpeg)$/i.test(file.type) || /\.(png|jpe?g)$/i.test(file.name || '')) {
   if (file.size > MAX_IMAGE_BYTES) {
    alert(`图片超过 4 MiB 上限（当前 ${(file.size / 1048576).toFixed(2)} MiB）`);
    return;
   }
   if (typeof loadPhoto === 'function') {
    await loadPhoto(file);
    checkVisionCapability();
   }
   return;
  }
  if (file.type.startsWith('text/') || TEXT_EXT.test(file.name || '')) {
   if (file.size > MAX_TEXT_BYTES) {
    alert(`文本附件超过 256 KiB 上限（当前 ${(file.size / 1024).toFixed(1)} KiB）`);
    return;
   }
   const myGen = ++window.textAttachGen;
   const start = getScope();
   const text = await file.text();
   const cur = getScope();
   if (myGen !== window.textAttachGen || cur.pid !== start.pid || cur.sid !== start.sid) return;
   applyTextAttachment({ name: file.name || 'pasted.txt', size: file.size, content: text });
   return;
  }
  alert('仅支持 PNG/JPEG 图片或常见文本/代码文件');
 }

 document.addEventListener('DOMContentLoaded', () => {
  const chat = document.getElementById('chat');
  const input = document.getElementById('input');
  const rmText = document.getElementById('removeTextAttach');
  if (rmText) rmText.onclick = () => window.removeTextAttachment();

  if (chat) {
   chat.addEventListener('dragover', e => { e.preventDefault(); chat.classList.add('drag-over'); });
   chat.addEventListener('dragleave', () => chat.classList.remove('drag-over'));
   chat.addEventListener('drop', async e => {
    e.preventDefault();
    chat.classList.remove('drag-over');
    const file = e.dataTransfer?.files?.[0];
    if (file) await handleDroppedOrPastedFile(file);
   });
  }
  if (input) {
   input.addEventListener('paste', async e => {
    const items = e.clipboardData?.items || [];
    for (const item of items) {
     if (item.kind === 'file') {
      const f = item.getAsFile();
      if (f) {
       e.preventDefault();
       await handleDroppedOrPastedFile(f);
       break;
      }
     }
    }
   });
  }
 });

 const tlState = {
  openMap: new Map(),
  scrollMap: new Map(),
  guidanceDraftMap: new Map(),
  liveOpenTaskRound: null,
 };
 window._tlState = tlState;
 document.addEventListener('DOMContentLoaded', () => {
  const msgList = document.getElementById('messages');
  if (msgList) {
   msgList.addEventListener('scroll', e => {
    const key = e.target?.dataset?.scrollKey;
    if (key) tlState.scrollMap.set(key, e.target.scrollTop);
   }, true);
  }
 });

 function clipStr(text, max) {
  const s = String(text ?? '');
  return s.length > max ? s.slice(0, max) + '…' : s;
 }

 function oneLine(text, max = 64) {
  return clipStr(String(text ?? '').replace(/\s+/g, ' ').trim(), max);
 }

 function hashKey(text) {
  let h = 2166136261;
  const str = String(text || '');
  for (let i = 0; i < str.length; i++) {
   h ^= str.charCodeAt(i);
   h = Math.imul(h, 16777619);
  }
  return (h >>> 0).toString(36);
 }

 function parseToolArgs(tc, res) {
  if (res?.args && typeof res.args === 'object' && Object.keys(res.args).length) return res.args;
  const raw = tc?.function?.arguments;
  if (typeof raw === 'string' && raw.trim().startsWith('{')) {
   try { return JSON.parse(raw); } catch (_) {}
  }
  return typeof raw === 'object' && raw ? raw : {};
 }

 function describeToolStep(res, argsObj) {
  const name = res?.name || 'tool';
  const target = res?.path || argsObj?.path || '';
  const isRejected = !!res?.rejected;
  const isErr = !!(res?.isError || res?.error || res?.blocked || isRejected);
  const isWarn = !isErr && ((res?.validation && res?.passed === false) || (res?.exitCode != null && res.exitCode !== 0));
  const iconCls = isErr ? 'err' : isWarn ? 'warn' : 'ok';
  const iconChar = isErr ? '✗' : isWarn ? '!' : '✓';
  let title = '';
  const hints = [];
  const appendReviewHints = () => {
   if (res?.reviewSource === 'rule') hints.push(isRejected ? '规则预检 · 拦截' : '规则预检 · 放行');
   else if (res?.reviewSource === 'model') hints.push(isRejected ? '模型审核 · 拒绝' : '模型审核 · 允许');
   else if (res?.reviewSource === 'human') hints.push(isRejected ? '人工拒绝' : '人工确认');
   else if (isRejected) hints.push(res.rejectionStatus || '已拒绝');
   if (res?.reviewCode) hints.push(res.reviewCode);
  };
  if (isRejected) {
   const detail = name === 'terminal' ? oneLine(argsObj?.command || res?.command || target || '', 42) : (target || '');
   title = `已拒绝 ${name}` + (detail ? ` ${detail}` : '');
   appendReviewHints();
   return { iconCls, iconChar, title, hints };
  }
  if (name === 'read_file') {
   const range = res?.complete_file ? '完整文件'
    : (res?.start != null && res?.lines != null ? `L${res.start}-${res.start + res.lines - 1}` : '');
   title = (res?.cached ? '读取缓存命中 ' : '已读取 ') + (target || '文件') + (range ? ` (${range})` : '');
   if (res?.cached) hints.push('缓存');
  } else if (name === 'list_dir') {
   title = `已列出目录 ${target || '.'}`;
  } else if (name === 'search_files') {
   title = `已搜索 ${oneLine(argsObj?.query || argsObj?.pattern || target || '工作区', 42)}`;
  } else if (['write_file', 'replace_text', 'apply_patch', 'undo', 'rollback', 'restore'].includes(name)) {
   const verb = { write_file: '已写入', replace_text: '已修改', apply_patch: '已应用补丁', undo: '已撤销', rollback: '已回滚', restore: '已恢复' }[name];
   title = `${verb} ${target || '文件'}`;
  } else if (name === 'terminal') {
   const cmd = oneLine(argsObj?.command || res?.command || target || '命令', 48);
   title = `${res?.validation ? '已验证' : '已运行'} ${cmd}`;
   if (res?.exitCode != null) hints.push(`退出码 ${res.exitCode}`);
   if (res?.validation) hints.push(res.passed ? '验证通过' : '验证未通过');
  } else if (name === 'progress') {
   title = oneLine(res?.summary || argsObj?.evidence || '已记录阶段进度', 56);
  } else if (name.startsWith('plugin.')) {
   title = `已调用扩展 ${name.slice(7)}`;
  } else {
   title = `已调用 ${name}` + (target ? ` ${target}` : '');
  }
  if (res?.reviewSource) appendReviewHints();
  return { iconCls, iconChar, title, hints };
 }

 function formatStepBody(argsObj, tc, res) {
  const parts = [];
  if (res?.name === 'terminal' && (argsObj?.command || res?.command)) {
   parts.push('$ ' + (argsObj?.command || res?.command));
  } else if (argsObj && Object.keys(argsObj).length) {
   parts.push(JSON.stringify(argsObj, null, 2));
  } else if (tc?.function?.arguments) {
   parts.push(String(tc.function.arguments));
  }
  const out = res?.content || res?.output || res?.summary || '';
  if (out) parts.push(String(out));
  return parts.join('\n\n');
 }

 function createTimelineNode({ key, iconCls, iconChar, title, hint, bodyText, bodyElement, liveRound, liveTaskKey }) {
  const det = mk('details', 'tl-node');
  det.dataset.tlKey = key;
  det.open = tlState.openMap.get(key) === true;
  det.addEventListener('toggle', () => {
   tlState.openMap.set(key, det.open);
   if (liveTaskKey && liveRound != null) {
    tlState.liveOpenTaskRound = det.open ? { taskKey: liveTaskKey, round: Number(liveRound) } : null;
   }
   const tl = det.closest('.task-timeline');
   const btn = tl?.querySelector('.tl-toggle-all');
   if (btn && tl) {
    const allOpen = [...tl.querySelectorAll('.tl-node[data-tl-key]')].every(d => d.open);
    btn.textContent = allOpen ? '全部收起' : '全部展开';
   }
  });
  const sum = mk('summary');
  sum.append(
   mk('span', 'tl-icon ' + iconCls, iconChar),
   mk('span', 'tl-title', title),
  );
  if (hint) sum.append(mk('span', 'tl-hint', hint));
  sum.append(mk('span', 'tl-chev', '›'));
  const body = mk('div', 'tl-body');
  body.dataset.scrollKey = key + ':body';
  if (bodyElement) body.append(bodyElement);
  else body.append(mk('pre', '', bodyText || '（无详细输出）'));
  det.append(sum, body);
  return det;
 }

 function isUnlimitedLimits(lim) {
  return !!(lim && ['rounds', 'tools', 'seconds', 'tokens'].every(k => Number(lim[k] || 0) <= 0));
 }

 window.formatTaskBudgetSummary = function formatTaskBudgetSummary(t) {
  const lim = t?.limits || {};
  const fmt = (used, max, unit) => (Number(max) > 0 ? `${used}/${max} ${unit}` : `${used} ${unit}`);
  const r = fmt(t?.rounds || 0, lim.rounds, '轮');
  const tl = fmt(t?.tools || 0, lim.tools, '工具');
  const tokUsed = t?.tokens || 0;
  const tokStr = (t?.estimated ? '约 ' : '') + (Number(lim.tokens) > 0 ? `${tokUsed}/${lim.tokens}` : `${tokUsed}`) + ' tokens';
  return `${r} · ${tl} · ${tokStr}${isUnlimitedLimits(lim) ? '（不限）' : ''}`;
 };

 window.renderTaskUserBubble = function renderTaskUserBubble(row, extraCls = '') {
  const text = String(row?.content ?? '');
  const notes = Array.isArray(row?.notes) ? row.notes : [];
  const lineCount = text ? text.split(/\r?\n/).length : 0;
  const charCount = text.length;
  const shouldFold = !!(row?.isTaskCard && (lineCount > 6 || charCount > 320)) || lineCount > 6 || charCount > 320;
  if (!shouldFold && !notes.length) {
   return mk('div', 'bubble user' + (extraCls ? ' ' + extraCls : ''), text);
  }
  const bubble = mk('div', 'bubble user' + (shouldFold ? ' has-task-card' : '') + (extraCls ? ' ' + extraCls : ''));
  if (shouldFold) {
   const key = `user:${row?.taskId || hashKey(text)}`;
   const firstNonEmpty = text.split(/\r?\n/).find(l => l.trim()) || text;
   const title = oneLine(firstNonEmpty.replace(/^#+\s*/, ''), 56);
   const isOpen = tlState.openMap.get(key) === true;
   const head = mk('div', 'task-user-head');
   const toggle = mk('button', 'task-user-toggle', isOpen ? '收起' : '展开任务卡');
   toggle.type = 'button';
   const body = mk('div', 'task-user-body', text);
   body.hidden = !isOpen;
   body.dataset.scrollKey = key + ':body';
   toggle.onclick = () => {
    const next = !(tlState.openMap.get(key) === true);
    tlState.openMap.set(key, next);
    body.hidden = !next;
    toggle.textContent = next ? '收起' : '展开任务卡';
   };
   head.append(
    mk('span', 'task-user-badge', row?.isTaskCard ? '任务卡' : '长文本'),
    mk('span', 'task-user-title', title || '任务目标'),
    mk('span', 'task-user-meta', `${lineCount} 行 · ${charCount} 字`),
    toggle,
   );
   bubble.append(head, body);
  } else {
   bubble.append(document.createTextNode(text));
  }
  if (notes.length) {
   const nBox = mk('div', 'task-user-notes');
   for (const n of notes) nBox.append(mk('div', 'task-user-note', '补充指令：' + n));
   bubble.append(nBox);
  }
  return bubble;
 };

 window.renderTaskTimeline = function renderTaskTimeline(task, opts = {}) {
  const t = task || {};
  const taskKey = t.id || t.taskId || 'live';
  const status = t.status || (opts.committed ? '已完成' : '执行中');
  const isLive = status === '执行中';
  const isPaused = status === '已暂停';
  const isCancelled = status === '已取消';
  const lp = opts.liveProgress || t.liveProgress || null;

  const wrap = mk('div', 'task-timeline');
  wrap.dataset.taskId = taskKey;

  const header = mk('div', 'tl-header');
  const statusCls = isLive ? 'running' : isPaused ? 'paused' : isCancelled ? 'cancelled' : 'done';
  const badge = mk('span', 'tl-status ' + statusCls, status);

  const turns = Array.isArray(t.turns) ? t.turns : [];
  let toolCount = 0;
  for (const turn of turns) toolCount += (turn.results || []).length;
  if (!toolCount && Array.isArray(t.log)) toolCount = t.log.length;
  if (!toolCount && t.tools) toolCount = t.tools;

  const sec = Math.floor(t.seconds || lp?.stageSeconds || 0);
  const allUnlim = isUnlimitedLimits(t.limits);
  const summaryParts = [];
  if (isLive) {
   summaryParts.push(lp?.stage || '执行中');
   if (t.rounds) summaryParts.push(`第 ${t.rounds} 轮`);
   summaryParts.push(`${sec}s`);
   if (lp?.sinceLastOutputSeconds != null) summaryParts.push(`距最近输出 ${Number(lp.sinceLastOutputSeconds).toFixed(1)}s`);
   else if (lp?.telemetryNote) summaryParts.push(lp.telemetryNote);
  } else {
   summaryParts.push(`已工作 ${sec}s`);
   summaryParts.push(`${t.rounds || 0} 轮`);
   summaryParts.push(`调用 ${toolCount} 个工具`);
   if (t.tokens) summaryParts.push(`${t.estimated ? '约 ' : ''}${t.tokens} tokens`);
   if (allUnlim) summaryParts.push('不限');
  }
  const summaryEl = mk('span', 'tl-summary', summaryParts.join(' · '));

  const actions = mk('div', 'tl-actions');
  const toggleAllBtn = mk('button', 'tl-btn tl-toggle-all', '全部展开');
  toggleAllBtn.type = 'button';
  toggleAllBtn.onclick = () => {
   const nodes = [...wrap.querySelectorAll('.tl-node[data-tl-key]')];
   const allOpen = nodes.length > 0 && nodes.every(d => d.open);
   const next = !allOpen;
   for (const d of nodes) {
    d.open = next;
    tlState.openMap.set(d.dataset.tlKey, next);
   }
   toggleAllBtn.textContent = next ? '全部收起' : '全部展开';
  };
  actions.append(toggleAllBtn);
  if (isLive && typeof window.taskControl === 'function') {
   const pauseBtn = mk('button', 'tl-btn', t.pause ? '正在暂停…' : '暂停');
   pauseBtn.type = 'button';
   pauseBtn.disabled = !!t.pause;
   pauseBtn.onclick = () => window.taskControl('pause');
   actions.append(pauseBtn);
  }
  header.append(badge, summaryEl, actions);
  wrap.append(header);

  const stepsBox = mk('div', 'tl-steps');

  // Optional Plan checklist
  if (Array.isArray(t.plan) && t.plan.length) {
   const planList = mk('ol', 'tl-plan-list');
   const doneCnt = Number(t.done || 0);
   t.plan.forEach((step, idx) => {
    const cls = idx < doneCnt ? 'tl-plan-item done' : (idx === doneCnt && isLive ? 'tl-plan-item curr' : 'tl-plan-item');
    planList.append(mk('li', cls, (idx < doneCnt ? '✓ ' : '') + step));
   });
   stepsBox.append(createTimelineNode({
    key: `${taskKey}:plan`,
    iconCls: doneCnt >= t.plan.length ? 'ok' : 'pending',
    iconChar: doneCnt >= t.plan.length ? '✓' : '•',
    title: `执行计划 (${doneCnt}/${t.plan.length})`,
    hint: t.plan[doneCnt] ? oneLine(t.plan[doneCnt], 32) : '全部完成',
    bodyElement: planList,
   }));
  }

  // Chronological turns & reasoning steps
  const reasoningQueue = (Array.isArray(t.reasoningSteps) ? t.reasoningSteps : [])
   .filter(r => r && r.reasoning)
   .map((r, idx) => ({ ...r, _idx: idx, _used: false }));

  const appendReasoningNode = rs => {
   const nodeKey = `${taskKey}:reason:r${rs.round ?? 0}:${rs._idx}`;
   if (!tlState.openMap.has(nodeKey) && tlState.liveOpenTaskRound?.taskKey === taskKey && Number(rs.round || 0) >= tlState.liveOpenTaskRound.round) {
    tlState.openMap.set(nodeKey, true);
    tlState.liveOpenTaskRound = null;
   }
   stepsBox.append(createTimelineNode({
    key: nodeKey,
    iconCls: 'think',
    iconChar: '•',
    title: `第 ${rs.round || '?'} 轮思考 · ${rs.reasoning.length} 字`,
    hint: rs.action || '',
    bodyText: rs.reasoning,
   }));
  };

  if (turns.length) {
   turns.forEach((turn, ti) => {
    const rnd = turn.round || (ti + 1);
    for (const rs of reasoningQueue) {
     if (!rs._used && (rs.round || 0) <= rnd) {
      rs._used = true;
      appendReasoningNode(rs);
     }
    }
    const results = Array.isArray(turn.results) ? turn.results : [];
    const tcs = Array.isArray(turn.assistant?.tool_calls) ? turn.assistant.tool_calls : [];
    if (turn.feedback && !results.length) {
     stepsBox.append(createTimelineNode({
      key: `${taskKey}:err:${ti}`,
      iconCls: 'warn',
      iconChar: '!',
      title: `第 ${rnd} 轮调整 · ${oneLine(turn.assistant?.content || turn.feedback, 46)}`,
      hint: `第 ${rnd} 轮`,
      bodyText: [turn.assistant?.content, turn.feedback].filter(Boolean).join('\n\n'),
     }));
     return;
    }
    results.forEach((res, ri) => {
     const tc = tcs.find(c => c.id && c.id === res.tool_call_id) || tcs[ri] || null;
     const argsObj = parseToolArgs(tc, res);
     const info = describeToolStep(res, argsObj);
     const hints = [`第 ${rnd} 轮`, ...info.hints];
     const stepKey = `${taskKey}:turn:${ti}:${res.tool_call_id || ri}`;
     stepsBox.append(createTimelineNode({
      key: stepKey,
      iconCls: info.iconCls,
      iconChar: info.iconChar,
      title: info.title,
      hint: hints.join(' · '),
      bodyText: formatStepBody(argsObj, tc, res),
     }));
    });
   });
   for (const rs of reasoningQueue) {
    if (!rs._used) {
     rs._used = true;
     appendReasoningNode(rs);
    }
   }
  } else {
   // Legacy log fallback + any reasoningSteps
   for (const rs of reasoningQueue) {
    rs._used = true;
    appendReasoningNode(rs);
   }
   const logs = Array.isArray(t.log) ? t.log : [];
   logs.forEach((entry, li) => {
    if (entry.error && !entry.name) {
     stepsBox.append(createTimelineNode({
      key: `${taskKey}:logerr:${li}`,
      iconCls: 'err',
      iconChar: '✗',
      title: `错误 · ${oneLine(entry.error, 48)}`,
      hint: entry.round ? `第 ${entry.round} 轮` : '',
      bodyText: String(entry.error),
     }));
     return;
    }
    const argsObj = typeof entry.args === 'object' && entry.args ? entry.args : (entry.command ? { command: entry.command } : (entry.path ? { path: entry.path } : {}));
    const res = {
     name: entry.name || 'tool',
     path: entry.path || '',
     start: entry.start,
     lines: entry.lines,
     cached: !!entry.cached,
     validation: !!entry.validation,
     exitCode: entry.exitCode,
     passed: entry.passed,
     isError: !!entry.error,
     complete_file: !!entry.complete_file,
     output: entry.output || entry.error || entry.evidence || '',
    };
    const info = describeToolStep(res, argsObj);
    const hints = [entry.round ? `第 ${entry.round} 轮` : '', ...info.hints].filter(Boolean);
    stepsBox.append(createTimelineNode({
     key: `${taskKey}:log:${li}`,
     iconCls: info.iconCls,
     iconChar: info.iconChar,
     title: info.title,
     hint: hints.join(' · '),
     bodyText: formatStepBody(argsObj, null, res) || JSON.stringify(entry, null, 2),
    }));
   });
  }

  // Handoff summary node
  if (t.handoffSummary && typeof t.handoffSummary === 'object') {
   const hs = t.handoffSummary;
   const lines = [];
   if (hs.currentProgress) lines.push(`当前进展：${hs.currentProgress}`);
   if (hs.modifiedFiles?.length) lines.push(`已修改文件：${hs.modifiedFiles.join(', ')}`);
   if (hs.latestValidation) lines.push(`最近验证：${hs.latestValidation}`);
   if (hs.nextSteps?.length) lines.push(`后续步骤：\n- ${hs.nextSteps.join('\n- ')}`);
   if (hs.avoidRepeat?.length) lines.push(`避免重复：\n- ${hs.avoidRepeat.join('\n- ')}`);
   if (hs.summary) lines.push(`摘要：${hs.summary}`);
   stepsBox.append(createTimelineNode({
    key: `${taskKey}:handoff`,
    iconCls: 'handoff',
    iconChar: '⇄',
    title: '已整理交接摘要',
    hint: hs.modifiedFiles?.length ? `${hs.modifiedFiles.length} 个文件` : '',
    bodyText: lines.join('\n\n'),
   }));
  }

  // Live running steps
  if (isLive) {
   const liveReason = String(opts.partialReasoning || t.stepReasoning || '');
   const lastRecorded = reasoningQueue.length ? reasoningQueue[reasoningQueue.length - 1].reasoning : '';
   if (liveReason && liveReason !== lastRecorded) {
    stepsBox.append(createTimelineNode({
     key: `${taskKey}:live-reason`,
     iconCls: 'pending',
     iconChar: '⏳',
     title: `正在思考 · ${liveReason.length} 字…`,
     hint: `第 ${t.rounds || 1} 轮`,
     bodyText: liveReason,
     liveRound: t.rounds || 1,
     liveTaskKey: taskKey,
    }));
   }
   if (opts.toolStream) {
    stepsBox.append(createTimelineNode({
     key: `${taskKey}:live-toolstream`,
     iconCls: 'pending',
     iconChar: '⏳',
     title: '正在生成下一步操作…',
     hint: lp?.stage || '生成中',
     bodyText: String(opts.toolStream),
    }));
   }
   if (t.pending) {
    stepsBox.append(createTimelineNode({
     key: `${taskKey}:live-pending`,
     iconCls: 'pending',
     iconChar: '⏳',
     title: `正在执行 ${t.pending.name || '工具'}…`,
     hint: lp?.pendingAction ? oneLine(lp.pendingAction, 36) : '',
     bodyText: typeof t.pending.args === 'string' ? t.pending.args : JSON.stringify(t.pending.args || t.pending, null, 2),
    }));
   }
  }

  if (stepsBox.childElementCount) {
   const allOpen = [...stepsBox.querySelectorAll('.tl-node[data-tl-key]')].every(d => d.open);
   toggleAllBtn.textContent = allOpen ? '全部收起' : '全部展开';
   wrap.append(stepsBox);
  } else {
   toggleAllBtn.hidden = true;
   if (isLive) wrap.append(mk('div', 'tl-live-note', lp?.stage || '正在准备执行步骤…'));
  }

  if (isLive && lp) {
   if (lp.stalled) {
    wrap.append(mk('div', 'tl-live-note', `停滞提示：已 ${Math.floor(lp.stallSeconds ?? lp.sinceLastOutputSeconds ?? lp.stageSeconds ?? 0)}s 未收到新输出`));
   } else if (!lp.telemetryAvailable && lp.stageCode === 'waiting_response') {
    wrap.append(mk('div', 'tl-live-note', lp.telemetryNote || '等待后端响应'));
   }
  }

  // Inline Pause Controls inside timeline
  if (isPaused) {
   const st = typeof s !== 'undefined' ? s : window.s;
   const lim = t.limits || { rounds: 16, tools: 12, seconds: 600, tokens: 48000 };
   const pCard = mk('div', 'tl-pause-inline');
   pCard.dataset.taskId = taskKey;
   pCard.dataset.sessionId = st?.sessionId || '';
   const topRow = mk('div', 'row');
   topRow.style.marginTop = '0';
   const metaEl = mk('b', '', `#${taskKey} · ${t.mode || 'human'}`);
   const budgetEl = mk('small', 'push', window.formatTaskBudgetSummary(t));
   topRow.append(mk('span', 'pause-badge', '任务已暂停'), metaEl, budgetEl);
   pCard.append(topRow);
   pCard.append(mk('div', 'pause-reason', '暂停原因：' + (t.reason || '已暂停')));
   if (t.pending) {
    const pendText = typeof t.pending.args === 'string' ? t.pending.args : JSON.stringify(t.pending.args || '');
    pCard.append(mk('div', 'pause-pending', `上次操作结果未知（需核查并确认后才能继续）：${t.pending.name || ''} ${pendText}`));
   }
   const guideRow = mk('div', 'row');
   const guideInput = mk('input');
   guideInput.id = 'inlinePauseGuidance';
   guideInput.placeholder = '补充指令（下一步生效）';
   guideInput.maxLength = 2000;
   guideInput.style.flex = '1';
   guideInput.value = tlState.guidanceDraftMap.get(taskKey) || '';
   guideInput.addEventListener('input', () => tlState.guidanceDraftMap.set(taskKey, guideInput.value));
   const injectBtn = mk('button', '', '补充指令');
   injectBtn.type = 'button';
   injectBtn.id = 'inlinePauseInject';
   injectBtn.disabled = !!opts.busy;
   const curStateOf = () => (typeof s !== 'undefined' ? s : window.s);
   injectBtn.onclick = async () => {
    const val = guideInput.value.trim();
    if (!val) return;
    const curState = curStateOf();
    if (!curState?.task || pCard.dataset.sessionId !== curState.sessionId || pCard.dataset.taskId !== curState.task.id) {
     return alert('任务状态或会话已变化，请刷新后再操作');
    }
    await window.taskControl('inject', guideInput.value);
    tlState.guidanceDraftMap.set(taskKey, '');
    guideInput.value = '';
   };
   guideRow.append(guideInput, injectBtn);

   const actRow = mk('div', 'row');
   const resumeBtn = mk('button', 'primary', '继续执行');
   resumeBtn.type = 'button';
   resumeBtn.id = 'inlinePauseResume';
   resumeBtn.disabled = !!opts.busy;
   resumeBtn.onclick = () => window.resumePausedTask?.(pCard.dataset.sessionId, pCard.dataset.taskId);

   const cancelBtn = mk('button', '', '取消任务');
   cancelBtn.type = 'button';
   cancelBtn.id = 'inlinePauseCancel';
   cancelBtn.disabled = !!opts.busy;
   cancelBtn.onclick = () => {
    const curState = curStateOf();
    if (!curState?.task || pCard.dataset.sessionId !== curState.sessionId || pCard.dataset.taskId !== curState.task.id) {
     return alert('任务状态或会话已变化，请刷新后再操作');
    }
    if (typeof clientNotice !== 'undefined') clientNotice = '';
    window.clientNotice = '';
    window.taskControl('cancel');
   };

   const copyBtn = mk('button', '', '复制目标到草稿');
   copyBtn.type = 'button';
   copyBtn.id = 'inlinePauseCopyGoal';
   copyBtn.onclick = () => {
    const curTask = curStateOf()?.task;
    if (!curTask) return;
    const goal = [curTask.prompt, ...(curTask.notes || [])].join('\n');
    const inp = document.getElementById('input');
    if (!inp) return;
    if (inp.value.trim() && !confirm('输入框已有内容，确认用原目标覆盖当前草稿？')) return;
    inp.value = goal;
    inp.focus();
   };

   const budgetBtn = mk('button', 'plain push', '调整预算 →');
   budgetBtn.type = 'button';
   budgetBtn.id = 'inlinePauseOpenTask';
   budgetBtn.onclick = () => document.getElementById('taskTab')?.click();

   actRow.append(resumeBtn, cancelBtn, copyBtn, budgetBtn);
   pCard.append(guideRow, actRow);
   wrap.append(pCard);
  }

  return wrap;
 };

 function snapshotMessagesState(list) {
  const openUpdates = [];
  for (const d of list.querySelectorAll('details[data-tl-key]')) {
   tlState.openMap.set(d.dataset.tlKey, d.open);
   openUpdates.push(d.dataset.tlKey);
  }
  for (const sc of list.querySelectorAll('[data-scroll-key]')) {
   tlState.scrollMap.set(sc.dataset.scrollKey, sc.scrollTop);
  }
  const gInp = list.querySelector('#inlinePauseGuidance');
  let draftSnap = null;
  if (gInp) {
   const tid = gInp.closest('.tl-pause-inline')?.dataset.taskId || 'live';
   tlState.guidanceDraftMap.set(tid, gInp.value);
   draftSnap = {
    tid,
    focused: document.activeElement === gInp,
    selStart: gInp.selectionStart,
    selEnd: gInp.selectionEnd,
   };
  }
  return { openUpdates, draftSnap };
 }

 function restoreMessagesState(list, snap) {
  for (const d of list.querySelectorAll('details[data-tl-key]')) {
   if (tlState.openMap.has(d.dataset.tlKey)) {
    d.open = tlState.openMap.get(d.dataset.tlKey);
   }
  }
  for (const tl of list.querySelectorAll('.task-timeline')) {
   const btn = tl.querySelector('.tl-toggle-all');
   const nodes = [...tl.querySelectorAll('.tl-node[data-tl-key]')];
   if (btn && nodes.length) btn.textContent = nodes.every(d => d.open) ? '全部收起' : '全部展开';
  }
  for (const sc of list.querySelectorAll('[data-scroll-key]')) {
   if (tlState.scrollMap.has(sc.dataset.scrollKey)) {
    sc.scrollTop = tlState.scrollMap.get(sc.dataset.scrollKey);
   }
  }
  if (snap?.draftSnap) {
   const gInp = list.querySelector('#inlinePauseGuidance');
   if (gInp) {
    const tid = gInp.closest('.tl-pause-inline')?.dataset.taskId || snap.draftSnap.tid;
    if (tlState.guidanceDraftMap.has(tid)) gInp.value = tlState.guidanceDraftMap.get(tid);
    if (snap.draftSnap.focused) {
     try {
      gInp.focus({ preventScroll: true });
      if (snap.draftSnap.selStart != null && snap.draftSnap.selEnd != null) {
       gInp.setSelectionRange(snap.draftSnap.selStart, snap.draftSnap.selEnd);
      }
     } catch (_) {}
    }
   }
  }
 }

 window.buildMessagesRenderKey = function buildMessagesRenderKey(st, isWaiting) {
  const t = st?.task && (!st.task.sessionId || st.task.sessionId === st.sessionId) ? st.task : null;
  const taskView = t ? {
   id: t.id, status: t.status, reason: t.reason, done: t.done, rounds: t.rounds, tools: t.tools,
   tokens: t.tokens, seconds: Math.floor(t.seconds || 0), pause: t.pause, pending: t.pending,
   limits: t.limits, notes: t.notes, plan: t.plan, handoffSummary: t.handoffSummary,
   stepReasoning: t.stepReasoning, reasoningSteps: t.reasoningSteps, turns: t.turns, log: t.log,
  } : null;
  return JSON.stringify([
   st.history, st.prompt, st.partial, st.partialReasoning || '', st.exclude,
   st.chatProgress || null,
   taskView, t ? st.taskProgress : null, t ? (st.toolStream || '') : '',
   !!(st.busy || isWaiting),
  ]);
 };

 window.renderChatMessages = function renderChatMessages(list, st, isWaiting, makeTurnButtons, makeUserTurnButtons) {
  if (!list || !st) return;
  const prevScrollTop = list.scrollTop;
  const follow = list.childElementCount === 0 || (list.scrollHeight - list.scrollTop - list.clientHeight < 90);
  const snap = snapshotMessagesState(list);

  const hist = Array.isArray(st.history) ? st.history : [];
  const rows = hist.map((r, i) => {
   if (r.role === 'user' && hist[i + 1]?.role === 'assistant' && hist[i + 1]?.taskTrace) {
    return { ...r, isTaskCard: true, taskId: hist[i + 1].taskTrace.taskId || `h${i}` };
   }
   if (r.role === 'assistant' && r.chatTrace) {
    return { ...r, traceKey: `chat:${i}` };
   }
   return r;
  });

  const activeTask = st.task && (!st.task.sessionId || st.task.sessionId === st.sessionId) ? st.task : null;
  const alreadyCommitted = !!(activeTask && hist.some(m => m?.role === 'assistant' && m.taskTrace?.taskId === activeTask.id));
  const showInlineTask = !!(activeTask && !alreadyCommitted && ['执行中', '已暂停', '已取消', '已完成'].includes(activeTask.status));

  if (showInlineTask) {
   rows.push(
    { role: 'user', content: activeTask.prompt || '', notes: activeTask.notes || [], isTaskCard: true, taskId: activeTask.id },
    {
     role: 'assistant',
     content: activeTask.status === '已完成' ? (st.partial || '') : '',
     task: activeTask,
     liveProgress: st.taskProgress || activeTask.liveProgress,
     toolStream: st.toolStream || '',
     partialReasoning: st.partialReasoning || '',
     busy: !!(st.busy || isWaiting),
    },
   );
  } else if (st.prompt) {
   rows.push(
    { role: 'user', content: st.prompt },
    { role: 'assistant', content: st.partial || '正在生成…', reasoning: st.partialReasoning || '', chatProgress: st.chatProgress || null, busy: !!(st.busy || isWaiting), traceKey: 'chat:live' },
   );
  }

  list.replaceChildren(...rows.flatMap((r, i) => {
   const bubble = r.role === 'assistant'
    ? window.renderAssistantBubble(r)
    : window.renderTaskUserBubble(r);
   if (st.exclude?.includes(Math.floor(i / 2)) && i < hist.length) bubble.style.opacity = '.58';
   if (i % 2 === 0 && i < hist.length && typeof makeUserTurnButtons === 'function') {
    const uBar = makeUserTurnButtons(Math.floor(i / 2));
    if (uBar) return [bubble, uBar];
   }
   return i % 2 && i < hist.length && typeof makeTurnButtons === 'function'
    ? [bubble, makeTurnButtons(Math.floor(i / 2))]
    : [bubble];
  }));

  if (!rows.length) {
   const tpl = document.getElementById('welcome');
   if (tpl) list.append(tpl.content.cloneNode(true));
  }

  restoreMessagesState(list, snap);
  if (follow) list.scrollTop = list.scrollHeight;
  else list.scrollTop = prevScrollTop;
 };
})();
