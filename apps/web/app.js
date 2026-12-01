'use strict';
(() => {
  // 统一入口把本页挂在 /chat/ 下（nginx 已剥前缀）；直连 127.0.0.1:8767 时退化为 ''。
  const APP_BASE = new URL('.', location.href).pathname.replace(/\/$/, '');
  const chatScroll = document.querySelector('#chat-scroll');
  const messagesEl = document.querySelector('#messages');
  const emptyState = document.querySelector('#empty-state');
  const connectionDot = document.querySelector('#connection');
  const sidebarDot = document.querySelector('#sidebar-dot');
  const sidebarStatus = document.querySelector('#sidebar-status');
  const promptEl = document.querySelector('#prompt');
  const composer = document.querySelector('#composer');
  const sendBtn = document.querySelector('#send');
  const noticeEl = document.querySelector('#notice');
  const jumpBtn = document.querySelector('#jump-bottom');
  const byteCountEl = document.querySelector('#byte-count');
  const sidebar = document.querySelector('#sidebar');
  const scrim = document.querySelector('#scrim');
  const sidebarOpenBtn = document.querySelector('#sidebar-open');
  const sidebarCloseBtn = document.querySelector('#sidebar-close');
  const sheet = document.querySelector('#sheet');
  const sheetTitle = document.querySelector('#sheet-title');
  const sheetCloseBtn = document.querySelector('#sheet-close');
  const sheetBackdrop = document.querySelector('#sheet-backdrop');
  const panelMemory = document.querySelector('#panel-memory');
  const panelTasks = document.querySelector('#panel-tasks');

  const PENDING_KEY = 'jarvis.pending.timeline.v2';
  const LEGACY_KEYS = ['jarvis.pending.timeline.v1', 'jarvis.pending.v1'];
  const ID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;
  const CHANNELS = {
    jarvis_proactive: '主动联系',
    web: '网页',
    voice: '语音',
    email: '邮件',
    imessage: 'iMessage',
    legacy: '旧记录',
  };
  const POLL_MS = 3000;
  const POLL_WINDOW = 150000;
  const POST_TIMEOUT = 180000;
  const GET_TIMEOUT = 15000;
  const MAX_PROMPT_BYTES = 16000;

  const state = {
    entries: [],
    local: [],
    waiting: null,
    connected: false,
  };

  let stream = null;
  let pollTimer = null;
  let backoff = 2000;
  let composing = false;
  let localSeq = 0;
  let lastFocus = null;

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function uuid4() {
    if (window.crypto && typeof window.crypto.randomUUID === 'function') {
      return window.crypto.randomUUID();
    }
    const bytes = window.crypto.getRandomValues(new Uint8Array(16));
    bytes[6] = (bytes[6] & 0x0f) | 0x40;
    bytes[8] = (bytes[8] & 0x3f) | 0x80;
    const hex = Array.from(bytes, value => value.toString(16).padStart(2, '0')).join('');
    return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
  }

  function channelLabel(channel) {
    const key = String(channel || 'web');
    if (key.startsWith('jarvis_proactive')) return '主动联系';
    return CHANNELS[key] || '旧记录';
  }

  function formatTime(timestamp) {
    const date = new Date(Number(timestamp) * 1000);
    if (!Number.isFinite(date.getTime())) return '';
    const now = new Date();
    const clock = `${String(date.getHours()).padStart(2, '0')}:${String(date.getMinutes()).padStart(2, '0')}`;
    const sameDay = date.getFullYear() === now.getFullYear() &&
      date.getMonth() === now.getMonth() && date.getDate() === now.getDate();
    return sameDay ? clock : `${date.getMonth() + 1}月${date.getDate()}日 ${clock}`;
  }

  /* ---------- safe minimal markdown ---------- */
  function appendInline(parent, text) {
    text.split('\n').forEach((line, index) => {
      if (index) parent.append(document.createElement('br'));
      const pattern = /(`[^`\n]+`|\*\*[^*\n]+\*\*)/g;
      let last = 0;
      let match;
      while ((match = pattern.exec(line)) !== null) {
        if (match.index > last) parent.append(document.createTextNode(line.slice(last, match.index)));
        const token = match[0];
        if (token.startsWith('`')) {
          const code = el('code');
          code.textContent = token.slice(1, -1);
          parent.append(code);
        } else {
          const strong = el('strong');
          strong.textContent = token.slice(2, -2);
          parent.append(strong);
        }
        last = pattern.lastIndex;
      }
      if (last < line.length) parent.append(document.createTextNode(line.slice(last)));
    });
  }

  function renderMarkdown(text) {
    const fragment = document.createDocumentFragment();
    const lines = String(text).replace(/\r\n?/g, '\n').split('\n');
    const blank = line => /^\s*$/.test(line);
    const bullet = line => /^\s*[-*•]\s+(.*)$/.exec(line);
    const numbered = line => /^\s*\d+[.)]\s+(.*)$/.exec(line);
    let index = 0;
    while (index < lines.length) {
      const line = lines[index];
      if (/^\s*```/.test(line)) {
        index += 1;
        const buffer = [];
        while (index < lines.length && !/^\s*```\s*$/.test(lines[index])) {
          buffer.push(lines[index]);
          index += 1;
        }
        if (index < lines.length) index += 1;
        const pre = el('pre');
        const code = el('code');
        code.textContent = buffer.join('\n');
        pre.append(code);
        fragment.append(pre);
        continue;
      }
      const artifact = /^(!?)\[([^\]]*)\]\((\/api\/tasks\/t-[0-9a-f]{12}\/files\/[A-Za-z0-9_%./-]+)\)$/.exec(line);
      if (artifact && !artifact[3].split('/').includes('..')) {
        const link = el('a');
        // Relative to the current app mount (/chat/ in production).
        link.href = artifact[3].slice(1);
        link.textContent = artifact[2] || '下载文件';
        if (artifact[1]) {
          const img = el('img');
          img.src = link.href;
          img.alt = artifact[2];
          img.loading = 'lazy';
          img.style.maxWidth = '100%';
          link.replaceChildren(img);
        } else if (/\.(mp4|webm)$/i.test(artifact[3])) {
          const video = el('video');
          video.src = link.href;
          video.controls = true;
          video.preload = 'metadata';
          video.style.maxWidth = '100%';
          fragment.append(video);
        }
        fragment.append(link);
        index += 1;
        continue;
      }
      if (blank(line)) { index += 1; continue; }
      const firstBullet = bullet(line);
      const firstNumbered = numbered(line);
      if (firstBullet || firstNumbered) {
        const ordered = Boolean(firstNumbered);
        const list = el(ordered ? 'ol' : 'ul');
        while (index < lines.length) {
          const current = ordered ? numbered(lines[index]) : bullet(lines[index]);
          if (!current) break;
          const item = el('li');
          appendInline(item, current[1]);
          list.append(item);
          index += 1;
        }
        fragment.append(list);
        continue;
      }
      const paragraph = [line];
      index += 1;
      while (index < lines.length && !blank(lines[index]) && !/^\s*```/.test(lines[index]) &&
             !bullet(lines[index]) && !numbered(lines[index])) {
        paragraph.push(lines[index]);
        index += 1;
      }
      const p = el('p');
      appendInline(p, paragraph.join('\n'));
      fragment.append(p);
    }
    if (!fragment.childNodes.length) fragment.append(el('p'));
    return fragment;
  }

  /* ---------- rendering ---------- */
  function mergeItems() {
    const items = [];
    state.entries.forEach((row, index) => {
      if (!row || (row.role !== 'user' && row.role !== 'assistant') || typeof row.content !== 'string') return;
      items.push({
        key: `s:${row.id === undefined ? index : row.id}:${index}`,
        role: row.role,
        content: row.content,
        timestamp: Number(row.timestamp) || 0,
        channel: row.source_channel,
        status: 'sent',
        retry: null,
      });
    });
    for (const local of state.local) {
      if (local.role === 'user') {
        let anchor = null;
        for (let i = items.length - 1; i >= 0; i -= 1) {
          const candidate = items[i];
          if (candidate.role === 'user' && candidate.content === local.content &&
              Math.abs(candidate.timestamp - local.timestamp) < 300) {
            anchor = candidate;
            break;
          }
        }
        if (anchor) {
          if (local.status === 'failed') anchor.retry = local;
          continue;
        }
        items.push(local);
      } else if (local.role === 'assistant') {
        const duplicate = items.some(candidate =>
          candidate.role === 'assistant' && candidate.content === local.content &&
          Math.abs(candidate.timestamp - local.timestamp) < 300);
        if (!duplicate) items.push(local);
      }
    }
    return items;
  }

  function avatarNode() {
    const avatar = el('div', 'msg-avatar', 'J');
    avatar.setAttribute('aria-hidden', 'true');
    return avatar;
  }

  function failureNote(local) {
    const note = el('div', 'msg-fail');
    note.append(el('span', null, local.error || '没有送达'));
    note.append(el('span', 'sep', '·'));
    const retryBtn = el('button', 'retry-btn', '重发');
    retryBtn.type = 'button';
    retryBtn.addEventListener('click', () => retry(local));
    note.append(retryBtn);
    return note;
  }

  function renderMessage(item) {
    const article = el('article', 'msg');
    article.dataset.role = item.role;
    if (item.role === 'assistant') article.append(avatarNode());
    const body = el('div', 'msg-body');
    if (item.role === 'user') {
      const bubble = el('div', 'user-bubble');
      bubble.textContent = item.content;
      body.append(bubble);
    } else {
      const prose = el('div', 'prose');
      prose.append(renderMarkdown(item.content));
      body.append(prose);
    }
    const meta = el('div', 'msg-meta');
    meta.textContent = `${item.role === 'user' ? 'Sir' : 'JARVIS'} · ${channelLabel(item.channel)} · ${formatTime(item.timestamp)}`;
    body.append(meta);
    if (item.status === 'failed') body.append(failureNote(item));
    else if (item.retry) body.append(failureNote(item.retry));
    article.append(body);
    return article;
  }

  function renderThinking() {
    const article = el('article', 'msg');
    article.dataset.role = 'assistant';
    article.setAttribute('aria-label', 'JARVIS 正在思考');
    article.append(avatarNode());
    const body = el('div', 'msg-body');
    const row = el('div', 'thinking');
    const dots = el('span', 'thinking-dots');
    dots.setAttribute('aria-hidden', 'true');
    dots.append(el('span'), el('span'), el('span'));
    row.append(dots, el('span', null, '正在思考'));
    body.append(row);
    article.append(body);
    return article;
  }

  function isNearBottom() {
    return chatScroll.scrollHeight - chatScroll.scrollTop - chatScroll.clientHeight < 80;
  }

  function scrollToBottom(smooth) {
    chatScroll.scrollTo({ top: chatScroll.scrollHeight, behavior: smooth ? 'smooth' : 'auto' });
    jumpBtn.hidden = true;
  }

  function updateJump() {
    const overflow = chatScroll.scrollHeight - chatScroll.clientHeight > 40;
    jumpBtn.hidden = !overflow || isNearBottom();
  }

  function render(options = {}) {
    const forceBottom = Boolean(options.forceBottom);
    const nearBottom = forceBottom || isNearBottom();
    const previousTop = chatScroll.scrollTop;
    const items = mergeItems();
    const fragment = document.createDocumentFragment();
    for (const item of items) fragment.append(renderMessage(item));
    if (state.waiting) fragment.append(renderThinking());
    messagesEl.replaceChildren(fragment);
    emptyState.hidden = items.length !== 0;
    if (nearBottom) scrollToBottom(false);
    else {
      chatScroll.scrollTop = previousTop;
      updateJump();
    }
  }

  chatScroll.addEventListener('scroll', updateJump, { passive: true });
  jumpBtn.addEventListener('click', () => scrollToBottom(true));

  /* ---------- connection ---------- */
  function setConnected(connected) {
    state.connected = connected;
    const label = connected ? '服务已连接' : '服务尚未连接';
    connectionDot.dataset.connected = String(connected);
    connectionDot.setAttribute('aria-label', label);
    sidebarDot.dataset.connected = String(connected);
    sidebarStatus.textContent = connected ? '已连接' : '未连接';
  }

  async function fetchJson(path, options = {}) {
    const timeout = options.timeout || GET_TIMEOUT;
    const parent = options.signal || null;
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(new DOMException('timeout', 'TimeoutError')), timeout);
    const forward = () => controller.abort(parent.reason);
    if (parent) {
      if (parent.aborted) controller.abort(parent.reason);
      else parent.addEventListener('abort', forward, { once: true });
    }
    try {
      const init = { method: options.method || 'GET', cache: 'no-store', redirect: 'error', signal: controller.signal };
      if (options.body !== undefined && options.body !== null) {
        init.headers = { 'Content-Type': 'application/json' };
        init.body = JSON.stringify(options.body);
      }
      const response = await fetch(path, init);
      const raw = await response.text();
      let data = null;
      if (raw) {
        try { data = JSON.parse(raw); }
        catch { throw new Error('响应格式不可读'); }
      }
      return { status: response.status, ok: response.ok, data };
    } finally {
      clearTimeout(timer);
      if (parent) parent.removeEventListener('abort', forward);
    }
  }

  function validResult(result, id) {
    return Boolean(result) && result.attempt_id === id &&
      typeof result.text === 'string' && result.text.trim().length > 0 &&
      new TextEncoder().encode(result.text).length <= 131072;
  }

  async function loadTimeline(options = {}) {
    const quiet = options.quiet !== false;
    try {
      const { status, data } = await fetchJson(APP_BASE + '/api/timeline', { timeout: 20000 });
      if (status !== 200 || !data || !Array.isArray(data.entries)) throw new Error('timeline');
      state.entries = data.entries;
      setConnected(true);
      if (!quiet) noticeEl.textContent = '';
      render({ forceBottom: Boolean(options.initial) });
      return true;
    } catch (error) {
      setConnected(false);
      if (!quiet) noticeEl.textContent = '暂时无法读取连续记录。';
      return false;
    }
  }

  function stopPolling() {
    if (pollTimer) {
      clearTimeout(pollTimer);
      pollTimer = null;
    }
  }

  function startPolling() {
    if (pollTimer) return;
    const tick = async () => {
      pollTimer = null;
      if (stream && stream.readyState === EventSource.OPEN) return;
      await loadTimeline({ quiet: true });
      if (stream && stream.readyState === EventSource.OPEN) return;
      backoff = Math.min(backoff * 2, 30000);
      pollTimer = setTimeout(() => {
        startStream();
        tick();
      }, backoff);
    };
    pollTimer = setTimeout(tick, backoff);
  }

  function startStream() {
    if (!('EventSource' in window)) {
      startPolling();
      return;
    }
    if (stream) {
      try { stream.close(); } catch (error) { /* already closed */ }
    }
    try {
      stream = new EventSource(APP_BASE + '/api/timeline/events');
    } catch (error) {
      setConnected(false);
      startPolling();
      return;
    }
    stream.addEventListener('open', () => {
      backoff = 2000;
      stopPolling();
    });
    stream.addEventListener('timeline', event => {
      let data;
      try { data = JSON.parse(event.data); } catch (error) { return; }
      if (!data || !Array.isArray(data.entries)) return;
      state.entries = data.entries;
      setConnected(true);
      render();
    });
    stream.onerror = () => {
      setConnected(false);
      if (stream && stream.readyState === EventSource.CLOSED) startPolling();
    };
  }

  /* ---------- pending storage ---------- */
  function storePending(id) {
    try {
      sessionStorage.setItem(PENDING_KEY, JSON.stringify({ id, ts: Date.now() }));
    } catch (error) {
      // Storage is a convenience, never a lock: keep sending in memory.
    }
  }

  function clearStoredPending(capturedId) {
    try {
      const raw = sessionStorage.getItem(PENDING_KEY);
      if (raw === null) {
        // nothing to clear
      } else if (capturedId === undefined) {
        sessionStorage.removeItem(PENDING_KEY);
      } else {
        let parsed = null;
        try { parsed = JSON.parse(raw); } catch (error) { parsed = null; }
        if (!parsed || parsed.id === capturedId) sessionStorage.removeItem(PENDING_KEY);
      }
    } catch (error) {
      // Ignore storage failures.
    }
    for (const key of LEGACY_KEYS) {
      try { sessionStorage.removeItem(key); } catch (error) { /* ignore */ }
    }
  }

  function readStoredPending() {
    let found = false;
    let primary = null;
    let legacy = null;
    try {
      const raw = sessionStorage.getItem(PENDING_KEY);
      if (raw) {
        found = true;
        try {
          const value = JSON.parse(raw);
          if (value && typeof value.id === 'string' && ID_RE.test(value.id)) primary = value.id;
        } catch (error) {
          // Malformed v2 is cleared below.
        }
      }
    } catch (error) {
      // Storage unavailable.
    }
    for (const key of LEGACY_KEYS) {
      let raw = null;
      try { raw = sessionStorage.getItem(key); } catch (error) { raw = null; }
      if (!raw) continue;
      found = true;
      try {
        const value = JSON.parse(raw);
        const candidate = value && (value.id || value.attempt_id);
        if (!legacy && typeof candidate === 'string' && ID_RE.test(candidate)) legacy = candidate;
      } catch (error) {
        // Unreadable legacy pending is cleared below.
      }
    }
    return { found, id: primary || legacy, primary };
  }

  async function reconcilePending() {
    const stored = readStoredPending();
    for (const key of LEGACY_KEYS) {
      try { sessionStorage.removeItem(key); } catch (error) { /* ignore */ }
    }
    if (!stored.found) return;
    if (stored.id) {
      try {
        const { status, data } = await fetchJson(`${APP_BASE}/api/attempts/${encodeURIComponent(stored.id)}`, { timeout: 10000 });
        if (status === 200 && data && data.state === 'completed' && data.result &&
            typeof data.result.text === 'string') {
          await loadTimeline({ quiet: true });
        }
      } catch (error) {
        // One look only; never leave the composer blocked by an old pending.
      }
    }
    clearStoredPending(stored.primary === null ? undefined : stored.primary);
  }

  /* ---------- sending ---------- */
  function syncSendMode() {
    const busy = Boolean(state.waiting);
    sendBtn.dataset.mode = busy ? 'stop' : 'send';
    sendBtn.setAttribute('aria-label', busy ? '停止等待' : '发送');
    sendBtn.disabled = false;
  }

  function succeed(wait, item, text) {
    if (state.waiting !== wait) return;
    state.waiting = null;
    item.status = 'sent';
    item.error = '';
    clearStoredPending();
    state.local.push({
      key: `a:${wait.id}`,
      role: 'assistant',
      content: text,
      timestamp: Date.now() / 1000,
      channel: 'web',
      status: 'sent',
    });
    render({ forceBottom: true });
    syncSendMode();
    loadTimeline({ quiet: true });
  }

  function fail(wait, item, label) {
    if (state.waiting !== wait) return;
    state.waiting = null;
    item.status = 'failed';
    item.error = label;
    clearStoredPending();
    render({ forceBottom: true });
    syncSendMode();
  }

  function delay(ms, signal) {
    return new Promise((resolve, reject) => {
      if (signal && signal.aborted) {
        reject(new DOMException('aborted', 'AbortError'));
        return;
      }
      const onAbort = () => {
        clearTimeout(timer);
        reject(new DOMException('aborted', 'AbortError'));
      };
      const timer = setTimeout(() => {
        if (signal) signal.removeEventListener('abort', onAbort);
        resolve();
      }, ms);
      if (signal) signal.addEventListener('abort', onAbort, { once: true });
    });
  }

  async function pollAttempt(wait, item) {
    const deadline = Date.now() + POLL_WINDOW;
    while (Date.now() < deadline) {
      if (state.waiting !== wait) return;
      try {
        await delay(POLL_MS, wait.controller.signal);
      } catch (error) {
        return;
      }
      if (state.waiting !== wait) return;
      let response;
      try {
        response = await fetchJson(`${APP_BASE}/api/attempts/${encodeURIComponent(wait.id)}`, {
          timeout: 12000,
          signal: wait.controller.signal,
        });
      } catch (error) {
        if (wait.controller.signal.aborted) return;
        continue;
      }
      if (state.waiting !== wait) return;
      const data = response.data;
      if (!data) continue;
      if (data.state === 'completed' && validResult(data.result, wait.id)) {
        succeed(wait, item, data.result.text);
        return;
      }
      if (data.state === 'local_invalid') {
        fail(wait, item, '没有送达');
        return;
      }
    }
    if (state.waiting === wait) fail(wait, item, '没有送达');
  }

  async function dispatch(text, existing) {
    if (state.waiting) return;
    let item = existing;
    if (item) {
      item.status = 'pending';
      item.error = '';
      item.timestamp = Date.now() / 1000;
    } else {
      localSeq += 1;
      item = {
        key: `u:${localSeq}`,
        role: 'user',
        content: text,
        timestamp: Date.now() / 1000,
        channel: 'web',
        status: 'pending',
        error: '',
      };
      state.local.push(item);
    }
    const id = uuid4();
    item.attemptId = id;
    const wait = { id, key: item.key, controller: new AbortController(), cancelled: false };
    state.waiting = wait;
    storePending(id);
    noticeEl.textContent = '';
    syncSendMode();
    render({ forceBottom: true });
    try {
      const { status, data } = await fetchJson(APP_BASE + '/api/timeline/chat', {
        method: 'POST',
        body: { prompt: text, attempt_id: id },
        timeout: POST_TIMEOUT,
        signal: wait.controller.signal,
      });
      if (state.waiting !== wait) return;
      if (status === 200 && data && validResult(data, id)) {
        succeed(wait, item, data.text);
        return;
      }
      if (status === 202 && data && data.state === 'local_invalid') {
        fail(wait, item, '没有送达');
        return;
      }
      if (status === 202 && data && (data.state === 'started' || data.state === 'unknown')) {
        setConnected(true);
        await pollAttempt(wait, item);
        return;
      }
      fail(wait, item, '没有送达');
    } catch (error) {
      if (state.waiting !== wait || wait.cancelled) return;
      fail(wait, item, '没有送达');
    } finally {
      if (state.waiting === wait) {
        state.waiting = null;
        render();
      }
      syncSendMode();
    }
  }

  function stopWaiting() {
    const wait = state.waiting;
    if (!wait) return;
    wait.cancelled = true;
    const item = state.local.find(local => local.key === wait.key && local.role === 'user');
    state.waiting = null;
    if (item) {
      item.status = 'failed';
      item.error = '已停止等待';
    }
    try { wait.controller.abort(); } catch (error) { /* ignore */ }
    clearStoredPending();
    syncSendMode();
    render({ forceBottom: true });
    promptEl.focus({ preventScroll: true });
  }

  function retry(item) {
    if (state.waiting || !item || item.status === 'pending') return;
    dispatch(item.content, item);
    promptEl.focus({ preventScroll: true });
  }

  function submitPrompt() {
    if (state.waiting) return;
    const value = promptEl.value.trim();
    if (!value) return;
    const bytes = new TextEncoder().encode(value).length;
    if (bytes > MAX_PROMPT_BYTES) {
      noticeEl.textContent = '消息超过 16000 字节，请缩短后再发送。';
      updateByteCount();
      return;
    }
    noticeEl.textContent = '';
    promptEl.value = '';
    autoGrow();
    updateByteCount();
    dispatch(value);
    promptEl.focus({ preventScroll: true });
  }

  /* ---------- composer ---------- */
  function autoGrow() {
    promptEl.style.height = 'auto';
    const height = Math.min(promptEl.scrollHeight, 200);
    promptEl.style.height = `${height}px`;
    promptEl.style.overflowY = promptEl.scrollHeight > 200 ? 'auto' : 'hidden';
  }

  function updateByteCount() {
    const bytes = new TextEncoder().encode(promptEl.value).length;
    byteCountEl.textContent = bytes > 12000 ? `${bytes} / 16000 字节` : '';
    byteCountEl.classList.toggle('over', bytes > MAX_PROMPT_BYTES);
  }

  sendBtn.addEventListener('click', event => {
    event.preventDefault();
    if (state.waiting) stopWaiting();
    else submitPrompt();
  });
  composer.addEventListener('submit', event => {
    event.preventDefault();
    if (!state.waiting) submitPrompt();
  });
  promptEl.addEventListener('keydown', event => {
    if (event.key !== 'Enter' || event.shiftKey) return;
    if (event.isComposing || composing) return;
    event.preventDefault();
    if (!state.waiting) submitPrompt();
  });
  promptEl.addEventListener('compositionstart', () => { composing = true; });
  promptEl.addEventListener('compositionend', () => { composing = false; });
  promptEl.addEventListener('input', () => {
    autoGrow();
    updateByteCount();
  });

  /* ---------- sidebar + sheet ---------- */
  function isMobile() {
    return window.matchMedia('(max-width: 899px)').matches;
  }

  function setSidebar(open, persist = true) {
    document.body.classList.toggle('sidebar-open', open);
    sidebar.setAttribute('aria-hidden', String(!open));
    sidebarOpenBtn.setAttribute('aria-expanded', String(open));
    scrim.hidden = !open;
    if (persist) {
      try { localStorage.setItem('jarvis.sidebar', open ? 'open' : 'closed'); } catch (error) { /* ignore */ }
    }
  }

  function openSheet(name) {
    lastFocus = document.activeElement;
    const memory = name === 'memory';
    panelMemory.hidden = !memory;
    panelTasks.hidden = memory;
    sheetTitle.textContent = memory ? '长期记忆' : '资料任务';
    sheet.hidden = false;
    sheetCloseBtn.focus({ preventScroll: true });
  }

  function closeSheet() {
    if (sheet.hidden) return;
    sheet.hidden = true;
    const target = lastFocus;
    lastFocus = null;
    if (target && typeof target.focus === 'function') target.focus({ preventScroll: true });
  }

  function initSidebar() {
    let stored = null;
    try { stored = localStorage.getItem('jarvis.sidebar'); } catch (error) { stored = null; }
    const open = stored ? stored === 'open' : !isMobile();
    setSidebar(open, false);
    sidebarOpenBtn.addEventListener('click', () => {
      setSidebar(!document.body.classList.contains('sidebar-open'));
    });
    sidebarCloseBtn.addEventListener('click', () => setSidebar(false));
    scrim.addEventListener('click', () => setSidebar(false));
    document.querySelectorAll('.nav-item').forEach(button => {
      button.addEventListener('click', () => {
        openSheet(button.dataset.panel);
        if (isMobile()) setSidebar(false);
      });
    });
    sheetCloseBtn.addEventListener('click', closeSheet);
    sheetBackdrop.addEventListener('click', closeSheet);
    document.addEventListener('keydown', event => {
      if (event.key === 'Escape') closeSheet();
    });
  }

  /* ---------- viewport ---------- */
  function fitViewport() {
    const viewport = window.visualViewport;
    if (viewport && isMobile()) {
      document.documentElement.style.setProperty('--app-height', `${Math.round(viewport.height)}px`);
    } else {
      document.documentElement.style.removeProperty('--app-height');
    }
    if (isNearBottom()) scrollToBottom(false);
  }

  function boot() {
    autoGrow();
    updateByteCount();
    initSidebar();
    syncSendMode();
    render();
    setConnected(false);
    loadTimeline({ initial: true, quiet: false });
    startStream();
    reconcilePending();
    fitViewport();
    window.addEventListener('resize', fitViewport);
    if (window.visualViewport) {
      window.visualViewport.addEventListener('resize', fitViewport);
      window.visualViewport.addEventListener('scroll', fitViewport);
    }
    document.addEventListener('visibilitychange', () => {
      if (!document.hidden) loadTimeline({ quiet: true });
    });
    window.addEventListener('pagehide', () => {
      stopPolling();
      if (stream) {
        try { stream.close(); } catch (error) { /* ignore */ }
      }
    });
    if (!isMobile()) promptEl.focus({ preventScroll: true });
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot);
  else boot();
})();
