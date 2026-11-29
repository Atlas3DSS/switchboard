/* Atlas Omni Prompt Mode (Ctrl+F10) & native atlas-ingine multimodal panes for Switchboard.
 * Plain vanilla JS, no build step, zero innerHTML on untrusted text, zero window.alert/confirm/prompt.
 * Aligns with atlas_ui_schema.json (atlas-creative-ui/v1.1):
 *   - Zero chrome at rest in Prompt Mode: pure #0A0B0C canvas + Omni Input bar only.
 *   - Reveal corner (top-right, 56px, 300ms dwell / 900ms linger) for "all tools" toggle.
 *   - Reveal edge (bottom, 6px, 300ms dwell / 900ms linger) or L key for Verified Ledger strip.
 *   - Event-driven SSE streaming (/api/omni/stream): zero idle intervals or animations at rest. */
'use strict';

(function () {
  const LS_MODE = 'sb.ui.mode';
  const LS_KEY = 'sb.key.modeToggle';
  const DEFAULT_KEY = 'Ctrl+F10';
  const PLACEHOLDER = 'say it, type it, sketch it, or drop a reference';
  const REVEAL_DWELL_MS = 300;
  const REVEAL_LINGER_MS = 900;
  const SIMPLE_TYPES = new Set(['text/plain', 'multipart/form-data', 'application/x-www-form-urlencoded']);

  function el(tag, props, ...kids) {
    const n = document.createElement(tag);
    if (props) {
      for (const [k, v] of Object.entries(props)) {
        if (v == null || v === false) continue;
        if (k === 'class') n.className = v;
        else if (k === 'text') n.textContent = String(v);
        else if (k.startsWith('on') && typeof v === 'function') n.addEventListener(k.slice(2), v);
        else if (v === true) n.setAttribute(k, '');
        else n.setAttribute(k, String(v));
      }
    }
    for (const k of kids.flat(Infinity)) if (k != null && k !== false) n.append(k);
    return n;
  }

  function lsGet(k) { try { return localStorage.getItem(k); } catch (e) { return null; } }
  function lsSet(k, v) { try { if (v) localStorage.setItem(k, v); else localStorage.removeItem(k); } catch (e) { /* ignore */ } }

  function parseKeySpec(spec) {
    const parts = String(spec || DEFAULT_KEY).split('+').map((p) => p.trim()).filter(Boolean);
    const out = { ctrl: false, alt: false, shift: false, meta: false, key: 'f10' };
    for (const p of parts) {
      const low = p.toLowerCase();
      if (low === 'ctrl' || low === 'control') out.ctrl = true;
      else if (low === 'alt' || low === 'option') out.alt = true;
      else if (low === 'shift') out.shift = true;
      else if (low === 'meta' || low === 'cmd' || low === 'super') out.meta = true;
      else out.key = low;
    }
    return out;
  }

  function matchesModeKey(ev) {
    const spec = parseKeySpec(lsGet(LS_KEY) || DEFAULT_KEY);
    const key = String(ev.key || '').toLowerCase();
    const code = String(ev.code || '').toLowerCase();
    return !!ev.ctrlKey === spec.ctrl
      && !!ev.altKey === spec.alt
      && !!ev.shiftKey === spec.shift
      && !!ev.metaKey === spec.meta
      && (key === spec.key || code === spec.key);
  }

  function safeContentType(raw) {
    const base = String(raw || '').split(';')[0].trim().toLowerCase();
    if (!base || SIMPLE_TYPES.has(base)) return 'application/octet-stream';
    return base;
  }

  async function omniFetch(method, path, body) {
    const opt = { method, cache: 'no-store', headers: {} };
    if (body !== undefined) {
      opt.headers['Content-Type'] = 'application/json';
      opt.body = JSON.stringify(body);
    }
    const r = await fetch('/api' + path, opt);
    const txt = await r.text();
    let data = null;
    try { data = txt ? JSON.parse(txt) : null; } catch (e) { /* non-JSON */ }
    if (!r.ok) {
      const err = new Error((data && data.error) || `HTTP ${r.status}`);
      err.status = r.status;
      err.data = data;
      throw err;
    }
    return data;
  }

  async function uploadFile(file, scope, project) {
    const rawType = file.type || 'application/octet-stream';
    const r = await fetch('/api/omni/upload', {
      method: 'POST',
      cache: 'no-store',
      headers: {
        'Content-Type': safeContentType(rawType),
        'X-Filename': file.name || 'file.bin',
        'X-Media-Type': rawType,
        'X-Scope': scope || 'omni',
        'X-Project': project || 'switchboard',
      },
      body: file,
    });
    const data = await r.json().catch(() => null);
    if (!r.ok || !data) throw new Error((data && data.error) || `Upload failed (${r.status})`);
    return data;
  }

  async function transcribeAudio(blob) {
    const rawType = blob.type || 'audio/webm';
    const r = await fetch('/api/omni/transcribe', {
      method: 'POST',
      cache: 'no-store',
      headers: {
        'Content-Type': safeContentType(rawType),
        'X-Filename': 'voice.webm',
        'X-Media-Type': rawType,
      },
      body: blob,
    });
    const data = await r.json().catch(() => null);
    if (!r.ok || !data) throw new Error((data && data.error) || `Transcribe failed (${r.status})`);
    return data;
  }

  function makeMicSvg() {
    const ns = 'http://www.w3.org/2000/svg';
    const svg = document.createElementNS(ns, 'svg');
    svg.setAttribute('viewBox', '0 0 24 24');
    svg.setAttribute('width', '18');
    svg.setAttribute('height', '18');
    svg.setAttribute('fill', 'none');
    svg.setAttribute('stroke', 'currentColor');
    svg.setAttribute('stroke-width', '2');
    svg.setAttribute('stroke-linecap', 'round');
    svg.setAttribute('stroke-linejoin', 'round');
    const r = document.createElementNS(ns, 'rect');
    r.setAttribute('x', '9'); r.setAttribute('y', '2'); r.setAttribute('width', '6'); r.setAttribute('height', '12'); r.setAttribute('rx', '3');
    const p1 = document.createElementNS(ns, 'path');
    p1.setAttribute('d', 'M5 10a7 7 0 0 0 14 0');
    const p2 = document.createElementNS(ns, 'path');
    p2.setAttribute('d', 'M12 17v5M8 22h8');
    svg.append(r, p1, p2);
    return svg;
  }

  function makeStaticWaveSvg(seed) {
    const ns = 'http://www.w3.org/2000/svg';
    const svg = document.createElementNS(ns, 'svg');
    svg.setAttribute('viewBox', '0 0 200 28');
    svg.setAttribute('class', 'omni-wave');
    let h = 17;
    const s = String(seed || 'atlas');
    for (let i = 0; i < s.length; i++) h = (h * 31 + s.charCodeAt(i)) >>> 0;
    for (let i = 0; i < 40; i++) {
      h = (h * 1664525 + 1013904223) >>> 0;
      const amp = 4 + ((h >>> 24) % 20);
      const y = (28 - amp) / 2;
      const bar = document.createElementNS(ns, 'rect');
      bar.setAttribute('x', String(i * 5 + 1));
      bar.setAttribute('y', y.toFixed(1));
      bar.setAttribute('width', '3');
      bar.setAttribute('height', String(amp));
      bar.setAttribute('rx', '1.5');
      svg.append(bar);
    }
    return svg;
  }

  function fmtElapsed(s) {
    s = Math.max(0, Math.round(Number(s) || 0));
    if (s < 60) return s + 's';
    const m = Math.floor(s / 60);
    return `${m}m ${s % 60}s`;
  }

  function fmtTimeShort(iso) {
    if (!iso) return '';
    const d = new Date(iso);
    if (isNaN(d.getTime())) return '';
    return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
  }

  /* ---------- shared canvas + composer controller (used by both Prompt Mode shell and Power User pane) ---------- */
  function createSurface(opts) {
    const scope = opts.scope || 'omni';
    const isShell = !!opts.isShell;
    const getProject = opts.getProject || (() => 'switchboard');
    const notify = opts.notify || ((msg) => { if (typeof window.toast === 'function') window.toast(msg); });

    let es = null;
    let mounted = false;
    let activeStream = null; // { item_id, el, textEl, text }
    const emergingNodes = new Map(); // item_id -> { wrap, img, label }
    const branchNodes = new Map(); // search_id -> { wrap, meta, badge }
    const refs = []; // staged attachments: { id, url, name, media_type }
    let currentNeeds = null;
    let currentHalt = null;
    let currentStatus = { state: 'ready', word: 'ready', elapsed_s: 0 };
    let workTick = null;
    let workStartedMs = 0;
    let recorder = null;
    let recChunks = [];
    let recStream = null;
    let listening = false;
    let noticeTimer = null;

    const canvas = el('div', { class: 'omni-canvas', role: 'log', 'aria-live': 'polite' });

    // Inside Omni Input: optional 1-line halt, optional 1-line needs_you, optional 1-line transient notice, staged chips, input row
    const haltLine = el('div', { class: 'omni-halt', hidden: true });
    const needsLine = el('div', { class: 'omni-needs', hidden: true });
    const noticeLine = el('div', { class: 'omni-notice', hidden: true });
    const chipsRow = el('div', { class: 'omni-chips', hidden: true });

    const input = el('textarea', {
      class: 'omni-input',
      rows: '1',
      placeholder: PLACEHOLDER,
      'aria-label': 'Atlas Omni prompt',
      autocomplete: 'off',
      spellcheck: 'true',
    });
    const micBtn = el('button', {
      class: 'omni-mic',
      type: 'button',
      title: 'Voice input (click to record / stop)',
      'aria-label': 'Voice input',
    }, makeMicSvg());
    const fileInput = el('input', { type: 'file', multiple: true, hidden: true });
    const inputRow = el('div', { class: 'omni-row' }, input, micBtn, fileInput);
    const bar = el('div', { class: 'omni-bar', 'data-state': 'idle' }, haltLine, needsLine, noticeLine, chipsRow, inputRow);

    function showNotice(msg, isErr) {
      clearTimeout(noticeTimer);
      if (!msg) { noticeLine.hidden = true; noticeLine.textContent = ''; return; }
      noticeLine.textContent = msg;
      noticeLine.className = 'omni-notice' + (isErr ? ' err' : '');
      noticeLine.hidden = false;
      noticeTimer = setTimeout(() => { noticeLine.hidden = true; }, isErr ? 6000 : 3200);
    }

    function autoGrow() {
      input.style.height = 'auto';
      const maxH = isShell ? 220 : 140;
      input.style.height = Math.min(maxH, Math.max(24, input.scrollHeight)) + 'px';
    }

    function syncBarState() {
      if (listening) bar.setAttribute('data-state', 'listening');
      else if (currentStatus.state === 'working') bar.setAttribute('data-state', 'working');
      else if (document.activeElement === input) bar.setAttribute('data-state', 'focused');
      else bar.setAttribute('data-state', 'idle');
      if (opts.onStatusChange) opts.onStatusChange(listening ? { state: 'listening', word: 'listening' } : currentStatus);
    }

    function setWorkingTick(on, word, elapsed) {
      clearInterval(workTick);
      workTick = null;
      if (!on) return;
      workStartedMs = Date.now() - (Number(elapsed) || 0) * 1000;
      workTick = setInterval(() => {
        if (!mounted) { clearInterval(workTick); workTick = null; return; }
        const sec = Math.max(0, Math.round((Date.now() - workStartedMs) / 1000));
        currentStatus = { ...currentStatus, state: 'working', word: word || currentStatus.word || 'working', elapsed_s: sec };
        if (opts.onStatusChange) opts.onStatusChange(currentStatus);
      }, 1000);
    }

    function renderChips() {
      chipsRow.replaceChildren();
      chipsRow.hidden = refs.length === 0;
      for (let i = 0; i < refs.length; i++) {
        const r = refs[i];
        const idx = i;
        const thumb = /^image\//.test(r.media_type || '') && r.url
          ? el('img', { class: 'omni-chip-img', src: r.url, alt: r.name || 'reference' })
          : null;
        const rm = el('button', {
          type: 'button', class: 'omni-chip-rm', text: '×', title: 'Remove reference',
          onclick: () => { refs.splice(idx, 1); renderChips(); },
        });
        chipsRow.append(el('span', { class: 'omni-chip' }, thumb, el('span', { text: r.name || r.id }), rm));
      }
    }

    function addRef(meta) {
      if (!meta || !meta.id) return;
      if (refs.some((x) => x.id === meta.id)) return;
      refs.push({ id: meta.id, url: meta.url, name: meta.name || meta.id, media_type: meta.media_type || '' });
      renderChips();
      input.focus();
    }

    function renderHalt(halt) {
      currentHalt = halt && halt.active ? halt : null;
      haltLine.replaceChildren();
      haltLine.hidden = !currentHalt;
      if (!currentHalt) return;
      haltLine.append(
        el('b', { text: 'FLEET HALT' }),
        el('span', { text: currentHalt.reason || 'Launches paused across all hosts.' }),
      );
    }

    function renderNeedsYou(n) {
      currentNeeds = n || null;
      needsLine.replaceChildren();
      needsLine.hidden = !currentNeeds;
      if (!currentNeeds) return;
      const answerIt = async (answer) => {
        const nid = currentNeeds && currentNeeds.id;
        if (!nid) return;
        try {
          await omniFetch('POST', `/inbox/${encodeURIComponent(nid)}/done`, { answer: answer || undefined, from: 'owner' });
          showNotice(answer ? `Answered ${currentNeeds.agent}: ${answer}` : 'Acknowledged');
          refreshState();
        } catch (err) {
          showNotice(err.message, true);
        }
      };
      const btns = [];
      for (const opt of (currentNeeds.options || []).slice(0, 4)) {
        btns.push(el('button', {
          type: 'button', class: 'omni-need-btn', text: opt,
          onclick: () => answerIt(opt),
        }));
      }
      if (!btns.length) {
        btns.push(el('button', {
          type: 'button', class: 'omni-need-btn', text: currentNeeds.kind === 'decision' ? 'Dismiss' : 'Got it',
          onclick: () => answerIt(null),
        }));
      }
      needsLine.append(
        el('b', { text: currentNeeds.agent || 'agent' }),
        el('span', { class: 'omni-need-q', text: currentNeeds.text || '', title: currentNeeds.text || '', tabindex: '0' }),
        el('span', { class: 'omni-need-opts' }, btns),
      );
    }

    function scrollBottom() {
      const scroller = isShell ? canvas : canvas;
      requestAnimationFrame(() => { scroller.scrollTop = scroller.scrollHeight; });
    }

    async function saveMediaToProject(mediaId, btn) {
      if (!mediaId) return;
      if (btn) btn.disabled = true;
      try {
        const r = await omniFetch('POST', `/media/${encodeURIComponent(mediaId)}/save`, { project: getProject() });
        showNotice(`Saved to ${r.saved_to}`);
      } catch (err) {
        showNotice(err.message, true);
      } finally {
        if (btn) btn.disabled = false;
      }
    }

    function makeActionBar(it) {
      const barEl = el('div', { class: 'omni-actions' });
      if (it.media_id) {
        const saveBtn = el('button', { type: 'button', class: 'omni-act', text: 'Save to project' });
        saveBtn.onclick = () => saveMediaToProject(it.media_id, saveBtn);
        barEl.append(saveBtn);
        const refBtn = el('button', {
          type: 'button', class: 'omni-act', text: 'Use as reference',
          onclick: () => addRef({ id: it.media_id, url: it.url, name: it.name || it.media_id, media_type: it.media_type }),
        });
        barEl.append(refBtn);
      }
      if (it.type === 'text' || it.type === 'code') {
        const cp = el('button', {
          type: 'button', class: 'omni-act', text: 'Copy',
          onclick: () => {
            const txt = it.text || '';
            if (navigator.clipboard) navigator.clipboard.writeText(txt).then(() => showNotice('Copied')).catch(() => showNotice('Copy blocked', true));
          },
        });
        barEl.append(cp);
      }
      return barEl.childNodes.length ? barEl : null;
    }

    function renderCanvasItem(it) {
      const typ = it.type || 'text';
      if (typ === 'code') {
        const pre = el('pre', { class: 'omni-code' },
          el('b', { text: it.language || 'code' }),
          el('code', { text: it.text || '' }),
        );
        return el('div', { class: 'omni-piece' }, pre, makeActionBar(it));
      }
      if (typ === 'image' && it.url) {
        const img = el('img', { class: 'omni-img', src: it.url, alt: it.caption || it.name || 'Generated image', loading: 'lazy' });
        const cap = it.caption ? el('div', { class: 'omni-cap', text: it.caption }) : null;
        return el('div', { class: 'omni-piece omni-media' }, img, cap, makeActionBar(it));
      }
      if (typ === 'video' && it.url) {
        const vid = el('video', { class: 'omni-video', src: it.url, controls: true, preload: 'metadata' });
        const cap = it.caption ? el('div', { class: 'omni-cap', text: it.caption }) : null;
        return el('div', { class: 'omni-piece omni-media' }, vid, cap, makeActionBar(it));
      }
      if ((typ === 'voice' || typ === 'music') && it.url) {
        const audio = el('audio', { src: it.url, preload: 'metadata' });
        const play = el('button', { type: 'button', class: 'omni-play', text: '▶' });
        const dur = el('span', { class: 'omni-dur', text: it.duration_s ? fmtElapsed(it.duration_s) : typ });
        play.onclick = () => {
          if (audio.paused) { audio.play().catch(() => {}); play.textContent = '❚❚'; }
          else { audio.pause(); play.textContent = '▶'; }
        };
        audio.addEventListener('ended', () => { play.textContent = '▶'; });
        const card = el('div', { class: 'omni-audio' }, play, makeStaticWaveSvg(it.media_id || it.url), dur, audio);
        const cap = it.caption ? el('div', { class: 'omni-cap', text: it.caption }) : null;
        return el('div', { class: 'omni-piece' }, card, cap, makeActionBar(it));
      }
      if (typ === 'model_3d') {
        const card = el('div', { class: 'omni-model' },
          el('b', { text: '3D Model' }),
          el('span', { text: it.name || it.caption || 'GLB / STL asset' }),
        );
        return el('div', { class: 'omni-piece' }, card, makeActionBar(it));
      }
      if (typ === 'job') {
        return el('div', { class: 'omni-job' },
          el('b', { text: it.name || it.id || 'job' }),
          el('span', { text: it.state || 'running' }),
          el('code', { text: fmtElapsed(it.elapsed_s) }),
        );
      }
      const p = el('div', { class: 'omni-prose', text: it.text || '' });
      return el('div', { class: 'omni-piece' }, p, makeActionBar(it));
    }

    function appendUserTurn(entry) {
      const ch = entry.channel && entry.channel !== 'text' ? entry.channel : 'text';
      const atts = (entry.attachments || []).length
        ? el('div', { class: 'omni-req-atts' }, (entry.attachments || []).map((a) => (
          /^image\//.test(a.media_type || '') && a.url
            ? el('img', { class: 'omni-req-thumb', src: a.url, alt: a.name || 'ref' })
            : el('span', { class: 'omni-req-file', text: a.name || a.id })
        )))
        : null;
      const node = el('div', { class: 'omni-req' },
        el('small', { text: ch }),
        entry.text ? el('div', { class: 'omni-req-txt', text: entry.text }) : null,
        atts,
      );
      canvas.append(node);
    }

    function makeReasoningNode(text, isOpen, summaryText) {
      const sum = el('summary', { text: summaryText || (isOpen ? 'Thinking…' : 'Thought') });
      const body = el('div', { class: 'omni-think-body', text: text || '' });
      const det = el('details', { class: 'omni-think', open: !!isOpen }, sum, body);
      return { det, sum, body };
    }

    function appendAssistantTurn(entry) {
      const items = Array.isArray(entry.items) && entry.items.length
        ? entry.items
        : (entry.text ? [{ type: 'text', text: entry.text }] : []);
      if (!items.length && !entry.reasoning) return;
      const rcpt = entry.receipt_id || (entry.checkpoint && entry.checkpoint.receipt_id) || '';
      const who = entry.agent
        ? el('div', { class: 'omni-who' },
          el('span', { text: entry.agent }),
          rcpt ? el('code', { class: 'omni-who-rcpt', text: 'cites ' + rcpt, title: 'Reply cites host receipt ' + rcpt }) : null,
        )
        : null;
      const thinkEl = entry.reasoning ? makeReasoningNode(entry.reasoning, false, 'Thought').det : null;
      const wrap = el('div', { class: 'omni-turn' }, who, thinkEl, ...items.map(renderCanvasItem));
      canvas.append(wrap);
    }

    function ensureActiveStream(itemId, whoLabel) {
      if (!activeStream || activeStream.item_id !== itemId) {
        const textEl = el('div', { class: 'omni-prose omni-streaming' });
        const wrap = el('div', { class: 'omni-turn' }, el('div', { class: 'omni-who', text: whoLabel }), textEl);
        canvas.append(wrap);
        activeStream = { item_id: itemId, el: wrap, textEl, text: '', think: null, reasoning: '' };
      }
      return activeStream;
    }

    function handleReasoning(d) {
      const whoLabel = d.agent || (scope === 'omni' ? 'atlas-ingine' : scope);
      const st = ensureActiveStream(d.item_id, whoLabel);
      if (!st.think) {
        st.think = makeReasoningNode('', true, 'Thinking…');
        st.el.insertBefore(st.think.det, st.textEl);
      }
      st.reasoning = d.replace ? (d.text || '') : (st.reasoning + (d.text || ''));
      st.think.body.textContent = st.reasoning;
      scrollBottom();
    }

    function handleDelta(d) {
      const whoLabel = d.agent || (scope === 'omni' ? 'atlas-ingine' : scope);
      const st = ensureActiveStream(d.item_id, whoLabel);
      if (st.think && st.think.det.open) {
        st.think.det.open = false;
        st.think.sum.textContent = 'Thought';
      }
      st.text = d.replace ? (d.text || '') : (st.text + (d.text || ''));
      st.textEl.textContent = st.text;
      scrollBottom();
    }

    function handleBranch(b) {
      if (!b || !b.id) return;
      const proj = getProject();
      if (proj && b.scope && b.scope !== proj && b.scope !== scope) return;
      let rec = branchNodes.get(b.id);
      if (!rec) {
        const badge = el('b', { class: 'omni-branch-badge' });
        const meta = el('span', { class: 'omni-branch-meta' });
        const card = el('div', { class: 'omni-branch-card' }, badge, meta);
        const wrap = el('div', { class: 'omni-turn' },
          el('div', { class: 'omni-who', text: `branch search · ${b.scope || scope}` }),
          card,
        );
        canvas.append(wrap);
        rec = { wrap, badge, meta };
        branchNodes.set(b.id, rec);
      }
      const plan = Array.isArray(b.stages_plan) ? b.stages_plan.join('->') : '5->3->2->1';
      if (b.state === 'running') {
        rec.badge.textContent = `${plan} · stage ${b.stage}/${b.total_stages}`;
        const best = b.best_score != null ? ` · best ${Number(b.best_score).toFixed(2)}` : '';
        rec.meta.textContent = `${b.passing || 0}/${b.width} passing${best} · prefix ${(b.prefix_sha256 || '').slice(0, 8)}`;
      } else {
        const rcpt = b.commit && b.commit.receipt ? ` · ${b.commit.receipt}` : '';
        const win = b.winner ? `winner ${b.winner.branch_id} (score ${Number(b.winner.score).toFixed(2)})` : 'no passing branch';
        rec.badge.textContent = `${plan} · ${b.ok ? 'COMMITTED' : 'FAILED'}${rcpt}`;
        rec.meta.textContent = `${win} · ${b.task || ''}`;
      }
      if (opts.onBranchUpdate) opts.onBranchUpdate(b);
      scrollBottom();
    }

    function handleEmerging(em) {
      if (!em || !em.item_id) return;
      let rec = emergingNodes.get(em.item_id);
      if (!rec) {
        const img = el('img', { class: 'omni-img omni-emerging-img', alt: 'Emerging preview' });
        const label = el('div', { class: 'omni-emerging-lbl' });
        const wrap = el('div', { class: 'omni-turn omni-emerging' },
          el('div', { class: 'omni-piece omni-media' }, img, label));
        canvas.append(wrap);
        rec = { wrap, img, label };
        emergingNodes.set(em.item_id, rec);
      }
      if (em.preview) rec.img.src = em.preview;
      if (em.step != null && em.of != null) rec.label.textContent = `emerging · step ${em.step}/${em.of}`;
      scrollBottom();
    }

    function clearEmerging(itemId) {
      if (itemId && emergingNodes.has(itemId)) {
        emergingNodes.get(itemId).wrap.remove();
        emergingNodes.delete(itemId);
        return;
      }
      if (!itemId) {
        for (const r of emergingNodes.values()) r.wrap.remove();
        emergingNodes.clear();
      }
    }

    function applyState(st) {
      if (!st) return;
      canvas.replaceChildren();
      activeStream = null;
      branchNodes.clear();
      clearEmerging();
      for (const e of st.entries || []) {
        if (e.role === 'user') appendUserTurn(e);
        else if (e.role === 'assistant') appendAssistantTurn(e);
      }
      renderHalt(st.halt);
      renderNeedsYou(st.needs_you);
      currentStatus = st.status || { state: 'ready', word: 'ready', elapsed_s: 0 };
      setWorkingTick(currentStatus.state === 'working', currentStatus.word, currentStatus.elapsed_s);
      syncBarState();
      if (opts.onLedger) opts.onLedger(st.ledger || [], st.ledger_chain || null, st.branches || [], st.ledger_scope || scope);
      scrollBottom();
    }

    async function refreshState() {
      try {
        const proj = getProject();
        const qs = `scope=${encodeURIComponent(scope)}` + (proj ? `&project=${encodeURIComponent(proj)}` : '');
        const st = await omniFetch('GET', `/omni/state?${qs}`);
        applyState(st);
      } catch (err) {
        if (mounted) showNotice('Could not reach Switchboard hub: ' + err.message, true);
      }
    }

    function connectStream() {
      disconnectStream();
      if (!mounted) return;
      const proj = getProject();
      const qs = `scope=${encodeURIComponent(scope)}` + (proj ? `&project=${encodeURIComponent(proj)}` : '');
      es = new EventSource(`/api/omni/stream?${qs}`);
      const onEv = (name, fn) => es.addEventListener(name, (ev) => {
        let d = null;
        try { d = JSON.parse(ev.data); } catch (e) { return; }
        fn(d);
      });
      onEv('request', (d) => {
        appendUserTurn(d);
        scrollBottom();
      });
      onEv('reasoning', handleReasoning);
      onEv('delta', handleDelta);
      onEv('emerging', handleEmerging);
      onEv('branch', handleBranch);
      onEv('ledger', (d) => {
        if (!opts.onLedger || !d) return;
        const curProj = getProject();
        if (curProj && d.scope && d.scope !== curProj && d.scope !== scope) return;
        opts.onLedger(d.entries || null, d.chain || null, null, d.scope || null);
      });
      onEv('item', (d) => {
        if (activeStream && (!d.item_id || activeStream.item_id === d.item_id)) {
          activeStream.el.remove();
          activeStream = null;
        }
        clearEmerging(d.item_id);
        appendAssistantTurn(d);
        if (d.checkpoint && opts.onLedgerAppend) opts.onLedgerAppend(d.checkpoint);
        scrollBottom();
      });
      onEv('done', () => {
        if (activeStream) activeStream = null;
        clearEmerging();
      });
      onEv('error', (d) => {
        if (activeStream && (!d.item_id || activeStream.item_id === d.item_id)) {
          activeStream.el.remove();
          activeStream = null;
        }
        clearEmerging(d.item_id);
        showNotice((d && d.error) || 'Request failed.', true);
      });
      onEv('status', (d) => {
        currentStatus = d || { state: 'ready', word: 'ready', elapsed_s: 0 };
        setWorkingTick(currentStatus.state === 'working', currentStatus.word, currentStatus.elapsed_s);
        syncBarState();
      });
    }

    function disconnectStream() {
      if (es) { try { es.close(); } catch (e) { /* ignore */ } es = null; }
      clearInterval(workTick);
      workTick = null;
    }

    async function submit(channelOverride) {
      const text = input.value.trim();
      if (!text && !refs.length) return;
      const channel = channelOverride || (refs.length && !text ? 'file' : 'text');
      const attIds = refs.map((r) => r.id);
      input.value = '';
      autoGrow();
      refs.length = 0;
      renderChips();
      try {
        const res = await omniFetch('POST', '/omni/prompt', {
          scope: scope === 'omni' ? 'omni' : undefined,
          agent: scope === 'omni' ? undefined : scope,
          project: getProject(),
          text,
          channel,
          attachments: attIds,
        });
        if (res && res.action === 'mode' && res.mode === 'power_user' && opts.onRequestMode) {
          opts.onRequestMode('power_user');
          return;
        }
        if (res && res.action === 'ledger' && opts.onRequestLedger) {
          opts.onRequestLedger(true);
          return;
        }
        if (res && res.offline_media && res.text) {
          showNotice(res.text, false);
        }
      } catch (err) {
        showNotice(err.message, true);
      }
    }

    async function cancelActive() {
      try { await omniFetch('POST', '/omni/cancel', { scope }); } catch (e) { /* ignore */ }
    }

    async function handleFiles(fileList) {
      for (const f of [...(fileList || [])]) {
        try {
          const meta = await uploadFile(f, scope, getProject());
          addRef(meta);
        } catch (err) {
          showNotice(`Attach failed (${f.name}): ${err.message}`, true);
        }
      }
    }

    async function toggleMic() {
      if (listening) {
        listening = false;
        micBtn.classList.remove('active');
        syncBarState();
        if (recorder && recorder.state !== 'inactive') recorder.stop();
        return;
      }
      if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia || typeof MediaRecorder === 'undefined') {
        showNotice('Voice capture is unavailable in this browser context.', true);
        return;
      }
      try {
        recStream = await navigator.mediaDevices.getUserMedia({ audio: true });
        recChunks = [];
        recorder = new MediaRecorder(recStream);
        recorder.ondataavailable = (ev) => { if (ev.data && ev.data.size > 0) recChunks.push(ev.data); };
        recorder.onstop = async () => {
          if (recStream) { recStream.getTracks().forEach((t) => t.stop()); recStream = null; }
          const blob = new Blob(recChunks, { type: recorder.mimeType || 'audio/webm' });
          recChunks = [];
          if (blob.size < 64) return;
          try {
            const res = await transcribeAudio(blob);
            if (res.unsupported) { showNotice(res.error || 'Voice transcription is offline.', false); return; }
            if (res.text) {
              input.value = (input.value ? input.value + ' ' : '') + res.text;
              autoGrow();
              submit('voice');
            }
          } catch (err) {
            showNotice(err.message, true);
          }
        };
        listening = true;
        micBtn.classList.add('active');
        syncBarState();
        recorder.start();
      } catch (err) {
        listening = false;
        micBtn.classList.remove('active');
        syncBarState();
        showNotice('Microphone blocked: ' + err.message, true);
      }
    }

    input.addEventListener('input', autoGrow);
    input.addEventListener('focus', syncBarState);
    input.addEventListener('blur', syncBarState);
    input.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && !e.shiftKey) {
        e.preventDefault();
        submit();
      } else if (e.key === 'Escape') {
        if (currentStatus.state === 'working') { e.preventDefault(); cancelActive(); }
      }
    });
    input.addEventListener('paste', (e) => {
      const files = [...(e.clipboardData ? e.clipboardData.files : [])];
      if (!files.length) return;
      e.preventDefault();
      handleFiles(files);
    });
    micBtn.addEventListener('click', toggleMic);
    fileInput.addEventListener('change', () => {
      if (fileInput.files && fileInput.files.length) handleFiles(fileInput.files);
      fileInput.value = '';
    });

    function onDragOver(e) {
      if (e.dataTransfer && [...e.dataTransfer.types].includes('Files')) {
        e.preventDefault();
        bar.classList.add('dragover');
      }
    }
    function onDragLeave(e) {
      if (!e.relatedTarget || !e.currentTarget.contains(e.relatedTarget)) bar.classList.remove('dragover');
    }
    function onDrop(e) {
      bar.classList.remove('dragover');
      if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files.length) {
        e.preventDefault();
        handleFiles(e.dataTransfer.files);
      }
    }

    return {
      canvas,
      bar,
      input,
      bindDropTarget(node) {
        node.addEventListener('dragover', onDragOver);
        node.addEventListener('dragleave', onDragLeave);
        node.addEventListener('drop', onDrop);
      },
      mount() {
        mounted = true;
        refreshState();
        connectStream();
      },
      unmount() {
        mounted = false;
        disconnectStream();
        if (recorder && recorder.state !== 'inactive') { try { recorder.stop(); } catch (e) { /* ignore */ } }
        if (recStream) { recStream.getTracks().forEach((t) => t.stop()); recStream = null; }
        listening = false;
        micBtn.classList.remove('active');
        clearTimeout(noticeTimer);
      },
      focus() { input.focus(); },
      refresh: refreshState,
      cancelActive,
    };
  }

  /* ---------- Global Switchboard Prompt Mode shell (Ctrl+F10 <-> Power User Mode) ---------- */
  let SHELL = null;

  function mountShell(opts) {
    if (SHELL) return SHELL;
    opts = opts || {};

    let mode = 'power_user';
    let ledgerItems = [];
    let ledgerChain = null;
    let ledgerScope = 'omni';
    let branchItems = [];
    let ledgerPinned = false;
    let prevFocus = null;
    let cornerDwell = null, cornerLinger = null;
    let edgeDwell = null, edgeLinger = null;

    // Top-left status pill: hidden at rest (zero chrome). Shown ONLY while working or listening.
    const statusDot = el('i');
    const statusTxt = el('span');
    const statusPill = el('div', { class: 'omni-status', id: 'omni-status', hidden: true }, statusDot, statusTxt);

    // Top-right 56x56 reveal corner -> reveals "all tools" (Ctrl+F10) button after 300ms dwell, lingers 900ms
    const toggleBtn = el('button', {
      class: 'omni-toggle',
      id: 'omni-toggle',
      type: 'button',
      title: 'Switch to Power User Mode (Ctrl+F10)',
    }, el('span', { text: 'all tools' }), el('kbd', { text: lsGet(LS_KEY) || DEFAULT_KEY }));
    const cornerZone = el('div', { class: 'omni-corner', id: 'omni-corner', 'aria-hidden': 'true' });

    // Bottom 6px reveal edge -> slides up monotonic Verified Ledger strip (also toggled by L or "show my history")
    const ledgerChainBadge = el('span', { class: 'omni-ledger-chain', id: 'omni-ledger-chain' });
    const ledgerList = el('div', { class: 'omni-ledger-list' });
    const ledgerStrip = el('div', { class: 'omni-ledger', id: 'omni-ledger', role: 'region', 'aria-label': 'Verified Ledger' },
      el('span', { class: 'omni-ledger-head', text: 'Verified Ledger' }),
      ledgerChainBadge,
      ledgerList,
    );
    const edgeZone = el('div', { class: 'omni-edge', id: 'omni-edge', 'aria-hidden': 'true' });

    function renderLedger() {
      ledgerList.replaceChildren();
      if (ledgerChain) {
        const ok = ledgerChain.ok !== false;
        const head = String(ledgerChain.head_hash || '').slice(0, 8);
        ledgerChainBadge.textContent = `${ledgerScope} · SHA-256 ${ok ? 'OK' : 'TAMPERED'} #${ledgerChain.head_seq || 0}${head ? ' ' + head : ''}`;
        ledgerChainBadge.className = 'omni-ledger-chain ' + (ok ? 'ok' : 'bad');
      } else {
        ledgerChainBadge.textContent = '';
      }
      if (!ledgerItems.length && !branchItems.length) {
        ledgerList.append(el('span', { class: 'omni-ledger-empty', text: 'No verified entries yet.' }));
        return;
      }
      for (const b of branchItems.slice(0, 4)) {
        const plan = Array.isArray(b.stages_plan) ? b.stages_plan.join('->') : '5->3->2->1';
        const win = b.winner ? `${Number(b.winner.score).toFixed(2)}` : (b.state === 'running' ? `s${b.stage}/${b.total_stages}` : 'fail');
        const mark = el('span', { class: 'omni-lmark ' + (b.ok ? 'v-verified' : (b.state === 'running' ? 'v-unverified' : 'v-failed')) });
        ledgerList.append(el('span', { class: 'omni-litem omni-lbranch', title: `${b.id}: ${b.task || ''}` },
          mark,
          el('b', { text: plan }),
          el('span', { text: win }),
          el('small', { text: (b.id || '').slice(0, 12) }),
        ));
      }
      for (const cp of ledgerItems.slice(-24)) {
        const ver = cp.verification || 'unverified';
        const verLabel = ver === 'cited' ? 'cites a receipt' : ver;
        const mark = el('span', { class: 'omni-lmark v-' + ver, title: verLabel });
        const typ = cp.entry_type && cp.entry_type !== 'checkpoint' ? cp.entry_type : '';
        const rcpt = cp.receipt_id || '';
        ledgerList.append(el('span', { class: 'omni-litem', title: `${cp.label || cp.key || ''} · ${verLabel} (${cp.created_at || ''})` },
          mark,
          el('b', { text: '#' + cp.sequence }),
          typ ? el('span', { class: 'omni-ltype', text: typ }) : null,
          el('span', { text: cp.label || cp.key || 'checkpoint' }),
          rcpt ? el('code', { class: 'omni-lrcpt', text: ver === 'cited' ? 'cites ' + rcpt : rcpt }) : null,
          el('small', { text: fmtTimeShort(cp.created_at) }),
        ));
      }
    }

    function updateStatusPill(st) {
      if (!st || (st.state !== 'working' && st.state !== 'listening')) {
        statusPill.hidden = true;
        return;
      }
      statusPill.hidden = false;
      statusPill.setAttribute('data-state', st.state);
      const sec = st.state === 'working' && st.elapsed_s ? ` · ${fmtElapsed(st.elapsed_s)}` : '';
      statusTxt.textContent = (st.word || st.state) + sec;
    }

    function setToggleRevealed(on) {
      toggleBtn.classList.toggle('revealed', !!on);
    }

    function setLedgerRevealed(on) {
      ledgerStrip.classList.toggle('revealed', !!(on || ledgerPinned));
    }

    // Reveal corner hover dwell/linger (300ms / 900ms)
    function enterCorner() {
      clearTimeout(cornerLinger);
      if (toggleBtn.classList.contains('revealed')) return;
      clearTimeout(cornerDwell);
      cornerDwell = setTimeout(() => setToggleRevealed(true), REVEAL_DWELL_MS);
    }
    function leaveCorner() {
      clearTimeout(cornerDwell);
      clearTimeout(cornerLinger);
      cornerLinger = setTimeout(() => setToggleRevealed(false), REVEAL_LINGER_MS);
    }
    cornerZone.addEventListener('mouseenter', enterCorner);
    cornerZone.addEventListener('mouseleave', leaveCorner);
    toggleBtn.addEventListener('mouseenter', () => { clearTimeout(cornerLinger); });
    toggleBtn.addEventListener('mouseleave', leaveCorner);

    // Bottom edge reveal dwell/linger (300ms / 900ms)
    function enterEdge() {
      clearTimeout(edgeLinger);
      if (ledgerStrip.classList.contains('revealed')) return;
      clearTimeout(edgeDwell);
      edgeDwell = setTimeout(() => setLedgerRevealed(true), REVEAL_DWELL_MS);
    }
    function leaveEdge() {
      clearTimeout(edgeDwell);
      clearTimeout(edgeLinger);
      edgeLinger = setTimeout(() => setLedgerRevealed(false), REVEAL_LINGER_MS);
    }
    edgeZone.addEventListener('mouseenter', enterEdge);
    edgeZone.addEventListener('mouseleave', leaveEdge);
    ledgerStrip.addEventListener('mouseenter', () => { clearTimeout(edgeLinger); });
    ledgerStrip.addEventListener('mouseleave', leaveEdge);

    const surface = createSurface({
      scope: 'omni',
      isShell: true,
      getProject: opts.getProject || (() => 'switchboard'),
      onStatusChange: updateStatusPill,
      onLedger: (rows, chain, brs, lscope) => {
        const curProj = (opts.getProject ? opts.getProject() : 'switchboard') || '';
        if (brs === null && lscope === 'omni' && curProj && ledgerScope === curProj) {
          // A live omni checkpoint arrived while displaying the page's project ledger: keep project rows/scope
          // and merge the worst-case chain verdict.
          if (chain && ledgerChain) ledgerChain = { ...ledgerChain, ok: ledgerChain.ok !== false && chain.ok !== false };
          renderLedger();
          return;
        }
        if (Array.isArray(rows)) ledgerItems = rows;
        if (chain) ledgerChain = chain;
        if (Array.isArray(brs)) branchItems = brs;
        if (lscope) ledgerScope = lscope;
        renderLedger();
      },
      onLedgerAppend: (cp) => { ledgerItems.push(cp); renderLedger(); },
      onBranchUpdate: (b) => {
        const idx = branchItems.findIndex((x) => x.id === b.id);
        if (idx >= 0) branchItems[idx] = { ...branchItems[idx], ...b };
        else branchItems.unshift(b);
        branchItems = branchItems.slice(0, 8);
        renderLedger();
      },
      onRequestMode: (m) => setMode(m),
      onRequestLedger: (on) => { ledgerPinned = !!on; setLedgerRevealed(on); },
    });

    const shell = el('div', { class: 'omni-shell', id: 'omni-shell', hidden: true },
      statusPill,
      cornerZone,
      toggleBtn,
      surface.canvas,
      surface.bar,
      edgeZone,
      ledgerStrip,
    );
    surface.bindDropTarget(shell);
    document.body.append(shell);

    toggleBtn.addEventListener('click', () => setMode('power_user'));

    function setMode(next, persist) {
      next = next === 'prompt' ? 'prompt' : 'power_user';
      const changed = next !== mode;
      if (next === 'prompt' && mode !== 'prompt') {
        prevFocus = document.activeElement && document.activeElement !== document.body ? document.activeElement : null;
      }
      mode = next;
      if (persist !== false) lsSet(LS_MODE, mode);
      clearTimeout(cornerDwell); clearTimeout(cornerLinger);
      clearTimeout(edgeDwell); clearTimeout(edgeLinger);
      ledgerPinned = false;
      setToggleRevealed(false);
      setLedgerRevealed(false);
      statusPill.hidden = true;
      const isPrompt = mode === 'prompt';
      document.body.classList.toggle('omni-mode', isPrompt);
      document.documentElement.classList.toggle('omni-mode', isPrompt);
      shell.hidden = !isPrompt;
      document.title = isPrompt ? 'Switchboard · Prompt' : 'Switchboard';
      if (isPrompt) {
        surface.mount();
        requestAnimationFrame(() => surface.focus());
      } else {
        surface.unmount();
        requestAnimationFrame(() => {
          window.dispatchEvent(new Event('resize'));
          if (prevFocus && document.contains(prevFocus) && typeof prevFocus.focus === 'function') {
            try { prevFocus.focus(); } catch (e) { /* ignore */ }
          }
          prevFocus = null;
        });
      }
      if (changed && opts.onModeChange) opts.onModeChange(mode);
    }

    function toggleMode() {
      setMode(mode === 'prompt' ? 'power_user' : 'prompt');
    }

    // Global capture-phase key handler so Ctrl+F10 works everywhere, including inside terminals
    window.addEventListener('keydown', (e) => {
      if (matchesModeKey(e)) {
        e.preventDefault();
        e.stopPropagation();
        toggleMode();
        return;
      }
      if (mode !== 'prompt') return;
      const ae = document.activeElement;
      const typing = ae && (ae.tagName === 'INPUT' || ae.tagName === 'TEXTAREA' || ae.isContentEditable);
      if (!typing && !e.ctrlKey && !e.altKey && !e.metaKey && (e.key === 'l' || e.key === 'L')) {
        e.preventDefault();
        ledgerPinned = !ledgerPinned;
        setLedgerRevealed(ledgerPinned);
      } else if (!typing && !e.ctrlKey && !e.altKey && !e.metaKey && e.key === ' ') {
        e.preventDefault();
        surface.focus();
      } else if (e.key === 'Escape' && ledgerPinned) {
        ledgerPinned = false;
        setLedgerRevealed(false);
      }
    }, true);

    // Initial landing mode: ?mode=prompt|power_user overrides; else remember localStorage (defaults to power_user).
    const qMode = new URLSearchParams(location.search).get('mode');
    const saved = lsGet(LS_MODE);
    const initial = (qMode === 'prompt' || qMode === 'power_user')
      ? qMode
      : ((saved === 'prompt' || saved === 'power_user') ? saved : (opts.defaultMode || 'power_user'));
    setMode(initial, false);

    // Sync Power User topbar toggle keycap with saved mode keybind
    const syncTopbarKey = () => {
      const key = lsGet(LS_KEY) || DEFAULT_KEY;
      const tbKbd = document.querySelector('#tb-omni kbd');
      if (tbKbd) tbKbd.textContent = key;
      const tbBtn = document.getElementById('tb-omni');
      if (tbBtn) tbBtn.title = `Switch to Prompt Mode (${key})`;
      toggleBtn.title = `Switch to Power User Mode (${key})`;
      const tgKbd = toggleBtn.querySelector('kbd');
      if (tgKbd) tgKbd.textContent = key;
    };
    syncTopbarKey();

    SHELL = {
      el: shell,
      get mode() { return mode; },
      setMode,
      toggleMode,
      refresh: () => surface.refresh(),
    };
    return SHELL;
  }

  /* ---------- Per-agent native multimodal pane inside Power User Mode (zero PTY/xterm) ---------- */
  function mountPane(container, agentId, opts) {
    opts = opts || {};
    const surface = createSurface({
      scope: agentId,
      isShell: false,
      getProject: opts.getProject || (() => 'switchboard'),
    });
    const wrap = el('div', { class: 'omni-pane' }, surface.canvas, surface.bar);
    surface.bindDropTarget(wrap);
    container.replaceChildren(wrap);
    surface.mount();
    return {
      el: wrap,
      focus: () => surface.focus(),
      refresh: () => surface.refresh(),
      destroy() {
        surface.unmount();
        wrap.remove();
      },
    };
  }

  window.AtlasOmni = {
    mountShell,
    mountPane,
    matchesModeKey,
    getModeKey: () => lsGet(LS_KEY) || DEFAULT_KEY,
    setModeKey(spec) {
      const key = spec || DEFAULT_KEY;
      lsSet(LS_KEY, key);
      const k = document.querySelector('#omni-toggle kbd');
      if (k) k.textContent = key;
      const tk = document.querySelector('#tb-omni kbd');
      if (tk) tk.textContent = key;
      const tb = document.getElementById('tb-omni');
      if (tb) tb.title = `Switch to Prompt Mode (${key})`;
      const tg = document.getElementById('omni-toggle');
      if (tg) tg.title = `Switch to Power User Mode (${key})`;
    },
  };
})();
