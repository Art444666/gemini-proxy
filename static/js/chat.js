/**
 * chat.js - Main application module
 * Loaded async after critical CSS renders
 */
(function() {
  'use strict';

  // ============ STATE ============
  const state = {
    account: null,
    model: null,
    models: [],
    chatId: null,
    chatTitle: null,
    messages: [],
    streaming: false,
    abortController: null,
    eventSource: null,
    pendingTools: new Map(),
    liveBubble: null,
    searchCache: new Map(),
    uiPrefs: JSON.parse(localStorage.getItem('ui_prefs') || '{}')
  };

  // ============ DOM HELPERS ============
  const $ = (sel, root) => (root || document).querySelector(sel);
  const $$ = (sel, root) => Array.from((root || document).querySelectorAll(sel));
  const el = (tag, props = {}, ...children) => {
    const e = document.createElement(tag);
    Object.entries(props).forEach(([k, v]) => {
      if (k.startsWith('on')) e.addEventListener(k.slice(2).toLowerCase(), v);
      else if (k === 'className') e.className = v;
      else if (k === 'textContent') e.textContent = v;
      else if (k === 'dataset') Object.entries(v).forEach(([dk, dv]) => e.dataset[dk] = dv);
      else if (k === 'style') Object.assign(e.style, v);
      else e.setAttribute(k, v);
    });
    children.flat().forEach(c => e.append(c.nodeType ? c : document.createTextNode(c)));
    return e;
  };

  // ============ API ============
  const api = {
    async get(url) {
      const r = await fetch(url, { credentials: 'include' });
      if (!r.ok) throw new Error((await r.json().catch(() => ({}))).error || r.status);
      return r.json();
    },
    async post(url, data) {
      const r = await fetch(url, {
        method: 'POST',
        credentials: 'include',
        headers: { 'Content-Type': 'application/json', 'X-Account': state.account?.id },
        body: JSON.stringify(data)
      });
      if (!r.ok) throw new Error((await r.json().catch(() => ({}))).error || r.status);
      return r.json();
    },
    async stream(url, data, onChunk) {
      const r = await fetch(url, {
        method: 'POST',
        credentials: 'include',
        headers: { 'Content-Type': 'application/json', 'X-Account': state.account?.id },
        body: JSON.stringify(data)
      });
      if (!r.ok) throw new Error((await r.json().catch(() => ({}))).error || r.status);
      
      const reader = r.body.getReader();
      const decoder = new TextDecoder();
      let buffer = '';
      
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        const lines = buffer.split('\n\n');
        buffer = lines.pop() || '';
        for (const line of lines) {
          if (line.trim()) onChunk(line);
        }
      }
      if (buffer.trim()) onChunk(buffer);
    }
  };

  // ============ UTILITIES ============
  const escapeHtml = (s) => s.replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const formatTime = (ts) => new Date(ts).toLocaleTimeString('ru', { hour: '2-digit', minute: '2-digit' });
  const formatDate = (ts) => {
    const d = new Date(ts);
    const today = new Date();
    if (d.toDateString() === today.toDateString()) return 'Сегодня ' + d.toLocaleTimeString('ru', { hour: '2-digit', minute: '2-digit' });
    return d.toLocaleDateString('ru', { day: 'numeric', month: 'short' }) + ' ' + d.toLocaleTimeString('ru', { hour: '2-digit', minute: '2-digit' });
  };
  const debounce = (fn, ms) => { let t; return (...args) => { clearTimeout(t); t = setTimeout(() => fn(...args), ms); }; };
  const throttle = (fn, ms) => { let last = 0; return (...args) => { const now = Date.now(); if (now - last >= ms) { last = now; fn(...args); } }; };

  // ============ RENDERERS ============
  const render = {
    message(msg, isLive = false) {
      const isUser = msg.role === 'user';
      const div = el('div', { className: `m ${isUser ? 'user' : ''} ${msg.error ? 'error' : ''} ${isLive ? 'live' : ''}`, dataset: { seq: msg.seq } });
      
      if (msg.thinking) {
        div.append(el('details', { className: 'thinking', open: isLive },
          el('summary', null, '💭 Размышления'),
          el('div', { className: 'reasoning-body', textContent: msg.thinking })
        ));
      }
      
      if (msg.tool_calls?.length) {
        msg.tool_calls.forEach(tc => {
          if (tc.function?.name) {
            div.append(el('details', { className: 'tool-card' },
              el('summary', null,
                el('span', { className: 'tool-icon' }, '$'),
                el('span', { className: 'tool-label' }, tc.function.name),
                el('span', { className: 'tool-duration' }, '')
              ),
              el('div', { className: 'tool-output', textContent: tc.function.arguments })
            ));
          }
        });
      }
      
      if (msg.files?.length) {
        const cards = el('div', { className: 'file-cards' });
        msg.files.forEach(f => {
          cards.append(el('a', { className: 'file-card', href: f.url, target: '_blank' },
            el('div', { className: 'file-thumb' }, f.mime?.startsWith('image/') ? el('img', { src: f.url }) : '📄'),
            el('div', { className: 'file-info' },
              el('div', { className: 'file-name' }, f.name),
              el('div', { className: 'file-meta' }, `${(f.size/1024).toFixed(1)} KB`)
            ),
            el('span', { className: 'file-btn' }, el('span', null, 'Скачать'))
          ));
        });
        div.append(cards);
      }
      
      if (msg.content) {
        const content = el('div', { className: 'content' });
        if (isLive) {
          content.innerHTML = marked.parse(msg.content) + '<span class="cursor"></span>';
        } else {
          content.innerHTML = marked.parse(msg.content);
        }
        // Apply highlighting
        $$('pre code', content).forEach(block => hljs.highlightElement(block));
        // Render math
        renderMathInElement(content, { delimiters: [{left: '$$', right: '$$', display: true}, {left: '$', right: '$', display: false}] });
        // Render mermaid
        $$('.mermaid', content).forEach((m, i) => mermaid.render(`mermaid-${Date.now()}-${i}`, m.textContent).then(({svg}) => { m.innerHTML = svg; m.classList.add('rendered'); }));
        div.append(content);
      }
      
      // Actions
      if (!isUser) {
        const actions = el('div', { className: 'm-actions' },
          el('button', { type: 'button', onclick: () => copyMessage(msg.content) }, 'Копировать'),
          el('button', { type: 'button', onclick: () => regenerate(msg.seq) }, 'Переген')
        );
        div.append(actions);
      }
      
      return div;
    },
    
    toolRunning(name, cmd) {
      return el('div', { className: 'tool-running' },
        el('div', { className: 'spinner' }),
        el('span', { className: 'cmd' }, `${name}: ${cmd}`)
      );
    },
    
    toolCallPreview(name, args) {
      return el('div', { className: 'tool-call-preview' },
        el('span', { className: 'dot' }),
        el('span', null, `${name}(${JSON.stringify(args).slice(0,80)}…)`)
      );
    }
  };

  // ============ CHAT LOGIC ============
  async function loadAccount() {
    try {
      state.account = await api.get('/account');
      updateUIForAccount();
      loadChats();
    } catch (e) {
      // Not logged in - show login page
      document.body.classList.add('empty');
      $('#log').innerHTML = '<div class="empty-title">Gemini Chat</div><div class="empty-title">Авторизуйтесь для продолжения</div>';
      $('footer.composer').hidden = true;
    }
  }
  
  function updateUIForAccount() {
    document.body.classList.remove('empty');
    $('#model-name').textContent = state.model?.id || 'Выберите модель';
    $('#reasoning-badge').hidden = !state.model?.efforts?.length;
    $('footer.composer').hidden = false;
    if (state.account?.badge) {
      const badge = el('small', { id: 'plan-badge', style: 'margin-left:6px;padding:1px 7px;border-radius:99px;background:#7c3aed;color:#fff;font-weight:700' });
      badge.textContent = state.account.badge;
      $('#model-name').after(badge);
    }
  }
  
  async function loadModels() {
    try {
      const { data } = await api.get('/models');
      state.models = data;
      populateModelPicker();
    } catch (e) {
      console.error('Failed to load models:', e);
    }
  }
  
  function populateModelPicker() {
    const picker = $('#model-picker');
    const menu = el('div', { id: 'model-menu', className: 'palette', role: 'listbox', hidden: '' });
    state.models.forEach(m => {
      const item = el('button', { type: 'button', role: 'option', className: 'ui-btn', style: 'width:100%;text-align:left;justify-content:space-between', textContent: m.id, onclick: () => selectModel(m) });
      if (m.efforts?.length) {
        item.append(el('span', { className: 'reasoning-badge' }, m.efforts.join(', ')));
      }
      menu.append(item);
    });
    document.body.append(menu);
    picker.addEventListener('click', () => { menu.hidden = !menu.hidden; picker.setAttribute('aria-expanded', !menu.hidden); });
    document.addEventListener('click', e => { if (!picker.contains(e.target) && !menu.contains(e.target)) { menu.hidden = true; picker.setAttribute('aria-expanded', 'false'); } });
  }
  
  function selectModel(model) {
    state.model = model;
    $('#model-name').textContent = model.id;
    $('#reasoning-badge').hidden = !model.efforts?.length;
    if (!model.efforts?.length) $('#reasoning-badge').textContent = '';
    else $('#reasoning-badge').textContent = model.efforts.join(', ');
    $('#model-menu').hidden = true;
    $('#model-picker').setAttribute('aria-expanded', 'false');
    localStorage.setItem('last_model', model.id);
  }
  
  async function loadChats() {
    try {
      const { chats } = await api.get('/chats');
      renderChatList(chats);
    } catch (e) {
      console.error('Failed to load chats:', e);
    }
  }
  
  function renderChatList(chats) {
    const list = $('#list');
    list.innerHTML = '';
    chats.forEach(chat => {
      const row = el('div', { className: `row${chat.id === state.chatId ? ' on' : ''}${chat.running ? ' running' : ''}`, dataset: { id: chat.id } },
        el('div', { className: 'chat-item', onclick: () => openChat(chat.id) },
          el('span', { className: 'chat-title' }, chat.title || 'Без названия'),
          chat.unread ? el('span', { className: 'chat-status unread' }) : '',
          chat.running ? el('span', { className: 'chat-status running' }) : ''
        ),
        el('button', { className: 'chat-delete', type: 'button', onclick: e => { e.stopPropagation(); deleteChat(chat.id); } }, '🗑')
      );
      if (chat.snippet) {
        row.append(el('div', { className: 'chat-snippet' }, chat.snippet));
      }
      list.append(row);
    });
  }
  
  async function openChat(id) {
    state.chatId = id;
    $$('.row', $('#list')).forEach(r => r.classList.toggle('on', r.dataset.id === id));
    
    // Load messages with pagination
    state.messages = [];
    await loadMessages(Infinity);
    
    // Connect to event stream for live updates
    connectEvents();
  }
  
  async function loadMessages(end) {
    try {
      const { total, messages } = await api.get(`/chats/${state.chatId}/messages?end=${end}&limit=50`);
      const log = $('#log');
      
      // If first load, clear
      if (state.messages.length === 0) {
        log.innerHTML = '';
      }
      
      // Prepend older messages (since we load backwards)
      messages.reverse().forEach(m => {
        log.insertBefore(render.message(m), log.firstChild);
        state.messages.unshift(m);
      });
      
      // Update chat title
      const chat = (await api.get(`/chats/${state.chatId}`));
      state.chatTitle = chat.title;
    } catch (e) {
      console.error('Failed to load messages:', e);
    }
  }
  
  function connectEvents() {
    if (state.eventSource) state.eventSource.close();
    
    state.eventSource = new EventSource(`/chats/${state.chatId}/events`);
    state.eventSource.onmessage = e => {
      const data = JSON.parse(e.data);
      if (data.agent) handleAgentEvent(data.agent);
    };
    state.eventSource.onerror = () => {
      // Reconnect after 3s
      setTimeout(connectEvents, 3000);
    };
  }
  
  function handleAgentEvent(event) {
    const log = $('#log');
    
    switch (event.kind) {
      case 'msg':
        // New message or update
        if (event.message.role === 'assistant') {
          let existing = log.querySelector(`[data-seq="${event.seq}"]`);
          if (existing) {
            existing.replaceWith(render.message(event.message, true));
          } else {
            log.append(render.message(event.message, true));
          }
          state.liveBubble = log.lastElementChild;
        } else {
          log.append(render.message(event.message));
        }
        log.scrollTop = log.scrollHeight;
        break;
        
      case 'confirm':
        showConfirm(event.id, event.text);
        break;
        
      case 'done':
        if (state.liveBubble) {
          state.liveBubble.classList.remove('live');
          state.liveBubble = null;
        }
        if (event.error) {
          showToast(event.error, 'error');
        }
        break;
    }
  }
  
  async function sendMessage(content) {
    if (!state.model) return showToast('Сначала выберите модель', 'warn');
    if (state.streaming) return;
    
    state.streaming = true;
    $('#send').disabled = true;
    $('#input').disabled = true;
    
    const log = $('#log');
    const userMsg = { role: 'user', content, seq: Date.now() };
    log.append(render.message(userMsg));
    log.scrollTop = log.scrollHeight;
    
    $('#input').value = '';
    autoResize($('#input'));
    
    try {
      await api.post('/chats/' + state.chatId + '/run', { content, model: state.model.id, effort: state.model.efforts?.[0] });
      // Events will handle the rest via SSE
    } catch (e) {
      showToast(e.message, 'error');
      state.streaming = false;
      $('#send').disabled = false;
      $('#input').disabled = false;
    }
  }
  
  async function regenerate(fromSeq) {
    // Delete messages from seq onwards and resend
    await api.post('/chats/' + state.chatId + '/mutate', { op: 'truncate_from', seq: fromSeq });
    const msg = state.messages.find(m => m.seq === fromSeq - 1);
    if (msg) sendMessage(msg.content);
  }
  
  async function deleteChat(id) {
    if (!confirm('Удалить этот чат?')) return;
    await api.post('/chats/' + id, { _method: 'DELETE' });
    loadChats();
    if (id === state.chatId) {
      state.chatId = null;
      $('#log').innerHTML = '<div class="empty-title">Gemini Chat</div><div class="empty-title">Выберите чат или создайте новый</div>';
    }
  }
  
  function showConfirm(id, text) {
    const win = el('div', { id: 'confirm-win', className: 'overlay' },
      el('div', { className: 'palette' },
        el('h2', null, 'Подтверждение'),
        el('p', null, text),
        el('div', { className: 'line' },
          el('button', { className: 'ui-btn primary', onclick: () => respondConfirm(id, true) }, 'Разрешить'),
          el('button', { className: 'ui-btn', onclick: () => respondConfirm(id, false) }, 'Отклонить')
        )
      )
    );
    document.body.append(win);
  }
  
  async function respondConfirm(id, allow) {
    $('#confirm-win').remove();
    await api.post('/chats/' + state.chatId + '/confirm', { id, allow });
  }
  
  function showToast(text, type = 'info') {
    const toast = el('div', { style: 'position:fixed;bottom:80px;left:50%;transform:translateX(-50%);padding:12px 20px;border-radius:8px;background:var(--bg-elev);border:1px solid var(--border);box-shadow:0 10px 30px rgba(0,0,0,.4);z-index:1000;animation:slideUp .3s', textContent: text });
    if (type === 'error') toast.style.borderColor = 'var(--error)';
    if (type === 'warn') toast.style.borderColor = 'var(--warn)';
    document.body.append(toast);
    setTimeout(() => toast.remove(), 3000);
  }
  
  function autoResize(textarea) {
    textarea.style.height = 'auto';
    textarea.style.height = Math.min(textarea.scrollHeight, 200) + 'px';
  }
  
  // ============ INIT ============
  async function init() {
    // Load saved model
    const savedModel = localStorage.getItem('last_model');
    
    await loadAccount();
    await loadModels();
    
    if (savedModel) {
      const model = state.models.find(m => m.id === savedModel);
      if (model) selectModel(model);
    }
    
    // Event listeners
    $('#new-chat').onclick = async () => {
      const { id } = await api.post('/chats', { title: 'Новый чат' });
      loadChats();
      openChat(id);
    };
    
    $('#send').onclick = () => {
      const text = $('#input').value.trim();
      if (text) sendMessage(text);
    };
    
    $('#input').addEventListener('keydown', e => {
      if (e.key === 'Enter' && !e.shiftKey) {
        e.preventDefault();
        $('#send').click();
      } else {
        autoResize(e.target);
      }
    });
    
    $('#input').addEventListener('input', e => autoResize(e.target));
    
    $('#search').addEventListener('input', debounce(async () => {
      const q = $('#search').value.trim().toLowerCase();
      const { chats } = await api.get('/chats');
      renderChatList(chats.filter(c => !q || c.title?.toLowerCase().includes(q)));
    }, 200));
    
    $('#reload').onclick = loadModels;
    
    $('#settings-btn').onclick = () => $('#settings').hidden = false;
    $('#menu').onclick = () => $('aside').classList.toggle('open');
    
    // Infinite scroll
    $('#log').addEventListener('scroll', throttle(async () => {
      if ($('#log').scrollTop < 50 && state.messages.length > 0) {
        const oldest = state.messages[0].seq;
        await loadMessages(oldest);
      }
    }, 300));
    
    // Keyboard shortcuts
    document.addEventListener('keydown', e => {
      if (e.target.tagName === 'INPUT' || e.target.tagName === 'TEXTAREA') return;
      if (e.key === 'n' && (e.metaKey || e.ctrlKey)) { e.preventDefault(); $('#new-chat').click(); }
      if (e.key === 'k' && (e.metaKey || e.ctrlKey)) { e.preventDefault(); $('#search').focus(); }
      if (e.key === 'Enter' && (e.metaKey || e.ctrlKey)) { e.preventDefault(); $('#send').click(); }
    });
  }
  
  // Start
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();