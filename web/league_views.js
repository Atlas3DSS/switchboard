/* Switchboard Native Typed League Research Views Renderer (`sb_league_views_v1`, owner #1907).
 * 100% pure DOM (`textContent`) + pure SVG (`createElementNS`): ZERO raw HTML, ZERO `innerHTML`,
 * ZERO iframes, ZERO external tabs, ZERO `window.prompt/alert/confirm`. */
'use strict';

(function () {
  const SVG_NS = 'http://www.w3.org/2000/svg';
  const PALETTE = [
    '#86c232', '#60a5fa', '#f59e0b', '#f472b6', '#34d399', '#a78bfa',
    '#fb7185', '#38bdf8', '#facc15', '#2dd4bf', '#c084fc', '#fb923c',
  ];
  const PALETTE_TOKENS = {
    accent: '#86c232', ok: '#22c55e', green: '#22c55e', blue: '#60a5fa', info: '#60a5fa',
    warn: '#f59e0b', amber: '#f59e0b', fail: '#ef4444', red: '#ef4444', pink: '#f472b6',
    purple: '#a78bfa', cyan: '#38bdf8', teal: '#2dd4bf', muted: '#94a3b8', neutral: '#94a3b8',
  };

  function h(tag, props, ...kids) {
    const e = document.createElement(tag);
    if (props) {
      for (const [k, v] of Object.entries(props)) {
        if (v == null || v === false) continue;
        if (k === 'class') e.className = v;
        else if (k === 'text') e.textContent = String(v);
        else if (k.startsWith('on') && typeof v === 'function') e.addEventListener(k.slice(2), v);
        else if (v === true) e.setAttribute(k, '');
        else e.setAttribute(k, String(v));
      }
    }
    for (const kid of kids.flat(Infinity)) if (kid != null && kid !== false) e.append(kid);
    return e;
  }

  function svgEl(tag, attrs, text) {
    const e = document.createElementNS(SVG_NS, tag);
    if (attrs) {
      for (const [k, v] of Object.entries(attrs)) {
        if (v == null || v === false) continue;
        e.setAttribute(k, String(v));
      }
    }
    if (text != null) e.textContent = String(text);
    return e;
  }

  function resolveColor(c, idx) {
    if (c && typeof c === 'string') {
      const s = c.trim();
      if (s.startsWith('#')) return s;
      if (PALETTE_TOKENS[s.toLowerCase()]) return PALETTE_TOKENS[s.toLowerCase()];
    }
    return PALETTE[idx % PALETTE.length];
  }

  function toneClass(tone) {
    const t = String(tone || 'neutral').toLowerCase();
    if (t === 'ok' || t === 'pass' || t === 't') return 'ok';
    if (t === 'warn' || t === 'b') return 'warn';
    if (t === 'fail' || t === 'f') return 'fail';
    if (t === 'info' || t === 'highlight') return 'info';
    return 'neutral';
  }

  function pill(text, tone) {
    return h('span', { class: 'lv-pill lv-t-' + toneClass(tone), text });
  }

  function belnapBadge(st) {
    const u = String(st || 'U').toUpperCase();
    const cls = u === 'T' ? 'lg-b lg-b-t' : u === 'F' ? 'lg-b lg-b-f' : u === 'B' ? 'lg-b lg-b-b' : 'lg-b lg-b-u';
    return h('span', { class: cls, text: `[${u}]` });
  }

  function fmtNum(v) {
    if (typeof v !== 'number' || !isFinite(v)) return String(v ?? '—');
    const a = Math.abs(v);
    if (a === 0) return '0';
    if (a >= 1e6 || a < 1e-4) return v.toExponential(2);
    if (Number.isInteger(v)) return v.toLocaleString('en-US');
    return Number(v.toPrecision(5)).toString();
  }

  function linkBtn(label, lv, lt, onNavigate) {
    if (!lv || typeof onNavigate !== 'function') return null;
    return h('button', {
      type: 'button',
      class: 'lv-link-btn',
      text: label || ('Open ' + lv + ' →'),
      onclick: (ev) => { ev.stopPropagation(); onNavigate(lv, lt || ''); },
    });
  }

  /* ---------- Block 1: KPI Cards ---------- */
  function renderKpiCards(blk, onNavigate) {
    const grid = h('div', { class: 'lv-kpi-grid' });
    for (const c of blk.cards || []) {
      const clickable = !!(c.link_view && onNavigate);
      const card = h(clickable ? 'button' : 'div', {
        class: 'lv-kpi-card' + (clickable ? ' clickable' : ''),
        type: clickable ? 'button' : null,
        title: c.tooltip || (clickable ? ('Open view: ' + c.link_view) : null),
        onclick: clickable ? () => onNavigate(c.link_view, c.link_tab || '') : null,
      },
        h('div', { class: 'lv-kpi-top' },
          h('span', { class: 'lv-kpi-lbl', text: c.label }),
          c.belnap ? belnapBadge(c.belnap) : null,
        ),
        h('div', { class: 'lv-kpi-val' },
          h('strong', { text: c.value == null ? '—' : (typeof c.value === 'number' ? fmtNum(c.value) : String(c.value)) }),
          c.unit ? h('span', { class: 'lv-kpi-unit', text: ' ' + c.unit }) : null,
        ),
        (c.delta != null && c.delta !== '') ? h('div', { class: 'lv-kpi-delta lv-t-' + toneClass(c.delta_tone), text: String(c.delta) }) : null,
        c.sub ? h('div', { class: 'lv-kpi-sub muted', text: c.sub }) : null,
        clickable ? h('div', { class: 'lv-kpi-go', text: 'Drilldown →' }) : null,
      );
      grid.append(card);
    }
    return wrapBlock(blk, grid);
  }

  /* ---------- Block 2: Section Cards (Home / Landing Index) ---------- */
  function renderSectionCards(blk, onNavigate) {
    const cols = blk.columns || 2;
    const grid = h('div', { class: `lv-sec-grid lv-cols-${cols}` });
    for (const c of blk.cards || []) {
      const clickable = !!(c.link_view && onNavigate);
      const mrow = (c.metrics && c.metrics.length)
        ? h('div', { class: 'lv-mini-metrics' },
          ...c.metrics.map((m) => h('span', { class: 'lg-kv' },
            h('span', { class: 'muted', text: m.k + ' ' }),
            h('strong', { text: m.v == null ? '—' : String(m.v) }),
          )))
        : null;
      grid.append(h('div', {
        class: 'lv-sec-card lv-b-' + toneClass(c.status) + (clickable ? ' clickable' : ''),
        onclick: clickable ? () => onNavigate(c.link_view, c.link_tab || '') : null,
      },
        h('div', { class: 'lv-sec-card-h' },
          c.section ? h('span', { class: 'lv-sec-tag', text: c.section }) : null,
          h('strong', { class: 'lv-sec-title', text: c.title }),
          c.badge ? pill(c.badge, c.status) : null,
        ),
        c.summary ? h('p', { class: 'lv-sec-sum', text: c.summary }) : null,
        mrow,
        clickable ? h('div', { class: 'lv-sec-foot' }, linkBtn('Open view →', c.link_view, c.link_tab, onNavigate)) : null,
      ));
    }
    return wrapBlock(blk, grid);
  }

  /* ---------- Block 3: Comparison Table (Search + Multi-Selector Facets + Sort) ---------- */
  function cellRawText(cv) {
    if (cv == null) return '';
    if (typeof cv === 'object') return cv.text != null ? String(cv.text) : (cv.value != null ? String(cv.value) : '');
    return String(cv);
  }
  function cellSortVal(cv) {
    if (cv == null) return '';
    if (typeof cv === 'number') return cv;
    if (typeof cv === 'object') {
      if (typeof cv.value === 'number') return cv.value;
      const n = Number(cv.text);
      if (cv.text !== '' && cv.text != null && !isNaN(n)) return n;
      return String(cv.text ?? '').toLowerCase();
    }
    const n = Number(cv);
    if (cv !== '' && !isNaN(n)) return n;
    return String(cv).toLowerCase();
  }
  function rowFacetVal(r, key) {
    if (r.facets && r.facets[key] != null) return String(r.facets[key]);
    return cellRawText((r.cells || {})[key]);
  }

  function renderComparisonTable(blk, onNavigate) {
    const cols = blk.columns || [];
    const allRows = blk.rows || [];
    const facets = blk.facets || [];
    let q = '';
    let sortKey = '';
    let sortAsc = true;
    const activeFacets = {};

    const ctrlBar = h('div', { class: 'lv-tbl-ctrl' });
    const countSpan = h('span', { class: 'muted small lv-tbl-cnt' });
    const tbody = h('tbody');
    const thEls = {};

    if (blk.filterable !== false) {
      const inp = h('input', {
        class: 'gl-search lv-tbl-search',
        type: 'search',
        placeholder: 'Search table rows…',
        oninput: (ev) => { q = ev.target.value.trim().toLowerCase(); repaint(); },
      });
      ctrlBar.append(inp);
    }

    for (const fc of facets) {
      const vals = [...new Set(allRows.map((r) => rowFacetVal(r, fc.key)).filter((v) => v !== ''))].sort();
      const sel = h('select', { class: 'gl-select lv-facet-sel', 'aria-label': fc.label },
        h('option', { value: '', text: `${fc.label}: ${fc.all_label || 'All'}` }),
        ...vals.map((v) => h('option', { value: v, text: `${fc.label}: ${v}` })),
      );
      sel.addEventListener('change', () => { activeFacets[fc.key] = sel.value; repaint(); });
      ctrlBar.append(sel);
    }
    ctrlBar.append(countSpan);

    const theadRow = h('tr');
    for (const col of cols) {
      const sortable = blk.sortable !== false;
      const th = h('th', {
        class: `lv-al-${col.align || 'left'}` + (sortable ? ' sortable' : ''),
        text: col.label + (col.unit ? ` (${col.unit})` : ''),
        onclick: sortable ? () => {
          if (sortKey === col.key) sortAsc = !sortAsc;
          else { sortKey = col.key; sortAsc = col.lower_better !== false; }
          repaint();
        } : null,
      });
      thEls[col.key] = th;
      theadRow.append(th);
    }

    function repaint() {
      for (const col of cols) {
        const arrow = sortKey === col.key ? (sortAsc ? ' ▲' : ' ▼') : '';
        thEls[col.key].textContent = col.label + (col.unit ? ` (${col.unit})` : '') + arrow;
      }
      let rows = allRows.filter((r) => {
        for (const [fk, fv] of Object.entries(activeFacets)) {
          if (fv && rowFacetVal(r, fk) !== fv) return false;
        }
        if (q) {
          const hay = cols.map((c) => cellRawText((r.cells || {})[c.key])).join(' ').toLowerCase()
            + ' ' + JSON.stringify(r.facets || {}).toLowerCase();
          if (!hay.includes(q)) return false;
        }
        return true;
      });
      if (sortKey) {
        rows = [...rows].sort((a, b) => {
          const va = cellSortVal((a.cells || {})[sortKey]);
          const vb = cellSortVal((b.cells || {})[sortKey]);
          if (typeof va === 'number' && typeof vb === 'number') return sortAsc ? va - vb : vb - va;
          return sortAsc ? String(va).localeCompare(String(vb)) : String(vb).localeCompare(String(va));
        });
      }
      countSpan.textContent = `${rows.length}/${allRows.length} rows`;
      tbody.replaceChildren();
      if (!rows.length) {
        tbody.append(h('tr', {}, h('td', { colspan: String(Math.max(1, cols.length)), class: 'muted', text: 'No matching rows.' })));
        return;
      }
      for (const r of rows) {
        const rowClickable = !!(r.link_view && onNavigate);
        const tr = h('tr', {
          class: (r.tone ? 'lv-row-' + toneClass(r.tone) : '') + (rowClickable ? ' clickable' : ''),
          onclick: rowClickable ? () => onNavigate(r.link_view, r.link_tab || '') : null,
        });
        for (const col of cols) {
          const cv = (r.cells || {})[col.key];
          const td = h('td', { class: `lv-al-${col.align || 'left'}` });
          if (cv == null || cv === '') {
            td.append(h('span', { class: 'muted', text: '—' }));
          } else if (typeof cv === 'object') {
            if (cv.belnap) td.append(belnapBadge(cv.belnap), ' ');
            const txt = cv.text != null ? (typeof cv.text === 'number' ? fmtNum(cv.text) : String(cv.text)) : '';
            if (cv.link_view && onNavigate) {
              td.append(linkBtn(txt || cv.link_view, cv.link_view, cv.link_tab, onNavigate));
            } else if (col.type === 'badge' || cv.tone) {
              td.append(cv.tone ? pill(txt, cv.tone) : h('span', { text: txt }));
            } else if (col.type === 'code') {
              td.append(h('code', { class: 'lv-code', text: txt }));
            } else {
              td.append(h('span', { text: txt }));
            }
            if (cv.sub) td.append(h('div', { class: 'muted small', text: cv.sub }));
          } else {
            if (col.type === 'belnap') td.append(belnapBadge(cv));
            else if (col.type === 'badge') td.append(pill(String(cv), 'neutral'));
            else if (col.type === 'code') td.append(h('code', { class: 'lv-code', text: String(cv) }));
            else if (col.type === 'num' || col.type === 'delta' || col.type === 'pct') {
              const s = typeof cv === 'number' ? fmtNum(cv) : String(cv);
              td.append(h('span', { class: 'lv-num', text: s }));
            } else {
              td.append(h('span', { text: String(cv) }));
            }
          }
          tr.append(td);
        }
        tbody.append(tr);
      }
    }

    repaint();
    const wrap = h('div', { class: 'lv-tbl-box' },
      (blk.filterable !== false || facets.length) ? ctrlBar : null,
      h('div', { class: 'lg-tbl-wrap' }, h('table', { class: 'lg-tbl lv-tbl' }, h('thead', {}, theadRow), tbody)),
    );
    return wrapBlock(blk, wrap);
  }

  /* ---------- Block 4: Pure SVG Chart (line / scatter / bar + tooltips + legend toggles) ---------- */
  function renderChart(blk) {
    const series = blk.series || [];
    const hidden = new Set();
    const ckind = blk.chart_kind || 'line';
    const xType = blk.x_type || (ckind === 'bar' ? 'category' : 'num');
    const yScale = blk.y_scale || 'linear';
    const W = 760;
    const H = blk.height || 260;
    const pad = { l: 64, r: 20, t: 18, b: 42 };
    const pw = W - pad.l - pad.r;
    const ph = H - pad.t - pad.b;

    const legend = h('div', { class: 'lv-legend' });
    const stage = h('div', { class: 'lv-chart-stage' });
    const tip = h('div', { class: 'lv-chart-tip', hidden: true });

    function yTrans(v) { return yScale === 'log' ? Math.log10(Math.max(v, 1e-12)) : v; }

    function draw() {
      stage.replaceChildren();
      const vis = series.map((s, idx) => ({ s, idx, col: resolveColor(s.color, idx) })).filter((o) => !hidden.has(o.idx));
      const allPts = vis.flatMap((o) => o.s.points || []);
      if (!allPts.length) {
        stage.append(h('p', { class: 'muted small', text: 'No visible series points.' }));
        return;
      }

      // Compute Y bounds
      let yVals = allPts.flatMap((p) => [p.y, p.err_lo, p.err_hi].filter((v) => typeof v === 'number' && isFinite(v)));
      for (const rl of blk.ref_lines || []) if (typeof rl.y === 'number') yVals.push(rl.y);
      let yLo = blk.y_domain ? blk.y_domain[0] : Math.min(...yVals);
      let yHi = blk.y_domain ? blk.y_domain[1] : Math.max(...yVals);
      if (yScale === 'log') { yLo = Math.max(yLo, 1e-12); yHi = Math.max(yHi, yLo * 1.1); }
      let tyLo = yTrans(yLo), tyHi = yTrans(yHi);
      if (tyHi <= tyLo) { tyLo -= 1; tyHi += 1; }
      const yPad = (tyHi - tyLo) * 0.08;
      if (!blk.y_domain) { tyLo -= yPad; tyHi += yPad; }
      const mapY = (v) => pad.t + ph - ((yTrans(v) - tyLo) / (tyHi - tyLo)) * ph;

      // Compute X mapping
      let cats = [];
      let xLo = 0, xHi = 1;
      let mapX;
      if (xType === 'category') {
        for (const o of vis) for (const p of o.s.points || []) {
          const k = String(p.x);
          if (!cats.includes(k)) cats.push(k);
        }
        const step = pw / Math.max(1, cats.length);
        mapX = (x) => pad.l + (cats.indexOf(String(x)) + 0.5) * step;
      } else {
        const xs = allPts.map((p) => Number(p.x)).filter((v) => isFinite(v));
        xLo = Math.min(...xs); xHi = Math.max(...xs);
        if (xHi <= xLo) { xLo -= 1; xHi += 1; }
        mapX = (x) => pad.l + ((Number(x) - xLo) / (xHi - xLo)) * pw;
      }

      const svg = svgEl('svg', { viewBox: `0 0 ${W} ${H}`, class: 'lv-svg', role: 'img', 'aria-label': blk.title || 'chart' });
      // Grid + Y ticks
      const nYTicks = 5;
      for (let i = 0; i <= nYTicks; i++) {
        const frac = i / nYTicks;
        const tv = tyLo + frac * (tyHi - tyLo);
        const rawV = yScale === 'log' ? Math.pow(10, tv) : tv;
        const py = pad.t + ph - frac * ph;
        svg.append(svgEl('line', { x1: pad.l, y1: py, x2: W - pad.r, y2: py, class: 'lv-grid' }));
        svg.append(svgEl('text', { x: pad.l - 7, y: py + 3.5, 'text-anchor': 'end', class: 'lv-ax-txt' }, fmtNum(rawV)));
      }
      // Axes
      svg.append(svgEl('line', { x1: pad.l, y1: pad.t, x2: pad.l, y2: pad.t + ph, class: 'lv-axis' }));
      svg.append(svgEl('line', { x1: pad.l, y1: pad.t + ph, x2: W - pad.r, y2: pad.t + ph, class: 'lv-axis' }));

      // X ticks
      if (xType === 'category') {
        const skip = Math.max(1, Math.ceil(cats.length / 10));
        cats.forEach((c, ci) => {
          if (ci % skip !== 0 && ci !== cats.length - 1) return;
          const px = mapX(c);
          const lbl = c.length > 14 ? c.slice(0, 13) + '…' : c;
          svg.append(svgEl('text', { x: px, y: pad.t + ph + 16, 'text-anchor': 'middle', class: 'lv-ax-txt' }, lbl));
        });
      } else {
        for (let i = 0; i <= 5; i++) {
          const v = xLo + (i / 5) * (xHi - xLo);
          const px = mapX(v);
          svg.append(svgEl('text', { x: px, y: pad.t + ph + 16, 'text-anchor': 'middle', class: 'lv-ax-txt' }, fmtNum(v)));
        }
      }
      if (blk.x_label) svg.append(svgEl('text', { x: pad.l + pw / 2, y: H - 6, 'text-anchor': 'middle', class: 'lv-ax-lbl' }, blk.x_label));
      if (blk.y_label) svg.append(svgEl('text', { x: 14, y: pad.t + ph / 2, 'text-anchor': 'middle', transform: `rotate(-90 14 ${pad.t + ph / 2})`, class: 'lv-ax-lbl' }, blk.y_label));

      // Reference lines
      for (const rl of blk.ref_lines || []) {
        const py = mapY(rl.y);
        if (py < pad.t - 2 || py > pad.t + ph + 2) continue;
        const col = resolveColor(rl.tone || 'warn', 2);
        svg.append(svgEl('line', { x1: pad.l, y1: py, x2: W - pad.r, y2: py, stroke: col, 'stroke-width': 1.25, 'stroke-dasharray': '4 3', opacity: 0.85 }));
        if (rl.label) svg.append(svgEl('text', { x: W - pad.r - 4, y: py - 4, 'text-anchor': 'end', fill: col, class: 'lv-ref-txt' }, rl.label));
      }

      const showTip = (txt, ev) => {
        tip.textContent = txt;
        tip.hidden = false;
        const rect = stage.getBoundingClientRect();
        tip.style.left = Math.min(rect.width - 210, Math.max(8, ev.clientX - rect.left + 12)) + 'px';
        tip.style.top = Math.max(6, ev.clientY - rect.top - 28) + 'px';
      };
      const hideTip = () => { tip.hidden = true; };

      // Series rendering
      if (ckind === 'bar') {
        const groupW = (pw / Math.max(1, cats.length)) * 0.78;
        const barW = Math.max(4, groupW / Math.max(1, vis.length) - 2);
        const y0 = Math.min(pad.t + ph, Math.max(pad.t, mapY(yScale === 'log' ? yLo : 0)));
        vis.forEach((o, vi) => {
          for (const p of o.s.points || []) {
            const cx = mapX(p.x);
            const bx = cx - groupW / 2 + vi * (barW + 2);
            const py = mapY(p.y);
            const rect = svgEl('rect', {
              x: bx, y: Math.min(py, y0), width: barW, height: Math.max(1, Math.abs(y0 - py)),
              fill: o.col, opacity: 0.88, rx: 2, class: 'lv-pt',
            });
            const label = `${o.s.name} · ${p.x}: ${fmtNum(p.y)}` + (p.label ? ` (${p.label})` : '');
            rect.addEventListener('mousemove', (ev) => showTip(label, ev));
            rect.addEventListener('mouseleave', hideTip);
            svg.append(rect);
          }
        });
      } else {
        vis.forEach((o) => {
          const pts = o.s.points || [];
          if (ckind === 'line' && pts.length > 1) {
            const d = pts.map((p, i) => `${i === 0 ? 'M' : 'L'}${mapX(p.x).toFixed(1)},${mapY(p.y).toFixed(1)}`).join(' ');
            svg.append(svgEl('path', {
              d, fill: 'none', stroke: o.col, 'stroke-width': 2,
              'stroke-dasharray': o.s.style === 'dashed' ? '5 4' : null,
            }));
          }
          for (const p of pts) {
            const px = mapX(p.x), py = mapY(p.y);
            if (typeof p.err_lo === 'number' && typeof p.err_hi === 'number') {
              svg.append(svgEl('line', { x1: px, y1: mapY(p.err_lo), x2: px, y2: mapY(p.err_hi), stroke: o.col, 'stroke-width': 1.2, opacity: 0.7 }));
            }
            const dot = svgEl('circle', { cx: px, cy: py, r: ckind === 'scatter' ? 4 : (pts.length <= 60 ? 3.2 : 2.2), fill: o.col, class: 'lv-pt' });
            const label = `${o.s.name} · x=${p.x}, y=${fmtNum(p.y)}` + (p.label ? ` · ${p.label}` : '');
            dot.addEventListener('mousemove', (ev) => showTip(label, ev));
            dot.addEventListener('mouseleave', hideTip);
            svg.append(dot);
          }
        });
      }
      stage.append(svg, tip);
    }

    series.forEach((s, idx) => {
      const col = resolveColor(s.color, idx);
      const b = h('button', { type: 'button', class: 'lv-leg-btn' },
        h('span', { class: 'lv-leg-dot', style: `background:${col}` }),
        h('span', { text: s.name }),
      );
      b.onclick = () => {
        if (hidden.has(idx)) hidden.delete(idx); else hidden.add(idx);
        b.classList.toggle('off', hidden.has(idx));
        draw();
      };
      legend.append(b);
    });

    draw();
    return wrapBlock(blk, h('div', { class: 'lv-chart-box' }, legend, stage));
  }

  /* ---------- Block 5: Matrix (Gate / Assumption / Verdict) ---------- */
  function renderMatrix(blk, onNavigate) {
    const cols = blk.columns || [];
    const rows = blk.rows || [];
    const tbl = h('table', { class: 'lg-tbl lv-mat' },
      h('thead', {}, h('tr', {}, h('th', { text: '' }), ...cols.map((c) => h('th', { class: 'lv-al-center', text: c.label })))),
      h('tbody', {}, ...rows.map((r) => h('tr', {},
        h('th', { class: 'lv-mat-rh' },
          h('div', { text: r.label }),
          r.sub ? h('div', { class: 'muted small', text: r.sub }) : null,
        ),
        ...cols.map((c) => {
          const cell = (r.cells || {})[c.key];
          if (!cell) return h('td', { class: 'lv-al-center muted', text: '—' });
          const st = cell.state || 'unknown';
          const lbl = cell.text || st.toUpperCase();
          const clickable = !!(cell.link_view && onNavigate);
          const chip = h(clickable ? 'button' : 'span', {
            type: clickable ? 'button' : null,
            class: 'lv-mat-cell lv-t-' + toneClass(st) + (clickable ? ' clickable' : ''),
            title: cell.detail || null,
            text: lbl,
            onclick: clickable ? () => onNavigate(cell.link_view, cell.link_tab || '') : null,
          });
          return h('td', { class: 'lv-al-center' }, chip);
        }),
      ))),
    );
    return wrapBlock(blk, h('div', { class: 'lg-tbl-wrap' }, tbl));
  }

  /* ---------- Block 6: Timeline ---------- */
  function renderTimeline(blk, onNavigate) {
    const ul = h('div', { class: 'lv-tl' });
    for (const it of blk.items || []) {
      const mrow = (it.metrics && Object.keys(it.metrics).length)
        ? h('div', { class: 'lv-mini-metrics' }, ...Object.entries(it.metrics).map(([k, v]) =>
          h('span', { class: 'lg-kv' }, h('span', { class: 'muted', text: k + ' ' }), h('strong', { text: String(v ?? '—') }))))
        : null;
      ul.append(h('div', { class: 'lv-tl-item' },
        h('span', { class: 'lv-tl-dot lv-t-' + toneClass(it.status) }),
        h('div', { class: 'lv-tl-body' },
          h('div', { class: 'lv-tl-head' },
            h('span', { class: 'lv-tl-ts', text: it.ts }),
            it.tag ? pill(it.tag, it.status) : null,
            h('strong', { text: it.title }),
            linkBtn('Open →', it.link_view, it.link_tab, onNavigate),
          ),
          it.detail ? h('p', { class: 'lv-tl-det', text: it.detail }) : null,
          mrow,
        ),
      ));
    }
    return wrapBlock(blk, ul);
  }

  /* ---------- Block 7: Drilldown Panel (Collapsible Accordions, Depth <= 1) ---------- */
  function renderDrilldown(blk, onNavigate) {
    const list = h('div', { class: 'lv-dd-list' });
    for (const it of blk.items || []) {
      const det = h('details', { class: 'lv-dd lv-b-' + toneClass(it.tone), open: !!it.open },
        h('summary', { class: 'lv-dd-sum' },
          h('strong', { text: it.title }),
          it.badge ? pill(it.badge, it.tone) : null,
          linkBtn('Open view →', it.link_view, it.link_tab, onNavigate),
        ),
        h('div', { class: 'lv-dd-body' },
          it.summary ? h('p', { class: 'gl-sec-p', text: it.summary }) : null,
          (it.kv && it.kv.length) ? h('dl', { class: 'gl-dl' }, ...it.kv.flatMap((p) => [
            h('dt', { text: p.k }), h('dd', { text: p.v == null ? '—' : String(p.v) }),
          ])) : null,
          ...(it.blocks || []).map((nb) => renderBlock(nb, onNavigate)),
        ),
      );
      list.append(det);
    }
    return wrapBlock(blk, list);
  }

  /* ---------- Block 8: Callout ---------- */
  function renderCallout(blk) {
    return h('div', { class: 'lv-callout lv-b-' + toneClass(blk.tone) },
      blk.title ? h('div', { class: 'lv-callout-h', text: blk.title }) : null,
      blk.body ? h('p', { class: 'gl-sec-p', text: blk.body }) : null,
      (blk.items && blk.items.length) ? h('ul', { class: 'lv-ul' }, ...blk.items.map((x) => h('li', { text: x }))) : null,
    );
  }

  /* ---------- Block 9: Native Live `sb_local_checks_v1` Binding ---------- */
  function renderLocalChecksBinding(blk) {
    const bound = blk.bound_checks || [];
    const miss = blk.missing_checks || [];
    const box = h('div', { class: 'lv-lc-list' });
    if (!bound.length && !miss.length) {
      box.append(h('p', { class: 'muted small', text: 'No sb_local_checks_v1 checks registered on this project yet.' }));
    }
    for (const c of bound) {
      const stateTone = c.paused ? 'warn' : (!c.enabled ? 'neutral' : (c.result_status === 'fail' || c.last_status === 'failed' || c.last_status === 'pin_mismatch' ? 'fail' : (c.result_status === 'warn' ? 'warn' : 'ok')));
      const stateTxt = c.paused ? 'PAUSED' : (c.enabled ? (c.last_status || 'ENABLED').toUpperCase() : 'OFF');
      const mrow = (c.metrics && Object.keys(c.metrics).length)
        ? h('div', { class: 'lv-mini-metrics' }, ...Object.entries(c.metrics).map(([k, v]) =>
          h('span', { class: 'lg-kv' }, h('span', { class: 'muted', text: k + ' ' }), h('strong', { text: String(v ?? '—') }))))
        : null;
      const frow = (c.findings && c.findings.length)
        ? h('ul', { class: 'lv-ul small' }, ...c.findings.map((f) => h('li', {}, pill(f.severity || 'info', f.severity), ' ', h('code', { class: 'lv-code', text: f.code }), ' ', h('span', { text: f.detail || '' }))))
        : null;
      const hrow = (c.recent_runs && c.recent_runs.length)
        ? h('div', { class: 'lv-lc-hist' },
          h('span', { class: 'muted small', text: 'Recent: ' }),
          ...c.recent_runs.map((r) => pill(`${r.status}${r.result_status ? ':' + r.result_status : ''}`, r.status === 'completed' ? (r.result_status || 'ok') : (r.status.startsWith('skipped') ? 'neutral' : 'fail'))),
        )
        : null;
      box.append(h('div', { class: 'lv-lc-card lv-b-' + stateTone },
        h('div', { class: 'lv-sec-card-h' },
          h('strong', { text: c.name }),
          pill(stateTxt, stateTone),
          c.result_changed ? pill('RESULT CHANGED', 'warn') : null,
          h('span', { class: 'muted small', text: `${c.spec} · v=${c.check_version} · pin=${(c.entry_sha256 || '').slice(0, 10)}` }),
        ),
        c.result_summary ? h('div', { class: 'lv-lc-sum', text: c.result_summary }) : null,
        h('div', { class: 'muted small lv-mono', text: `result_hash=${(c.last_completed_result_hash || 'none').slice(0, 12)} · prior=${(c.prior_result_hash || 'none').slice(0, 12)} · last_run=${c.last_run_at || '-'}` }),
        mrow, frow, hrow,
      ));
    }
    if (miss.length) {
      box.append(h('p', { class: 'muted small', text: 'Unregistered checks referenced by view: ' + miss.join(', ') }));
    }
    return wrapBlock(blk, box);
  }

  function wrapBlock(blk, content) {
    return h('section', { class: 'lv-blk' },
      blk.title ? h('h3', { class: 'lv-blk-h', text: blk.title }) : null,
      blk.subtitle ? h('p', { class: 'lv-blk-sub muted small', text: blk.subtitle }) : null,
      content,
    );
  }

  function renderBlock(blk, onNavigate) {
    if (!blk || !blk.type) return null;
    if (blk.type === 'kpi_cards') return renderKpiCards(blk, onNavigate);
    if (blk.type === 'section_cards') return renderSectionCards(blk, onNavigate);
    if (blk.type === 'comparison_table') return renderComparisonTable(blk, onNavigate);
    if (blk.type === 'chart') return renderChart(blk);
    if (blk.type === 'matrix') return renderMatrix(blk, onNavigate);
    if (blk.type === 'timeline') return renderTimeline(blk, onNavigate);
    if (blk.type === 'drilldown_panel') return renderDrilldown(blk, onNavigate);
    if (blk.type === 'callout') return renderCallout(blk);
    if (blk.type === 'local_checks_binding') return renderLocalChecksBinding(blk);
    return h('p', { class: 'muted small', text: 'Unsupported block type: ' + blk.type });
  }

  function renderProvenanceFooter(view) {
    const hp = view.host_provenance || {};
    const pr = view.provenance || {};
    const items = [];
    if (hp.relpath) items.push(['file', hp.relpath]);
    if (hp.file_sha256) items.push(['file_sha256', hp.file_sha256.slice(0, 16)]);
    if (hp.mtime) items.push(['mtime', hp.mtime]);
    if (pr.generator) items.push(['generator', pr.generator + (pr.generator_version ? '@' + pr.generator_version : '')]);
    if (pr.generated_at) items.push(['generated_at', pr.generated_at]);
    if (pr.input_sha256) items.push(['input_sha256', pr.input_sha256.slice(0, 16)]);
    if (pr.receipt_refs && pr.receipt_refs.length) items.push(['receipts', pr.receipt_refs.join(', ')]);
    if (pr.source_paths && pr.source_paths.length) items.push(['sources', pr.source_paths.join(', ')]);
    return h('footer', { class: 'lv-prov' },
      h('div', { class: 'lv-prov-h', text: 'Host-Verified Provenance · Pure Typed JSON (Zero Raw HTML)' }),
      h('div', { class: 'lv-prov-grid' }, ...items.map(([k, v]) =>
        h('span', { class: 'lg-kv' }, h('span', { class: 'muted', text: k + ' ' }), h('strong', { text: v })))),
      pr.notes ? h('div', { class: 'muted small', text: pr.notes }) : null,
    );
  }

  /* ---------- Top-Level View Renderer ---------- */
  function renderView(view, opts) {
    const onNavigate = opts && opts.onNavigate;
    const onBack = opts && opts.onBack;
    const backLabel = (opts && opts.backLabel) || '';
    const initialTab = (opts && opts.initialTab) || '';
    const tabs = view.tabs || [];
    let activeTab = (initialTab && tabs.some((t) => t.id === initialTab)) ? initialTab : (tabs[0] ? tabs[0].id : '');

    const root = h('div', { class: 'lv-view' });
    const header = h('div', { class: 'lv-head' },
      h('div', { class: 'lv-head-row' },
        onBack ? h('button', { type: 'button', class: 'btn small', text: '← ' + (backLabel || 'Back'), onclick: onBack }) : null,
        h('h2', { class: 'gl-dh2', text: view.title }),
        pill(view.status || 'ok', view.status),
        view.pinned ? pill(view.home ? 'HOME' : 'PINNED', 'info') : null,
        ...(view.badges || []).map((b) => pill(b.label, b.tone)),
      ),
      view.subtitle ? h('p', { class: 'muted small lv-sub', text: view.subtitle }) : null,
      h('div', { class: 'muted small lv-mono', text: `id=${view.id}` + (view.section ? ` · section=${view.section}` : '') + (view.division ? ` · division=${view.division}` : '') + (view.as_of ? ` · as_of=${view.as_of}` : '') }),
    );
    root.append(header);

    // Top-level summary blocks (always visible above sub-tabs)
    for (const blk of view.blocks || []) {
      const node = renderBlock(blk, onNavigate);
      if (node) root.append(node);
    }

    // Optional multi-tab sections inside a single view
    if (tabs.length) {
      const tabBar = h('div', { class: 'gl-tabs lg-wrap-tabs lv-subtabs' });
      const tabBody = h('div', { class: 'lv-tab-body' });
      const btns = {};
      function paintTab() {
        for (const t of tabs) btns[t.id].classList.toggle('on', t.id === activeTab);
        tabBody.replaceChildren();
        const cur = tabs.find((t) => t.id === activeTab) || tabs[0];
        if (cur) {
          for (const blk of cur.blocks || []) {
            const node = renderBlock(blk, onNavigate);
            if (node) tabBody.append(node);
          }
        }
      }
      for (const t of tabs) {
        btns[t.id] = h('button', {
          type: 'button',
          class: 'btn small' + (t.id === activeTab ? ' on' : ''),
          text: t.label,
          onclick: () => { activeTab = t.id; paintTab(); },
        });
        tabBar.append(btns[t.id]);
      }
      paintTab();
      root.append(tabBar, tabBody);
    }

    root.append(renderProvenanceFooter(view));
    return root;
  }

  window.SwitchboardLeagueViews = { renderView, renderBlock };
})();
