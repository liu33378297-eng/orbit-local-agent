/* Theme, resizable layout, dedicated settings view, and shortcut manager. */
(function () {
 const THEME_KEY = 'orbit.theme';
 const LAYOUT_KEY = 'orbit.layout';
 const SHORTCUT_KEY = 'orbit.shortcuts';
 const DEFAULT_LAYOUT = { left: 260, right: 325 };
 const DEFAULT_SHORTCUTS = {
  sendMode: 'enter',
  openSettings: 'Ctrl+,',
  newThread: 'Alt+N',
  toggleContext: 'Alt+K',
  focusInput: 'Alt+I',
 };
 const SECTION_TITLES = {
  general: '通用与项目',
  memory: '记忆与上下文',
  skills: '技能与插件',
  mcp: 'MCP 服务',
  model: '模型与运行配置',
  bench: '性能对比',
 };

 function readJson(key, fallback) {
  try {
   const raw = localStorage.getItem(key);
   return raw ? { ...fallback, ...JSON.parse(raw) } : { ...fallback };
  } catch (_) {
   return { ...fallback };
  }
 }

 function writeJson(key, val) {
  try { localStorage.setItem(key, JSON.stringify(val)); } catch (_) {}
 }

 function applyTheme(mode) {
  const m = ['light', 'dark', 'system'].includes(mode) ? mode : 'dark';
  try { localStorage.setItem(THEME_KEY, m); } catch (_) {}
  const prefersDark = typeof matchMedia === 'function' && matchMedia('(prefers-color-scheme: dark)').matches;
  const effective = m === 'system' ? (prefersDark ? 'dark' : 'light') : m;
  document.documentElement.dataset.theme = effective;
  const sel = document.getElementById('themeSelect');
  if (sel) sel.value = m;
  return effective;
 }
 window.applyTheme = applyTheme;

 function getLayout() {
  const l = readJson(LAYOUT_KEY, DEFAULT_LAYOUT);
  return {
   left: Math.max(200, Math.min(460, Number(l.left) || DEFAULT_LAYOUT.left)),
   right: Math.max(240, Math.min(520, Number(l.right) || DEFAULT_LAYOUT.right)),
  };
 }

 function applyLayout(layout) {
  const l = {
   left: Math.max(200, Math.min(460, Number(layout.left) || DEFAULT_LAYOUT.left)),
   right: Math.max(240, Math.min(520, Number(layout.right) || DEFAULT_LAYOUT.right)),
  };
  document.documentElement.style.setProperty('--left-w', l.left + 'px');
  document.documentElement.style.setProperty('--right-w', l.right + 'px');
  writeJson(LAYOUT_KEY, l);
  const info = document.getElementById('layoutInfo');
  if (info) info.textContent = `侧栏宽度 ${l.left}px`;
  return l;
 }
 window.applyLayout = applyLayout;

 function resetLayout() {
  const chatView = document.getElementById('chatView');
  if (chatView) chatView.classList.remove('sidebar-collapsed');
  return applyLayout({ ...DEFAULT_LAYOUT });
 }
 window.resetLayout = resetLayout;

 function normalizeCombo(e) {
  const parts = [];
  if (e.ctrlKey) parts.push('Ctrl');
  if (e.altKey) parts.push('Alt');
  if (e.shiftKey) parts.push('Shift');
  const k = e.key === ',' ? ',' : (e.key.length === 1 ? e.key.toUpperCase() : e.key);
  if (!['Control', 'Alt', 'Shift', 'Meta'].includes(k)) parts.push(k);
  return parts.join('+');
 }

 function getShortcuts() {
  return readJson(SHORTCUT_KEY, DEFAULT_SHORTCUTS);
 }
 window.getShortcuts = getShortcuts;

 function detectShortcutConflicts(sc) {
  const keys = ['openSettings', 'newThread', 'toggleContext', 'focusInput'];
  const seen = {};
  const conflicts = [];
  for (const k of keys) {
   const v = String(sc[k] || '').trim();
   if (!v) continue;
   const norm = v.toLowerCase();
   if (seen[norm]) conflicts.push(`${seen[norm]} 与 ${k} 冲突 (${v})`);
   else seen[norm] = k;
   if (['enter', 'space', 'y', 'n', 'escape'].includes(norm)) {
    conflicts.push(`${k} 不能使用保留键 (${v})`);
   }
  }
  return conflicts;
 }
 window.detectShortcutConflicts = detectShortcutConflicts;

 function saveShortcuts(sc) {
  const conflicts = detectShortcutConflicts(sc);
  const warn = document.getElementById('shortcutConflict');
  if (warn) {
   warn.textContent = conflicts.length ? '冲突提示：' + conflicts.join('；') : '';
   warn.hidden = !conflicts.length;
  }
  if (conflicts.length) return false;
  writeJson(SHORTCUT_KEY, sc);
  return true;
 }
 window.saveShortcuts = saveShortcuts;

 function resetShortcuts() {
  writeJson(SHORTCUT_KEY, { ...DEFAULT_SHORTCUTS });
  loadSettingsIntoModal();
  const warn = document.getElementById('shortcutConflict');
  if (warn) { warn.textContent = ''; warn.hidden = true; }
  return { ...DEFAULT_SHORTCUTS };
 }
 window.resetShortcuts = resetShortcuts;

 function loadSettingsIntoModal() {
  const themeSel = document.getElementById('themeSelect');
  if (themeSel) {
   try { themeSel.value = localStorage.getItem(THEME_KEY) || 'dark'; } catch (_) { themeSel.value = 'dark'; }
  }
  applyLayout(getLayout());
  const sc = getShortcuts();
  for (const k of ['sendMode', 'openSettings', 'newThread', 'toggleContext', 'focusInput']) {
   const el = document.getElementById('sc_' + k);
   if (el) el.value = sc[k] || DEFAULT_SHORTCUTS[k];
  }
  const st = typeof s !== 'undefined' ? s : window.s;
  const proj = st?.projects?.find(p => p.id === st.projectId);
  if (st && proj) {
   const pn = document.getElementById('setProjName');
   const pf = document.getElementById('setProjFolder');
   const ps = document.getElementById('setProjSystem');
   const pa = document.getElementById('setProjAgents');
   const pid = document.getElementById('setProjScope');
   if (pn) pn.value = proj.name || '';
   if (pf) pf.value = proj.folder || '';
   if (ps) ps.value = st.system || '';
   if (pa) pa.checked = !!st.useRules;
   if (pid) pid.textContent = `当前项目：${proj.name} (${st.projectId})`;
  }
 }

 function openSettingsView(section = 'general') {
  const sec = SECTION_TITLES[section] ? section : 'general';
  const chatView = document.getElementById('chatView');
  const settingsView = document.getElementById('settingsView');
  if (chatView) chatView.hidden = true;
  if (settingsView) settingsView.hidden = false;

  const titleEl = document.getElementById('settingsTitle');
  if (titleEl) titleEl.textContent = SECTION_TITLES[sec];

  document.querySelectorAll('.set-nav-btn').forEach(btn => {
   btn.classList.toggle('active', btn.dataset.sec === sec);
  });

  const isGroup = ['memory', 'skills', 'mcp'].includes(sec);
  const secGeneral = document.getElementById('secGeneral');
  const settingsEl = document.getElementById('settings');
  const secModel = document.getElementById('secModel');
  const benchEl = document.getElementById('bench');

  if (secGeneral) secGeneral.hidden = sec !== 'general';
  if (settingsEl) settingsEl.hidden = !isGroup;
  if (secModel) secModel.hidden = sec !== 'model';
  if (benchEl) benchEl.hidden = sec !== 'bench';

  document.querySelectorAll('.set-group').forEach(grp => {
   grp.hidden = grp.dataset.group !== sec;
  });

  if (sec === 'general') loadSettingsIntoModal();
  const mainEl = document.querySelector('.settings-main');
  if (mainEl) mainEl.scrollTop = 0;
 }
 window.openSettingsView = openSettingsView;

 function closeSettingsView() {
  const chatView = document.getElementById('chatView');
  const settingsView = document.getElementById('settingsView');
  if (settingsView) settingsView.hidden = true;
  if (chatView) chatView.hidden = false;
 }
 window.closeSettingsView = closeSettingsView;

 function openSettingsModal() {
  openSettingsView('general');
 }
 window.openSettingsModal = openSettingsModal;

 function initResizer(handleId, side) {
  const handle = document.getElementById(handleId);
  if (!handle) return;
  handle.addEventListener('mousedown', e => {
   e.preventDefault();
   const startX = e.clientX;
   const startLayout = getLayout();
   const onMove = ev => {
    const dx = ev.clientX - startX;
    const next = { ...startLayout };
    if (side === 'left') next.left = startLayout.left + dx;
    else next.right = startLayout.right - dx;
    applyLayout(next);
   };
   const onUp = () => {
    document.removeEventListener('mousemove', onMove);
    document.removeEventListener('mouseup', onUp);
   };
   document.addEventListener('mousemove', onMove);
   document.addEventListener('mouseup', onUp);
  });
 }

 // Apply saved theme & layout immediately (default to dark LM Studio style)
 try { applyTheme(localStorage.getItem(THEME_KEY) || 'dark'); } catch (_) { applyTheme('dark'); }
 if (typeof matchMedia === 'function') {
  matchMedia('(prefers-color-scheme: dark)').addEventListener?.('change', () => {
   try {
    if ((localStorage.getItem(THEME_KEY) || 'dark') === 'system') applyTheme('system');
   } catch (_) {}
  });
 }

 document.addEventListener('DOMContentLoaded', () => {
  applyLayout(getLayout());
  initResizer('resizerLeft', 'left');

  const openBtn = document.getElementById('openSettingsBtn');
  if (openBtn) openBtn.onclick = () => openSettingsView('general');
  const backBtn = document.getElementById('backToChatBtn');
  if (backBtn) backBtn.onclick = closeSettingsView;
  const quickModelBtn = document.getElementById('quickModelBtn');
  if (quickModelBtn) quickModelBtn.onclick = () => openSettingsView('model');

  document.querySelectorAll('.set-nav-btn').forEach(btn => {
   btn.onclick = () => openSettingsView(btn.dataset.sec);
  });

  const themeSel = document.getElementById('themeSelect');
  if (themeSel) themeSel.onchange = () => applyTheme(themeSel.value);

  const resetLayBtn = document.getElementById('resetLayoutBtn');
  if (resetLayBtn) resetLayBtn.onclick = resetLayout;

  const saveProjBtn = document.getElementById('saveModalProject');
  if (saveProjBtn) {
   saveProjBtn.onclick = () => {
    const st = typeof s !== 'undefined' ? s : window.s;
    if (!st?.projectId) return;
    libraryAction('settings', {
     name: document.getElementById('setProjName').value,
     folder: document.getElementById('setProjFolder').value,
     system: document.getElementById('setProjSystem').value,
     agents: document.getElementById('setProjAgents').checked,
    });
   };
  }

  const saveScBtn = document.getElementById('saveShortcutsBtn');
  if (saveScBtn) {
   saveScBtn.onclick = () => {
    const next = {};
    for (const k of ['sendMode', 'openSettings', 'newThread', 'toggleContext', 'focusInput']) {
     next[k] = (document.getElementById('sc_' + k)?.value || '').trim();
    }
    saveShortcuts(next);
   };
  }
  const resetScBtn = document.getElementById('resetShortcutsBtn');
  if (resetScBtn) resetScBtn.onclick = resetShortcuts;

  const inputEl = document.getElementById('input');
  if (inputEl) {
   inputEl.onkeydown = e => {
    if (e.isComposing || e.keyCode === 229) return;
    const sc = getShortcuts();
    const shouldSend = sc.sendMode === 'ctrl-enter'
     ? (e.key === 'Enter' && e.ctrlKey)
     : (e.key === 'Enter' && !e.shiftKey && !e.ctrlKey && !e.altKey);
    if (shouldSend) {
     e.preventDefault();
     document.getElementById('form')?.requestSubmit();
    }
   };
  }

  document.addEventListener('keydown', e => {
   if (e.isComposing || e.keyCode === 229) return;
   const approvalDlg = document.getElementById('approval');
   if (approvalDlg && approvalDlg.open) return;

   const settingsView = document.getElementById('settingsView');
   if (e.key === 'Escape' && settingsView && !settingsView.hidden) {
    const projDlg = document.getElementById('projectDialog');
    if (!projDlg || !projDlg.open) {
     e.preventDefault();
     closeSettingsView();
     return;
    }
   }

   const combo = normalizeCombo(e);
   const sc = getShortcuts();
   if (combo && combo === sc.openSettings) {
    e.preventDefault();
    if (settingsView && !settingsView.hidden) closeSettingsView();
    else openSettingsView('general');
   } else if (combo && combo === sc.newThread) {
    e.preventDefault();
    closeSettingsView();
    if (typeof libraryAction === 'function') libraryAction('new');
   } else if (combo && combo === sc.toggleContext) {
    e.preventDefault();
    closeSettingsView();
    const pane = document.getElementById('contextPane');
    if (typeof showContext === 'function' && pane) showContext(pane.hidden);
   } else if (combo && combo === sc.focusInput) {
    e.preventDefault();
    closeSettingsView();
    document.getElementById('input')?.focus();
   }
  });
 });
})();
