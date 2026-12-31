/* Switchboard First-Class League (#/league) & Monkey Gym / Cantorian Primitives (#/gym) Views.
 * Plain vanilla JS, no build step, zero innerHTML on untrusted text, zero window.prompt/alert/confirm.
 * Hub owns all state; UI reads revisioned snapshots + monotonic event cursor and preserves filters on reconnect. */
'use strict';

(function () {
  const enc = encodeURIComponent;

  function h(tag, props, ...kids) {
    const e = document.createElement(tag);
    if (props) {
      for (const [k, v] of Object.entries(props)) {
        if (v == null || v === false) continue;
        if (k === 'class') e.className = v;
        else if (k === 'text') e.textContent = v;
        else if (k.startsWith('on') && typeof v === 'function') e.addEventListener(k.slice(2), v);
        else if (v === true) e.setAttribute(k, '');
        else e.setAttribute(k, String(v));
      }
    }
    for (const kid of kids.flat(Infinity)) if (kid != null && kid !== false) e.append(kid);
    return e;
  }

  function lsGet(k, d = '') { try { const v = localStorage.getItem(k); return v == null ? d : v; } catch (_) { return d; } }
  function lsSet(k, v) { try { localStorage.setItem(k, String(v)); } catch (_) {} }

  async function apiReq(method, path, body) {
    const opts = { method, cache: 'no-store', headers: {} };
    if (body !== undefined) {
      opts.headers['Content-Type'] = 'application/json';
      opts.body = JSON.stringify(body);
    }
    const resp = await fetch('/api' + path, opts);
    const txt = await resp.text();
    let data = null;
    try { data = txt ? JSON.parse(txt) : null; } catch (_) {}
    if (!resp.ok) throw new Error((data && (data.error || data.message)) || `HTTP ${resp.status}`);
    return data;
  }

  function showToast(msg, kind) {
    if (typeof window.__sbToast === 'function') { window.__sbToast(msg, kind); return; }
    const box = document.getElementById('toasts');
    if (!box) return;
    const t = h('div', { class: 'toast' + (kind === 'err' ? ' err' : ''), text: msg });
    box.append(t);
    setTimeout(() => t.remove(), 4200);
  }

  function belnapPill(state, extraLabel) {
    const st = String(state || 'U').toUpperCase();
    const cls = st === 'T' ? 'lg-b lg-b-t' : st === 'F' ? 'lg-b lg-b-f' : st === 'B' ? 'lg-b lg-b-b' : st === 'EMPTY' ? 'lg-b lg-b-e' : 'lg-b lg-b-u';
    return h('span', { class: cls, text: extraLabel ? `[${st}:${extraLabel}]` : `[${st}]` });
  }

  function fmtCostCell(c) {
    if (c == null || c === '') return 'unknown';
    if (typeof c === 'number') return String(c);
    return String(c);
  }

  function extractCostParts(obj) {
    const c = (obj && (obj.cost || obj.cost_summary || (obj.meta && (obj.meta.cost || obj.meta.cost_summary)))) || {};
    return {
      raw: c.raw ?? c.raw_delta ?? c.raw_gain ?? null,
      overhead: c.overhead ?? c.index_overhead_net ?? c.rent ?? null,
      paid: c.paid ?? c.paid_net ?? c.paid_improvement ?? c.net ?? null,
      unknown: c.unknown ?? (c.cost_unknown ? 'yes' : null),
    };
  }

  function projectList() {
    const map = window.__sbProjectsMap;
    if (map && map.size) return [...map.values()].filter((p) => !p.archived).map((p) => ({ id: p.id, name: p.name || p.id }));
    return [];
  }

  function defaultProject(initialPid, storageKey) {
    if (initialPid) return initialPid;
    const saved = lsGet(storageKey);
    if (saved) return saved;
    const ps = projectList();
    if (ps.some((p) => p.id === 'switchboard')) return 'switchboard';
    return (ps[0] && ps[0].id) || 'default';
  }

  /* ===================== FIRST-CLASS LEAGUE VIEW (#/league[/:pid][/view/:vid]) ===================== */
  function leagueView(initialPid, initialViewId) {
    let pid = defaultProject(initialPid, 'sb.league.pid');
    let tab = initialViewId ? 'views' : lsGet('sb.league.tab', 'divisions');
    let selectedDiv = lsGet('sb.league.div.' + pid, '');
    let selectedViewId = initialViewId || lsGet('sb.league.view.' + pid, '');
    let selectedViewTab = '';
    let viewHistory = [];
    let filterText = '';
    let alive = true;
    let state = { board: null, nogoods: [], pockets: [], advisories: [], tattles: [], gymLinks: [], viewsMeta: { views: [], errors: [], default_view: '' }, activeView: null, viewErr: '' };

    const projSel = h('select', { class: 'gl-select', 'aria-label': 'Project' });
    const searchInp = h('input', { class: 'gl-search', type: 'search', placeholder: 'Filter divisions, entries, regimes, views, witnesses…' });
    const refreshBtn = h('button', { class: 'btn', type: 'button', text: 'Refresh' });
    const gymLink = h('a', { class: 'btn', href: '#/gym/' + enc(pid), text: 'Open Gym / Cantorians →' });
    const statusStrip = h('div', { class: 'lg-strip' });
    const attentionBox = h('div', { class: 'lg-attn-row' });
    const tabBtns = {};
    for (const [k, lbl] of [['divisions', 'Divisions'], ['views', 'Research Views'], ['nogoods', 'Brine Nogoods'], ['pockets', 'Carryover Pockets'], ['birds', 'Birds']]) {
      tabBtns[k] = h('button', {
        type: 'button',
        class: 'btn' + (tab === k ? ' on' : ''),
        text: lbl,
        onclick: () => {
          tab = k;
          lsSet('sb.league.tab', k);
          updateTabs();
          if (k === 'views') loadSelectedView();
          else renderBody();
        },
      });
    }
    const listEl = h('div', { class: 'gl-list' });
    const detailEl = h('div', { class: 'gl-detail' });

    const el = h('div', { class: 'gl-wrap' },
      h('div', { class: 'gl-head' },
        h('div', { class: 'gl-title-row' },
          h('a', { class: 'back', href: '#/', text: '← Overview' }),
          h('h1', { class: 'gl-h1', text: 'League' }),
          h('span', { class: 'gl-meta muted', text: 'Authoritative competition record · Belnap T/F/B/U · ranking never auto-activates' }),
          gymLink,
          refreshBtn,
        ),
        h('div', { class: 'gl-controls' },
          projSel,
          searchInp,
          h('div', { class: 'gl-tabs' }, ...Object.values(tabBtns)),
        ),
        statusStrip,
      ),
      attentionBox,
      h('div', { class: 'gl-grid' }, listEl, detailEl),
    );

    function syncProjects() {
      const ps = projectList();
      if (pid && !ps.some((p) => p.id === pid)) ps.unshift({ id: pid, name: pid });
      const sig = ps.map((p) => p.id).join('|');
      if (projSel.dataset.sig !== sig) {
        projSel.dataset.sig = sig;
        projSel.replaceChildren(...ps.map((p) => h('option', { value: p.id, text: p.name })));
      }
      if (projSel.value !== pid) projSel.value = pid;
      gymLink.setAttribute('href', '#/gym/' + enc(pid));
    }

    function updateTabs() {
      for (const [k, b] of Object.entries(tabBtns)) b.classList.toggle('on', tab === k);
    }

    projSel.addEventListener('change', () => {
      pid = projSel.value;
      lsSet('sb.league.pid', pid);
      selectedDiv = lsGet('sb.league.div.' + pid, '');
      selectedViewId = lsGet('sb.league.view.' + pid, '');
      selectedViewTab = '';
      viewHistory = [];
      const target = '#/league/' + enc(pid);
      if (location.hash !== target) history.replaceState(null, '', target);
      syncProjects();
      loadAll();
    });
    searchInp.addEventListener('input', () => { filterText = searchInp.value.trim().toLowerCase(); renderBody(); });
    refreshBtn.addEventListener('click', () => loadAll());

    async function loadSelectedView() {
      const meta = state.viewsMeta || { views: [], errors: [], default_view: '' };
      const list = meta.views || [];
      if (!list.length) {
        state.activeView = null;
        state.viewErr = '';
        renderBody();
        return;
      }
      if (!selectedViewId || !list.some((x) => x.id === selectedViewId)) {
        selectedViewId = (meta.default_view && list.some((x) => x.id === meta.default_view)) ? meta.default_view : list[0].id;
      }
      lsSet('sb.league.view.' + pid, selectedViewId);
      const target = `#/league/${enc(pid)}/view/${enc(selectedViewId)}`;
      if (tab === 'views' && location.hash !== target) history.replaceState(null, '', target);
      try {
        const res = await apiReq('GET', `/projects/${enc(pid)}/league/views/${enc(selectedViewId)}`);
        if (!alive) return;
        state.activeView = (res && res.view) || null;
        state.viewErr = '';
      } catch (e) {
        if (!alive) return;
        state.activeView = null;
        state.viewErr = e.message || String(e);
      }
      renderBody();
    }

    function navigateView(nextId, nextTab) {
      if (!nextId) return;
      if (selectedViewId && selectedViewId !== nextId) {
        const curMeta = (state.viewsMeta && state.viewsMeta.views || []).find((x) => x.id === selectedViewId);
        viewHistory.push({ id: selectedViewId, title: (curMeta && curMeta.title) || selectedViewId });
        if (viewHistory.length > 20) viewHistory.shift();
      }
      selectedViewId = nextId;
      selectedViewTab = nextTab || '';
      tab = 'views';
      lsSet('sb.league.tab', 'views');
      updateTabs();
      loadSelectedView();
    }

    async function loadAll() {
      if (!pid) return;
      syncProjects();
      try {
        const [board, ng, pk, adv, tat, gym, viewsMeta] = await Promise.all([
          apiReq('GET', `/projects/${enc(pid)}/league`).catch(() => null),
          apiReq('GET', `/projects/${enc(pid)}/league/nogoods`).catch(() => ({ nogoods: [] })),
          apiReq('GET', `/projects/${enc(pid)}/league/pockets`).catch(() => ({ pockets: [] })),
          apiReq('GET', `/projects/${enc(pid)}/league/advisories`).catch(() => ({ advisories: [] })),
          apiReq('GET', `/projects/${enc(pid)}/league/tattles`).catch(() => ({ tattles: [] })),
          apiReq('GET', `/projects/${enc(pid)}/gym/records?kind=cantorian`).catch(() => ({ records: [] })),
          apiReq('GET', `/projects/${enc(pid)}/league/views`).catch(() => ({ views: [], errors: [], default_view: '' })),
        ]);
        if (!alive) return;
        const vm = viewsMeta || { views: [], errors: [], default_view: '' };
        state = {
          board: board || {},
          nogoods: (ng && (ng.nogoods || ng.items)) || (board && board.nogoods) || [],
          pockets: (pk && (pk.pockets || pk.items)) || [],
          advisories: (adv && (adv.advisories || adv.items)) || [],
          tattles: (tat && (tat.tattles || tat.items)) || [],
          cantorians: (gym && gym.records) || [],
          cursor: (gym && gym.cursor) || 0,
          viewsMeta: vm,
          activeView: state.activeView,
          viewErr: '',
        };
        const vCnt = (vm.views || []).length;
        tabBtns.views.textContent = vCnt ? `Research Views (${vCnt})` : 'Research Views';
        renderStrip();
        renderAttention();
        if (tab === 'views') await loadSelectedView();
        else renderBody();
      } catch (err) {
        if (!alive) return;
        detailEl.replaceChildren(h('p', { class: 'muted', text: 'Could not load League: ' + (err.message || err) }));
      }
    }

    function renderStrip() {
      statusStrip.replaceChildren();
      const b = state.board || {};
      const loop = b.loop || {};
      const corr = b.corridor || {};
      const divs = b.divisions || [];
      const openAdv = state.advisories.filter((a) => String(a.status || '').toUpperCase() === 'OPEN');
      const openTat = state.tattles.filter((t) => String(t.status || '').toUpperCase() === 'OPEN');
      const unported = state.pockets.filter((p) => String(p.status || '').toUpperCase() === 'UNPORTED_CARRYOVER');
      const pills = [
        ['project', pid],
        ['env', loop.env_mode || 'default'],
        ['divisions', String(divs.length)],
        ['views', String(((state.viewsMeta && state.viewsMeta.views) || []).length)],
        ['nogoods', String(state.nogoods.length)],
        ['pockets', `${state.pockets.length}${unported.length ? ` (${unported.length} unported)` : ''}`],
        ['advisories', `${openAdv.length}/2`],
        ['tattles', `${openTat.length}/1`],
        ['cantorians', String((state.cantorians || []).length)],
      ];
      if (corr.window_pct != null) pills.push(['telescope', `${corr.window_pct}% (${corr.regime || 'nominal'})`]);
      if (state.cursor) pills.push(['cursor', '#' + state.cursor]);
      for (const [k, v] of pills) {
        statusStrip.append(h('span', { class: 'lg-kv' }, h('span', { class: 'muted', text: k + ' ' }), h('strong', { text: v })));
      }
    }

    function renderAttention() {
      attentionBox.replaceChildren();
      const openAdv = state.advisories.filter((a) => String(a.status || '').toUpperCase() === 'OPEN').slice(0, 2);
      const openTat = state.tattles.filter((t) => String(t.status || '').toUpperCase() === 'OPEN').slice(0, 1);
      if (!openAdv.length && !openTat.length) { attentionBox.hidden = true; return; }
      attentionBox.hidden = false;

      for (const t of openTat) {
        const btns = h('div', { class: 'lg-actions' });
        for (const [act, lbl] of [['review', 'Review'], ['keep', 'Keep'], ['defer', 'Defer']]) {
          const bt = h('button', { class: 'btn small' + (act === 'review' ? ' primary' : ''), type: 'button', text: lbl });
          bt.onclick = async () => {
            bt.disabled = true;
            try {
              await apiReq('POST', `/projects/${enc(pid)}/league/tattles/${enc(t.id)}/decide`, { disposition: act });
              showToast(`Tattle ${t.id} → ${act}`);
              loadAll();
            } catch (e) { showToast(e.message, 'err'); bt.disabled = false; }
          };
          btns.append(bt);
        }
        attentionBox.append(h('div', { class: 'lg-attn tattle' },
          h('div', { class: 'lg-attn-h' },
            h('span', { class: 'gl-risk high', text: 'OWNER ATTENTION · TATTLE' }),
            h('span', { class: 'gl-id', text: t.id || '' }),
            h('span', { class: 'muted small', text: t.division || '' }),
          ),
          h('div', { class: 'lg-attn-body', text: t.summary || t.message || t.title || '' }),
          btns,
        ));
      }

      for (const a of openAdv) {
        const btns = h('div', { class: 'lg-actions' });
        const acc = h('button', { class: 'btn small primary', type: 'button', text: 'Accept for review' });
        const def = h('button', { class: 'btn small', type: 'button', text: 'Defer' });
        acc.onclick = async () => {
          acc.disabled = true;
          try {
            await apiReq('POST', `/projects/${enc(pid)}/league/advisories/${enc(a.id)}/accept-for-review`, {});
            showToast(`Advisory ${a.id} accepted for review`);
            loadAll();
          } catch (e) { showToast(e.message, 'err'); acc.disabled = false; }
        };
        def.onclick = async () => {
          def.disabled = true;
          try {
            await apiReq('POST', `/projects/${enc(pid)}/league/advisories/${enc(a.id)}/defer`, { reason: 'deferred from League UI' });
            showToast(`Advisory ${a.id} deferred`);
            loadAll();
          } catch (e) { showToast(e.message, 'err'); def.disabled = false; }
        };
        btns.append(acc, def);
        attentionBox.append(h('div', { class: 'lg-attn adv' },
          h('div', { class: 'lg-attn-h' },
            h('span', { class: 'gl-risk med', text: 'ADVISORY (READ-ONLY · CAP 2)' }),
            h('span', { class: 'gl-id', text: a.id || '' }),
            h('span', { class: 'muted small', text: a.division || a.rule_id || '' }),
          ),
          h('div', { class: 'lg-attn-body', text: a.summary || a.title || a.rationale || '' }),
          a.missing_witness ? h('div', { class: 'small muted', text: 'Missing witness: ' + a.missing_witness }) : null,
          btns,
        ));
      }
    }

    function renderBody() {
      listEl.replaceChildren();
      detailEl.replaceChildren();
      const b = state.board || {};
      const q = filterText;

      if (tab === 'views') {
        const vm = state.viewsMeta || { views: [], errors: [] };
        const allViews = vm.views || [];
        const items = allViews.filter((v) => !q || `${v.id} ${v.title} ${v.subtitle || ''} ${v.section || ''} ${v.division || ''} ${v.status || ''}`.toLowerCase().includes(q));
        if (!allViews.length) {
          listEl.append(h('p', { class: 'muted pad', text: 'No project-local Research Views configured.' }));
          detailEl.append(
            h('h2', { class: 'gl-dh2', text: 'Research Views (Pure Typed JSON)' }),
            h('p', { class: 'muted', text: 'Add a project-local manifest at .switchboard/league_views.json (schema sb_league_views_manifest_v1) or register views via `sb league-views register` to display KPIs, comparison tables, multi-series SVG charts, matrices, timelines, drilldowns, and live sb_local_checks_v1 status right inside League.' }),
          );
          if ((vm.errors || []).length) {
            detailEl.append(h('div', { class: 'lv-callout lv-b-warn' },
              h('div', { class: 'lv-callout-h', text: `Validation notices (${vm.errors.length})` }),
              h('ul', { class: 'lv-ul' }, ...vm.errors.map((er) => h('li', { text: `${er.id || er.relpath || er.source}: ${er.error}` }))),
            ));
          }
          return;
        }
        const groups = new Map();
        for (const v of items) {
          const gk = v.pinned ? 'Pinned / Home' : (v.section || 'Views');
          if (!groups.has(gk)) groups.set(gk, []);
          groups.get(gk).push(v);
        }
        if (!items.length) listEl.append(h('p', { class: 'muted pad', text: 'No views match filter.' }));
        for (const [gName, gItems] of groups.entries()) {
          listEl.append(h('div', { class: 'lv-nav-sec', text: `${gName} (${gItems.length})` }));
          for (const v of gItems) {
            const on = v.id === selectedViewId;
            const stCls = v.status === 'fail' ? 'high' : (v.status === 'warn' ? 'med' : 'low');
            listEl.append(h('button', {
              type: 'button',
              class: 'gl-row' + (on ? ' on' : ''),
              onclick: () => { selectedViewId = v.id; selectedViewTab = ''; viewHistory = []; loadSelectedView(); },
            },
              h('div', { class: 'gl-row-top' },
                v.home ? h('span', { class: 'lv-pin-tag', text: 'HOME' }) : (v.pinned ? h('span', { class: 'lv-pin-tag', text: 'PIN' }) : null),
                h('span', { class: 'gl-id', text: v.id }),
                h('span', { class: 'gl-risk ' + stCls, text: (v.status || 'ok').toUpperCase() }),
              ),
              h('div', { class: 'gl-row-term', text: v.title }),
              v.subtitle ? h('div', { class: 'muted small', text: v.subtitle.slice(0, 96) }) : null,
            ));
          }
        }
        if ((vm.errors || []).length) {
          listEl.append(h('div', { class: 'lv-nav-err', text: `${vm.errors.length} view file(s) failed validation (isolated)` }));
        }
        if (state.viewErr) {
          detailEl.append(h('div', { class: 'lv-callout lv-b-fail' },
            h('div', { class: 'lv-callout-h', text: 'Could not load view ' + selectedViewId }),
            h('p', { class: 'gl-sec-p', text: state.viewErr }),
          ));
        } else if (state.activeView && window.SwitchboardLeagueViews) {
          const prev = viewHistory.length ? viewHistory[viewHistory.length - 1] : null;
          detailEl.append(window.SwitchboardLeagueViews.renderView(state.activeView, {
            initialTab: selectedViewTab,
            onNavigate: navigateView,
            onBack: prev ? () => {
              const p = viewHistory.pop();
              selectedViewId = p.id;
              selectedViewTab = '';
              loadSelectedView();
            } : null,
            backLabel: prev ? prev.title : '',
          }));
        } else {
          detailEl.append(h('p', { class: 'muted', text: 'Loading view…' }));
        }
        return;
      }

      if (tab === 'nogoods') {
        const items = state.nogoods.filter((n) => !q || JSON.stringify(n).toLowerCase().includes(q));
        if (!items.length) {
          listEl.append(h('p', { class: 'muted pad', text: 'No Brine nogoods recorded.' }));
          detailEl.append(h('p', { class: 'muted', text: 'Regime-scoped Brine nogoods prevent blind repeats without permanent tombstones across regime shifts.' }));
          return;
        }
        items.forEach((n) => {
          listEl.append(h('div', { class: 'gl-row' },
            h('div', { class: 'gl-row-top' },
              h('span', { class: 'gl-id', text: n.id || '' }),
              h('span', { class: 'gl-risk ' + (n.severity === 'BRINE_HARD' ? 'high' : 'med'), text: n.severity || 'NOGOOD' }),
              h('span', { class: 'gl-conf', text: n.division || '*' }),
            ),
            h('div', { class: 'gl-row-term', text: n.rule || n.reason || '' }),
          ));
        });
        detailEl.append(
          h('h2', { class: 'gl-dh2', text: `Brine Nogoods (${items.length})` }),
          ...items.map((n) => h('div', { class: 'gl-subcard' },
            h('div', { class: 'gl-dhead' },
              h('span', { class: 'gl-id', text: n.id || '' }),
              h('span', { class: 'gl-risk ' + (n.severity === 'BRINE_HARD' ? 'high' : 'med'), text: n.severity || 'BRINE' }),
              h('span', { class: 'gl-pill', text: `division: ${n.division || '*'}` }),
              n.regime_sig ? h('span', { class: 'gl-pill muted', text: `regime: ${n.regime_sig}` }) : null,
            ),
            h('p', { class: 'gl-sec-p', text: n.rule || n.reason || '' }),
          )),
        );
        return;
      }

      if (tab === 'pockets') {
        const items = state.pockets.filter((p) => !q || JSON.stringify(p).toLowerCase().includes(q));
        if (!items.length) {
          listEl.append(h('p', { class: 'muted pad', text: 'No carryover pockets registered.' }));
          detailEl.append(h('p', { class: 'muted', text: 'Verified [T] pockets remain tracked across rebases until explicitly MERGED_INTO_CANDIDATE or FALSIFIED.' }));
          return;
        }
        detailEl.append(
          h('h2', { class: 'gl-dh2', text: `Carryover Pockets (${items.length})` }),
          ...items.map((p) => h('div', { class: 'gl-subcard' },
            h('div', { class: 'gl-dhead' },
              h('span', { class: 'gl-id', text: p.id || p.pocket_id || '' }),
              h('span', { class: 'gl-risk ' + (p.status === 'UNPORTED_CARRYOVER' ? 'high' : p.status === 'MERGED_INTO_CANDIDATE' ? 'low' : 'med'), text: p.status || 'ACTIVE' }),
              h('span', { class: 'gl-pill', text: p.division || '' }),
            ),
            h('p', { class: 'gl-sec-p', text: p.summary || p.title || p.arm || '' }),
          )),
        );
        items.forEach((p) => {
          listEl.append(h('div', { class: 'gl-row' },
            h('div', { class: 'gl-row-top' },
              h('span', { class: 'gl-id', text: p.id || p.pocket_id || '' }),
              h('span', { class: 'gl-conf', text: p.status || 'ACTIVE' }),
            ),
            h('div', { class: 'gl-row-term', text: p.title || p.arm || p.summary || '' }),
          ));
        });
        return;
      }

      if (tab === 'birds') {
        const birds = (b.birds || []).filter((x) => !q || JSON.stringify(x).toLowerCase().includes(q));
        if (!birds.length) {
          listEl.append(h('p', { class: 'muted pad', text: 'No active Bird dispatches.' }));
          detailEl.append(h('p', { class: 'muted', text: 'Bird/Flea roles operate as versioned plugins over League & Cantorian primitives.' }));
          return;
        }
        detailEl.append(
          h('h2', { class: 'gl-dh2', text: `Bird Dispatches (${birds.length})` }),
          ...birds.map((x) => h('div', { class: 'gl-subcard' },
            h('div', { class: 'gl-dhead' },
              h('span', { class: 'gl-id', text: x.id || '' }),
              h('span', { class: 'gl-pill', text: x.status || 'dispatched' }),
              h('span', { class: 'gl-pill muted', text: `${x.division || ''} → ${x.target_milestone || ''}` }),
            ),
            h('p', { class: 'gl-sec-p', text: `entry=${x.entry_id || '-'} · offsets=${JSON.stringify(x.telescope_offsets || [])} · ants=${x.ants_spawned || 0} · brine=${x.brine_hits || 0}` }),
          )),
        );
        return;
      }

      // Default tab: Divisions
      const divs = (b.divisions || []).filter((d) => !q || JSON.stringify(d).toLowerCase().includes(q));
      const entriesByDiv = new Map();
      for (const e of (b.entries || [])) {
        const dn = e.division || '';
        if (!entriesByDiv.has(dn)) entriesByDiv.set(dn, []);
        entriesByDiv.get(dn).push(e);
      }
      if (!divs.length) {
        listEl.append(h('p', { class: 'muted pad', text: `No League divisions on ${pid} yet.` }));
        detailEl.append(
          h('h2', { class: 'gl-dh2', text: `League · ${pid}` }),
          h('p', { class: 'muted', text: 'Create divisions via `sb league division <name> ...` or link Cantorian pairs in the Gym tab.' }),
        );
        return;
      }
      if (!selectedDiv || !divs.some((d) => d.name === selectedDiv)) {
        selectedDiv = divs[0].name;
      }
      for (const d of divs) {
        const es = entriesByDiv.get(d.name) || [];
        const champ = es.find((e) => e.is_champion) || null;
        const active = d.name === selectedDiv;
        const row = h('button', {
          type: 'button',
          class: 'gl-row' + (active ? ' on' : ''),
          onclick: () => { selectedDiv = d.name; lsSet('sb.league.div.' + pid, selectedDiv); renderBody(); },
        },
        h('div', { class: 'gl-row-top' },
          h('span', { class: 'gl-id', text: d.name }),
          champ ? belnapPill(champ.belnap_state || 'T', 'CHAMP') : belnapPill('EMPTY', 'SLOT'),
          h('span', { class: 'gl-conf', text: `${es.length} entries` }),
        ),
        h('div', { class: 'gl-row-term', text: champ ? `${champ.arm || champ.id} · ${champ.metric_value ?? ''}` : (d.goal || d.target_milestone || 'Open milestone slot') }),
        );
        listEl.append(row);
      }

      const curDiv = divs.find((d) => d.name === selectedDiv) || divs[0];
      const divEntries = entriesByDiv.get(curDiv.name) || [];
      const champ = divEntries.find((e) => e.is_champion) || null;
      const lkg = divEntries.find((e) => !e.is_champion && (e.belnap_state === 'T' || e.is_lkg)) || null;
      const linkedCants = (state.cantorians || []).filter((c) => {
        const sc = JSON.stringify(c.payload || {}).toLowerCase();
        return sc.includes(curDiv.name.toLowerCase());
      });

      const tableRows = divEntries.map((e) => {
        const costs = extractCostParts(e);
        const role = e.is_champion ? 'CHAMP' : (lkg && e.id === lkg.id ? 'LKG' : '');
        return h('tr', {},
          h('td', {}, h('span', { class: 'gl-id', text: e.id || '' }), ' ', h('span', { text: e.arm || '' })),
          h('td', {}, belnapPill(e.belnap_state || 'U', role)),
          h('td', { class: 'mono', text: e.metric_value != null ? `${e.metric_value}${curDiv.unit ? ' ' + curDiv.unit : ''}` : 'unknown' }),
          h('td', { class: 'mono', text: fmtCostCell(costs.raw) }),
          h('td', { class: 'mono', text: fmtCostCell(costs.overhead) }),
          h('td', { class: 'mono', text: fmtCostCell(costs.paid) }),
          h('td', { class: 'mono muted', text: fmtCostCell(costs.unknown) }),
          h('td', { class: 'mono small', text: [e.attest_id, e.job_id, e.regime_sig].filter(Boolean).join(' · ') || '—' }),
        );
      });

      detailEl.append(
        h('div', { class: 'gl-dhead' },
          h('span', { class: 'gl-id big', text: curDiv.name }),
          h('span', { class: 'gl-pill', text: `dir: ${curDiv.direction || 'min'}` }),
          curDiv.unit ? h('span', { class: 'gl-pill', text: `unit: ${curDiv.unit}` }) : null,
          curDiv.regime_sig ? h('span', { class: 'gl-pill muted', text: `regime: ${curDiv.regime_sig}` }) : null,
          curDiv.target_milestone ? h('span', { class: 'gl-pill', text: `milestone: ${curDiv.target_milestone}` }) : null,
        ),
        curDiv.goal ? h('p', { class: 'gl-sec-p muted', text: curDiv.goal }) : null,
        h('div', { class: 'lg-champ-pair' },
          h('div', { class: 'gl-subcard' },
            h('div', { class: 'gl-subh', text: 'Current Champion' }),
            champ ? h('div', { text: `${champ.arm} (${champ.id}) · metric=${champ.metric_value ?? '—'} · attest=${champ.attest_id || 'none'}` })
              : h('div', { class: 'muted', text: '[EMPTY] No verified champion yet' }),
          ),
          h('div', { class: 'gl-subcard' },
            h('div', { class: 'gl-subh', text: 'Rollback Target (Last-Known-Good)' }),
            lkg ? h('div', { text: `${lkg.arm} (${lkg.id}) · metric=${lkg.metric_value ?? '—'} · attest=${lkg.attest_id || 'none'}` })
              : h('div', { class: 'muted', text: 'No distinct prior LKG recorded' }),
          ),
        ),
        h('div', { class: 'gl-sec' },
          h('h3', { class: 'gl-sec-h', text: `Candidate Revisions (${divEntries.length}) · raw / overhead / paid / unknown kept separate` }),
          divEntries.length
            ? h('div', { class: 'lg-tbl-wrap' },
              h('table', { class: 'lg-tbl' },
                h('thead', {}, h('tr', {},
                  h('th', { text: 'Candidate' }), h('th', { text: 'Belnap' }), h('th', { text: 'Metric' }),
                  h('th', { text: 'Raw' }), h('th', { text: 'Overhead' }), h('th', { text: 'Paid' }),
                  h('th', { text: 'Unknown' }), h('th', { text: 'Receipt / Job / Regime' }),
                )),
                h('tbody', {}, ...tableRows),
              ))
            : h('p', { class: 'muted small', text: '[EMPTY] Division milestone slot open.' }),
        ),
        h('div', { class: 'gl-sec' },
          h('h3', { class: 'gl-sec-h', text: `Linked Cantorians (${linkedCants.length})` }),
          linkedCants.length
            ? h('div', { class: 'lg-chips' }, ...linkedCants.map((c) => h('a', {
              class: 'btn small',
              href: `#/gym/${enc(pid)}/${enc(c.id)}`,
              text: `${c.id} · ${c.title}`,
            })))
            : h('p', { class: 'muted small' }, 'No Cantorian partition linked to this division yet — ',
              h('a', { href: `#/gym/${enc(pid)}`, text: 'create or link one in Gym →' })),
        ),
      );
    }

    return {
      el,
      _kind: 'league',
      title: 'League',
      select(newPid, newViewId) {
        let changed = false;
        if (newPid && newPid !== pid) {
          pid = newPid;
          lsSet('sb.league.pid', pid);
          selectedDiv = lsGet('sb.league.div.' + pid, '');
          selectedViewId = newViewId || lsGet('sb.league.view.' + pid, '');
          viewHistory = [];
          changed = true;
        }
        if (newViewId) {
          selectedViewId = newViewId;
          tab = 'views';
          lsSet('sb.league.tab', 'views');
          updateTabs();
          if (changed) loadAll(); else loadSelectedView();
          return;
        }
        if (changed) loadAll();
      },
      update() { syncProjects(); },
      start() { syncProjects(); loadAll(); },
      destroy() { alive = false; },
    };
  }

  /* ===================== FIRST-CLASS MONKEY GYM & CANTORIAN VIEW (#/gym[/:pid][/:recId]) ===================== */
  const GYM_KINDS = [
    ['all', 'All'],
    ['cantorian', 'Cantorians'],
    ['question', 'Questions'],
    ['gym_trial', 'Trials'],
    ['checkpoint', 'Checkpoints'],
    ['witness', 'Witnesses'],
    ['constraint', 'Constraints'],
    ['budget', 'Budgets'],
    ['review', 'Reviews'],
  ];

  function gymView(initialPid, initialRecId) {
    let pid = defaultProject(initialPid, 'sb.gym.pid');
    let kindFilter = lsGet('sb.gym.kind', 'all');
    let selectedId = initialRecId || '';
    let searchQ = '';
    let alive = true;
    let records = [];
    let cursor = 0;
    let currentDetail = null;
    let createOpen = false;

    const projSel = h('select', { class: 'gl-select', 'aria-label': 'Project' });
    const qInp = h('input', { class: 'gl-search', type: 'search', placeholder: 'Filter by ID, question, scope, witness, evidence root…' });
    const newBtn = h('button', { class: 'btn primary', type: 'button', text: '+ New Primitive' });
    const refBtn = h('button', { class: 'btn', type: 'button', text: 'Refresh' });
    const leagueLink = h('a', { class: 'btn', href: '#/league/' + enc(pid), text: '← League' });
    const cursorBadge = h('span', { class: 'gl-pill mono', text: 'cursor #0' });
    const kindTabs = h('div', { class: 'gl-tabs lg-wrap-tabs' });
    const kindBtns = {};
    for (const [k, lbl] of GYM_KINDS) {
      kindBtns[k] = h('button', {
        type: 'button',
        class: 'btn small' + (kindFilter === k ? ' on' : ''),
        text: lbl,
        onclick: () => { kindFilter = k; lsSet('sb.gym.kind', k); updateKindTabs(); renderList(); },
      });
      kindTabs.append(kindBtns[k]);
    }

    // Inline creator panel (zero window.prompt!)
    const crKind = h('select', { class: 'gl-select' },
      ...GYM_KINDS.filter(([k]) => k !== 'all').map(([k, lbl]) => h('option', { value: k, text: lbl.replace(/s$/, '') })));
    const crTitle = h('input', { class: 'gl-search', type: 'text', placeholder: 'Title / question (required)' });
    const crScope = h('input', { class: 'gl-search', type: 'text', placeholder: 'Scope / units / horizon (optional)' });
    const crLeft = h('input', { class: 'gl-search', type: 'text', placeholder: 'Cantorian left_ref / incumbent (optional)' });
    const crRight = h('input', { class: 'gl-search', type: 'text', placeholder: 'Cantorian right_ref / candidate (optional)' });
    const crExtra = h('textarea', { class: 'lg-ta', rows: 3, placeholder: 'Optional JSON payload fields (e.g. {"obs_status":"measured_zero","evidence_root":"ev-1"} or {"falsifier_ref":"..."})' });
    const crSubmit = h('button', { class: 'btn primary', type: 'submit', text: 'Create record' });
    const crCancel = h('button', { class: 'btn', type: 'button', text: 'Cancel', onclick: () => { createOpen = false; createForm.hidden = true; } });
    const createForm = h('form', { class: 'lg-create', hidden: true },
      h('div', { class: 'lg-create-row' }, crKind, crTitle, crScope),
      h('div', { class: 'lg-create-row' }, crLeft, crRight),
      crExtra,
      h('div', { class: 'lg-actions' }, crSubmit, crCancel),
    );
    createForm.addEventListener('submit', async (ev) => {
      ev.preventDefault();
      const title = crTitle.value.trim();
      if (!title) { crTitle.focus(); return; }
      let payload = {};
      if (crExtra.value.trim()) {
        try { payload = JSON.parse(crExtra.value.trim()); }
        catch (e) { showToast('Invalid JSON payload: ' + e.message, 'err'); return; }
      }
      if (crScope.value.trim()) payload.scope = crScope.value.trim();
      if (crKind.value === 'cantorian') {
        payload.question = payload.question || title;
        if (crLeft.value.trim() || crRight.value.trim()) {
          payload.pairs = payload.pairs || [{
            pair_id: 'pair-1',
            left_ref: crLeft.value.trim() || 'incumbent',
            right_ref: crRight.value.trim() || 'candidate',
            held_fixed: payload.held_fixed || '',
            change_set: payload.change_set || '',
            predicted_distinction: payload.predicted_distinction || '',
            falsifier_ref: payload.falsifier_ref || '',
            cost: { raw: null, overhead: null, paid: null, unknown: 'pending' },
          }];
        }
      }
      crSubmit.disabled = true;
      try {
        const res = await apiReq('POST', `/projects/${enc(pid)}/gym/records`, {
          kind: crKind.value,
          title,
          payload,
          cmd_id: 'ui-' + Date.now() + '-' + Math.random().toString(16).slice(2, 8),
        });
        showToast(`Created ${res.record.id} (rev ${res.record.rev})`);
        crTitle.value = ''; crScope.value = ''; crLeft.value = ''; crRight.value = ''; crExtra.value = '';
        createOpen = false; createForm.hidden = true;
        selectedId = res.record.id;
        await loadRecords();
        await loadDetail(selectedId);
      } catch (err) { showToast(err.message, 'err'); }
      finally { crSubmit.disabled = false; }
    });

    newBtn.addEventListener('click', () => {
      createOpen = !createOpen;
      createForm.hidden = !createOpen;
      if (createOpen) crTitle.focus();
    });

    const listEl = h('div', { class: 'gl-list' });
    const detailEl = h('div', { class: 'gl-detail' });

    const el = h('div', { class: 'gl-wrap' },
      h('div', { class: 'gl-head' },
        h('div', { class: 'gl-title-row' },
          h('a', { class: 'back', href: '#/', text: '← Overview' }),
          h('h1', { class: 'gl-h1', text: 'Monkey Gym Primitives' }),
          h('span', { class: 'gl-meta muted', text: 'First-class Cantorians + 7 core records · immutable revisions · typed links' }),
          cursorBadge,
          leagueLink,
          newBtn,
          refBtn,
        ),
        h('div', { class: 'gl-controls' }, projSel, qInp),
        kindTabs,
        createForm,
      ),
      h('div', { class: 'gl-grid' }, listEl, detailEl),
    );

    function updateKindTabs() {
      for (const [k, b] of Object.entries(kindBtns)) b.classList.toggle('on', kindFilter === k);
    }

    function syncProjects() {
      const ps = projectList();
      if (pid && !ps.some((p) => p.id === pid)) ps.unshift({ id: pid, name: pid });
      const sig = ps.map((p) => p.id).join('|');
      if (projSel.dataset.sig !== sig) {
        projSel.dataset.sig = sig;
        projSel.replaceChildren(...ps.map((p) => h('option', { value: p.id, text: p.name })));
      }
      if (projSel.value !== pid) projSel.value = pid;
      leagueLink.setAttribute('href', '#/league/' + enc(pid));
    }

    projSel.addEventListener('change', () => {
      pid = projSel.value;
      lsSet('sb.gym.pid', pid);
      selectedId = '';
      const target = '#/gym/' + enc(pid);
      if (location.hash !== target) history.replaceState(null, '', target);
      syncProjects();
      loadRecords();
    });
    qInp.addEventListener('input', () => { searchQ = qInp.value.trim().toLowerCase(); renderList(); });
    refBtn.addEventListener('click', () => { loadRecords(); if (selectedId) loadDetail(selectedId); });

    async function loadRecords() {
      if (!pid) return;
      syncProjects();
      try {
        const res = await apiReq('GET', `/projects/${enc(pid)}/gym/records`);
        if (!alive) return;
        records = res.records || [];
        cursor = res.cursor || 0;
        cursorBadge.textContent = `cursor #${cursor}`;
        renderList();
        if (selectedId && records.some((r) => r.id === selectedId)) {
          loadDetail(selectedId);
        } else if (records.length) {
          selectedId = records[0].id;
          renderList();
          loadDetail(selectedId);
        } else {
          detailEl.replaceChildren(
            h('h2', { class: 'gl-dh2', text: `No Gym primitives on ${pid} yet` }),
            h('p', { class: 'muted', text: 'Click "+ New Primitive" above or run `sb cantorian create ...` / `sb gym create ...` to seed first-class Cantorians, Questions, Trials, Checkpoints, Witnesses, Constraints, Budgets, or Reviews.' }),
          );
        }
      } catch (err) {
        if (!alive) return;
        listEl.replaceChildren(h('p', { class: 'muted pad', text: 'Could not load Gym records: ' + (err.message || err) }));
      }
    }

    function renderList() {
      listEl.replaceChildren();
      const filtered = records.filter((r) => {
        if (kindFilter !== 'all' && r.kind !== kindFilter) return false;
        if (searchQ && !JSON.stringify(r).toLowerCase().includes(searchQ)) return false;
        return true;
      });
      if (!filtered.length) {
        listEl.append(h('p', { class: 'muted pad', text: 'No matching records.' }));
        return;
      }
      const frag = document.createDocumentFragment();
      for (const r of filtered) {
        const active = r.id === selectedId;
        const row = h('button', {
          type: 'button',
          class: 'gl-row' + (active ? ' on' : ''),
          onclick: () => {
            selectedId = r.id;
            const target = `#/gym/${enc(pid)}/${enc(r.id)}`;
            if (location.hash !== target) history.replaceState(null, '', target);
            renderList();
            loadDetail(r.id);
          },
        },
        h('div', { class: 'gl-row-top' },
          h('span', { class: 'gl-id', text: r.id }),
          h('span', { class: 'gl-pill', text: r.kind }),
          belnapPill(r.belnap || 'U'),
          h('span', { class: 'gl-conf', text: `rev ${r.rev}` }),
        ),
        h('div', { class: 'gl-row-term', text: r.title || '' }),
        );
        frag.append(row);
      }
      listEl.append(frag);
    }

    async function loadDetail(id) {
      if (!id) return;
      try {
        const res = await apiReq('GET', `/projects/${enc(pid)}/gym/records/${enc(id)}`);
        if (!alive) return;
        currentDetail = res;
        if (res.cursor) { cursor = res.cursor; cursorBadge.textContent = `cursor #${cursor}`; }
        renderDetail(res);
      } catch (err) {
        if (!alive) return;
        detailEl.replaceChildren(h('p', { class: 'muted', text: `Could not load ${id}: ${err.message || err}` }));
      }
    }

    function renderCantorianPairs(p) {
      const pairs = Array.isArray(p.pairs) ? p.pairs : [];
      if (!pairs.length) return h('p', { class: 'muted small', text: 'No comparison pairs yet (use Compare operation below).' });
      return h('div', { class: 'lg-pairs' }, ...pairs.map((pr, idx) => {
        const cost = pr.cost || {};
        return h('div', { class: 'gl-subcard lg-pair-card' },
          h('div', { class: 'gl-dhead' },
            h('span', { class: 'gl-id', text: pr.pair_id || `pair-${idx + 1}` }),
            pr.outcome ? h('span', { class: 'gl-pill', text: `outcome: ${pr.outcome}` }) : null,
            pr.distance_rule ? h('span', { class: 'gl-pill muted', text: `dist: ${pr.distance_rule}` }) : null,
            pr.tolerance != null ? h('span', { class: 'gl-pill muted', text: `tol: ${pr.tolerance}` }) : null,
          ),
          h('div', { class: 'lg-poles' },
            h('div', { class: 'lg-pole' }, h('div', { class: 'muted small', text: 'LEFT POLE' }), h('strong', { text: pr.left_ref || '—' })),
            h('div', { class: 'lg-vs', text: 'vs' }),
            h('div', { class: 'lg-pole' }, h('div', { class: 'muted small', text: 'RIGHT POLE' }), h('strong', { text: pr.right_ref || '—' })),
          ),
          h('dl', { class: 'gl-dl' },
            h('dt', { text: 'held_fixed' }), h('dd', { text: typeof pr.held_fixed === 'string' ? (pr.held_fixed || '—') : JSON.stringify(pr.held_fixed) }),
            h('dt', { text: 'change_set' }), h('dd', { text: typeof pr.change_set === 'string' ? (pr.change_set || '—') : JSON.stringify(pr.change_set) }),
            h('dt', { text: 'predicted_distinction' }), h('dd', { text: pr.predicted_distinction || '—' }),
            h('dt', { text: 'what_would_overturn' }), h('dd', { text: pr.falsifier_ref || 'unresolved / unspecified' }),
            h('dt', { text: 'cost (raw/ovh/paid/unk)' }), h('dd', { class: 'mono', text: `raw=${fmtCostCell(cost.raw)} · ovh=${fmtCostCell(cost.overhead)} · paid=${fmtCostCell(cost.paid)} · unk=${fmtCostCell(cost.unknown)}` }),
          ),
        );
      }));
    }

    function renderDetail(res) {
      detailEl.replaceChildren();
      const rec = res.record;
      if (!rec) return;
      const p = rec.payload || {};
      const links = res.links || [];
      const revs = res.revisions || [];

      // Operation bar (expected_rev protected, inline note input!)
      const opNote = h('input', { class: 'gl-search', type: 'text', placeholder: 'Operation note / JSON patch (optional)…' });
      const ops = rec.kind === 'cantorian'
        ? ['split', 'compare', 'replay', 'defer', 'reopen', 'supersede']
        : rec.kind === 'checkpoint'
          ? ['fork', 'restore', 'diverge', 'handoff', 'merge']
          : ['update', 'defer', 'reopen', 'supersede'];
      const opBtns = ops.map((opName) => {
        const bt = h('button', { class: 'btn small', type: 'button', text: opName });
        bt.onclick = async () => {
          bt.disabled = true;
          let patch = {};
          const raw = opNote.value.trim();
          if (raw.startsWith('{')) {
            try { patch = JSON.parse(raw); } catch (e) { showToast('Invalid JSON: ' + e.message, 'err'); bt.disabled = false; return; }
          } else if (raw) {
            patch = { note: raw };
          }
          try {
            const out = await apiReq('POST', `/projects/${enc(pid)}/gym/records/${enc(rec.id)}/op`, {
              op: opName,
              expected_rev: rec.rev,
              cmd_id: `ui-${opName}-${Date.now()}`,
              patch,
            });
            showToast(`${rec.id} ${opName} → rev ${out.record.rev}`);
            opNote.value = '';
            await loadRecords();
            await loadDetail(rec.id);
          } catch (err) { showToast(err.message, 'err'); bt.disabled = false; }
        };
        return bt;
      });

      // Typed link creator (inline!)
      const lkRel = h('input', { class: 'gl-search', type: 'text', placeholder: 'relation (e.g. witness_for, falsifies, tests_division)', style: 'max-width:220px' });
      const lkDst = h('input', { class: 'gl-search', type: 'text', placeholder: 'target ID (e.g. gym-..., lg-..., job-..., att-...)', style: 'max-width:240px' });
      const lkBtn = h('button', { class: 'btn small', type: 'button', text: '+ Link' });
      lkBtn.onclick = async () => {
        if (!lkRel.value.trim() || !lkDst.value.trim()) return;
        lkBtn.disabled = true;
        try {
          await apiReq('POST', `/projects/${enc(pid)}/gym/links`, {
            src_id: rec.id,
            src_kind: rec.kind,
            rel: lkRel.value.trim(),
            dst_id: lkDst.value.trim(),
            dst_kind: 'ref',
          });
          showToast(`Linked ${rec.id} -[${lkRel.value.trim()}]-> ${lkDst.value.trim()}`);
          lkRel.value = ''; lkDst.value = '';
          loadDetail(rec.id);
        } catch (err) { showToast(err.message, 'err'); }
        finally { lkBtn.disabled = false; }
      };

      const bodyKids = [
        h('div', { class: 'gl-dhead' },
          h('span', { class: 'gl-id big', text: rec.id }),
          h('span', { class: 'gl-pill', text: rec.kind }),
          belnapPill(rec.belnap || 'U'),
          h('span', { class: 'gl-pill', text: `status: ${rec.status}` }),
          h('span', { class: 'gl-pill muted mono', text: `rev ${rec.rev} · ${rec.schema_version}` }),
        ),
        h('h2', { class: 'gl-dh2', text: rec.title }),
      ];

      if (rec.kind === 'cantorian') {
        bodyKids.push(
          h('div', { class: 'gl-sec' },
            h('h3', { class: 'gl-sec-h', text: 'Cantorian Scope & Partition' }),
            h('dl', { class: 'gl-dl' },
              h('dt', { text: 'question' }), h('dd', { text: p.question || rec.title }),
              h('dt', { text: 'scope / units / horizon' }), h('dd', { text: [p.scope, p.units, p.horizon].filter(Boolean).join(' · ') || '—' }),
              h('dt', { text: 'start_state_ref' }), h('dd', { class: 'mono', text: p.start_state_ref || '—' }),
              h('dt', { text: 'unresolved_gaps (unknown/outside)' }), h('dd', { text: typeof p.unknown_outside === 'string' ? (p.unknown_outside || 'open') : JSON.stringify(p.unknown_outside || 'open') }),
              h('dt', { text: 'cells' }), h('dd', { text: Array.isArray(p.cells) && p.cells.length ? p.cells.map((c) => `${c.cell_id || c.label || '?'}(${c.state || 'U'})`).join(', ') : 'none partitioned yet' }),
            ),
          ),
          h('div', { class: 'gl-sec' },
            h('h3', { class: 'gl-sec-h', text: 'Paired Comparisons (both poles preserved even on tie)' }),
            renderCantorianPairs(p),
          ),
        );
      } else if (rec.kind === 'witness') {
        const obsSt = p.obs_status || 'missing';
        bodyKids.push(
          h('div', { class: 'gl-sec' },
            h('div', { class: 'gl-dhead' },
              h('span', { class: 'gl-risk ' + (obsSt === 'observed' ? 'low' : obsSt === 'invalid' ? 'high' : 'med'), text: `obs_status: ${obsSt}` }),
              h('span', { class: 'gl-pill mono', text: `evidence_root: ${p.evidence_root || rec.id}` }),
              p.attest_id ? h('span', { class: 'gl-pill mono', text: `attest: ${p.attest_id}` }) : null,
            ),
            h('pre', { class: 'lg-pre', text: JSON.stringify(p, null, 2) }),
          ),
        );
      } else {
        bodyKids.push(
          h('div', { class: 'gl-sec' },
            h('h3', { class: 'gl-sec-h', text: 'Structured Schema Payload' }),
            h('pre', { class: 'lg-pre', text: JSON.stringify(p, null, 2) }),
          ),
        );
      }

      bodyKids.push(
        h('div', { class: 'gl-sec' },
          h('h3', { class: 'gl-sec-h', text: `Audited Operations (expected_rev=${rec.rev})` }),
          h('div', { class: 'lg-ops' }, opNote, h('div', { class: 'lg-actions' }, ...opBtns)),
        ),
        h('div', { class: 'gl-sec' },
          h('h3', { class: 'gl-sec-h', text: `Typed Links (${links.length} forward & reverse)` }),
          links.length
            ? h('div', { class: 'lg-chips' }, ...links.map((l) => {
              const other = l.src_id === rec.id ? l.dst_id : l.src_id;
              const dir = l.src_id === rec.id ? `-[${l.rel}]→` : `←[${l.rel}]-`;
              const isGymRec = records.some((r) => r.id === other);
              return isGymRec
                ? h('a', { class: 'btn small', href: `#/gym/${enc(pid)}/${enc(other)}`, text: `${dir} ${other}` })
                : h('span', { class: 'gl-pill mono', text: `${dir} ${other}` });
            }))
            : h('p', { class: 'muted small', text: 'No links yet.' }),
          h('div', { class: 'lg-actions', style: 'margin-top:8px' }, lkRel, lkDst, lkBtn),
        ),
        h('div', { class: 'gl-sec' },
          h('h3', { class: 'gl-sec-h', text: `Append-Only Revision History (${revs.length})` }),
          ...revs.slice(0, 12).map((rv) => h('div', { class: 'lg-rev-row' },
            h('span', { class: 'gl-id', text: `rev ${rv.rev}` }),
            h('span', { class: 'gl-pill', text: rv.op }),
            h('span', { class: 'muted small', text: rv.actor }),
            h('span', { class: 'small', text: rv.diff_summary || '' }),
            h('span', { class: 'muted small mono', style: 'margin-left:auto', text: (rv.created_at || '').slice(0, 19).replace('T', ' ') }),
          )),
        ),
      );
      detailEl.append(...bodyKids);
    }

    return {
      el,
      _kind: 'gym',
      title: 'Gym',
      select(newPid, newRecId) {
        if (newPid && newPid !== pid) {
          pid = newPid;
          lsSet('sb.gym.pid', pid);
          selectedId = newRecId || '';
          loadRecords();
        } else if (newRecId && newRecId !== selectedId) {
          selectedId = newRecId;
          renderList();
          loadDetail(selectedId);
        }
      },
      update() { syncProjects(); },
      start() { syncProjects(); loadRecords(); },
      destroy() { alive = false; },
    };
  }

  window.SwitchboardLeagueGym = { leagueView, gymView };
})();
