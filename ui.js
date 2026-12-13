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

 window.renderAssistantBubble = function renderAssistantBubble(row, extraCls) {
  const bubble = mk('div', 'bubble assistant' + (extraCls ? ' ' + extraCls : ''));
  if (row.reasoning && row.reasoning.trim()) {
   const det = mk('details', 'reasoning-card');
   det.append(mk('summary', '', '推理过程'), mk('pre', '', row.reasoning));
   bubble.append(det);
  }
  const body = mk('div', 'md-body');
  body.append(window.renderMarkdown(row.content || ''));
  bubble.append(body);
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
  const metaParts = [e.scope, e.reviewer ? '审核模型 ' + e.reviewer : ''].filter(Boolean);
  if (metaParts.length) box.append(mk('small', '', metaParts.join(' · ')));
  if (e.note) box.append(mk('div', 'tool-note', e.note));
  const argText = e.name === 'terminal' ? e.args?.command : JSON.stringify(e.args, null, 2);
  box.append(mk('pre', '', argText || ''));
  if (e.output) box.append(mk('pre', e.status === '已中止' ? 'tool-err' : '', e.output));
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
})();
