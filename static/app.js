(() => {
  'use strict';

  const IVS = [3, 5, 10];
  const LS_KEY = 'fxboard.interval';
  const LS_PAGE = 'fxboard.page';
  const HIST_EVERY = 60000;
  const BJ_OFF = 8 * 3600e3;
  const SRC = { sina: '新浪', eastmoney: '东财' };
  const SRC_FULL = { sina: '新浪财经', eastmoney: '东方财富' };
  const PERIOD_DEF = { day: 90, week: 80, month: 60 };
  const CONN_TEXT = {
    init: '连接中…', live: '实时连接正常', backup: '备用源运行中', degraded: '部分数据异常',
    closed: '休市中', error: '上游连接异常', offline: '本地服务断开',
  };

  let interval = (() => { const v = Number(localStorage.getItem(LS_KEY)); return IVS.includes(v) ? v : 5; })();
  let activePage = (() => {
    const h = (location.hash || '').replace('#', '').toLowerCase();
    if (h === 'etf' || h === 'futures') return h;
    const saved = localStorage.getItem(LS_PAGE);
    return saved === 'etf' ? 'etf' : 'futures';
  })();
  const cid = sessionStorage.getItem('fxboard.cid') || (() => {
    const c = Math.random().toString(36).slice(2, 10);
    sessionStorage.setItem('fxboard.cid', c);
    return c;
  })();

  const $ = (s, root = document) => root.querySelector(s);
  const grid = $('#grid');
  const etfView = $('#etfView');
  const premPop = $('#premPop');
  const tpl = $('#cardTpl');
  const etfRowTpl = $('#etfRowTpl');
  const cards = {};
  const etfRows = {};
  const pendingHist = {};
  const pageState = {
    futures: { overall: 'init', serverTs: null, loaded: false, histLoaded: false },
    etf: { overall: 'init', serverTs: null, loaded: false, histLoaded: false },
  };
  const sortState = { key: 'premium_pct', dir: 'asc' };
  let serverTs = Date.now();

  // ---------------------------------------------------------------- 格式化（固定北京时间）
  const bj = (ms) => new Date(ms + BJ_OFF).toISOString();
  const bjHMS = (ms) => bj(ms).slice(11, 19);
  const bjHM = (ms) => bj(ms).slice(11, 16);
  const bjDay = (ms) => bj(ms).slice(0, 10);
  const fmt = (v, d) => (v == null || !isFinite(v)) ? '--'
    : v.toLocaleString('en-US', { minimumFractionDigits: d, maximumFractionDigits: d });
  const signed = (v, d) => (v == null || !isFinite(v)) ? '--' : (v > 0 ? '+' : v < 0 ? '−' : '') + fmt(Math.abs(v), d);

  // ---------------------------------------------------------------- 顶部栏
  function setConn(state) {
    const el = $('#conn');
    el.dataset.state = state;
    $('#connText').textContent = CONN_TEXT[state] || state;
  }
  function syncSeg() {
    for (const b of $('#seg').children) b.setAttribute('aria-pressed', String(Number(b.dataset.iv) === interval));
  }
  function syncPageHeader() {
    const st = pageState[activePage];
    setConn(st.overall || 'init');
    $('#lastRefresh').textContent = st.serverTs ? bjHMS(st.serverTs) : '--:--:--';
  }
  function setPage(page, pushHash = true) {
    if (page !== 'futures' && page !== 'etf') return;
    activePage = page;
    localStorage.setItem(LS_PAGE, page);
    if (pushHash && location.hash !== '#' + page) {
      history.replaceState(null, '', '#' + page);
    }
    grid.hidden = page !== 'futures';
    etfView.hidden = page !== 'etf';
    document.title = page === 'etf' ? '美股ETF · 行情盯盘' : '外盘期货 · 行情盯盘';
    for (const b of $('#pageSeg').children) {
      const on = b.dataset.page === page;
      b.setAttribute('aria-pressed', String(on));
      b.setAttribute('aria-selected', String(on));
    }
    hidePremPop();
    syncPageHeader();
    requestAnimationFrame(() => {
      if (page === 'futures') Object.values(cards).forEach(drawChart);
      else Object.values(etfRows).forEach(drawMiniChart);
    });
    poll();
    if (!pageState[page].histLoaded) loadHistory(page);
  }
  $('#pageSeg').addEventListener('click', (e) => {
    const b = e.target.closest('button[data-page]');
    if (!b || b.dataset.page === activePage) return;
    setPage(b.dataset.page);
  });
  window.addEventListener('hashchange', () => {
    const h = (location.hash || '').replace('#', '').toLowerCase();
    if ((h === 'etf' || h === 'futures') && h !== activePage) setPage(h, false);
  });
  $('#seg').addEventListener('click', (e) => {
    const b = e.target.closest('button');
    if (!b) return;
    interval = Number(b.dataset.iv);
    localStorage.setItem(LS_KEY, String(interval));
    syncSeg();
    poll();
  });
  $('#refreshBtn').addEventListener('click', () => {
    const btn = $('#refreshBtn');
    btn.classList.remove('spin'); void btn.offsetWidth; btn.classList.add('spin');
    poll(true).then(() => loadHistory(activePage));
  });
  syncSeg();

  // ---------------------------------------------------------------- 卡片
  function ensureCard(q) {
    if (cards[q.id]) return cards[q.id];
    const el = tpl.content.firstElementChild.cloneNode(true);
    const c = {
      id: q.id, el, d: q.decimals ?? 2, lastPrice: null, prev: null, hist: null, geom: null, hoverX: null,
      price: $('.price', el), abs: $('.abs', el), pct: $('.pct', el), badge: $('.badge', el),
      btxt: $('.btxt', el), chart: $('.chart', el), svg: $('.spark', el), tip: $('.tip', el),
    };
    $('.cn', el).textContent = q.name_cn;
    $('.en', el).textContent = `${q.name_en} · ${q.id}`;
    $('.prevLabel', el).textContent = q.id === 'XAU' ? '昨收' : '昨结';
    c.chart.addEventListener('pointermove', (e) => {
      c.hoverX = e.clientX - c.chart.getBoundingClientRect().left;
      showHover(c);
    });
    c.chart.addEventListener('pointerleave', () => { c.hoverX = null; hideHover(c); });
    el.addEventListener('click', () => openKline(q.id));
    el.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); openKline(q.id); }
    });
    grid.appendChild(el);
    cards[q.id] = c;
    if (pendingHist[q.id]) { c.hist = pendingHist[q.id]; delete pendingHist[q.id]; }
    return c;
  }

  function badgeOf(q) {
    if (q.status === 'error') return ['error', '连接异常'];
    if (q.status === 'closed') return ['closed', '休市或无更新'];
    if (q.status === 'stale') return ['closed', '数据延迟'];
    return q.backup ? ['backup', '备用源'] : ['live', '正常实时'];
  }

  function updateCard(q) {
    const c = ensureCard(q);
    const d = c.d;
    const dir = q.change > 0 ? 'up' : q.change < 0 ? 'down' : 'flat';
    c.el.dataset.dir = dir;
    c.el.classList.toggle('dim', q.status === 'stale' || q.status === 'error');

    if (q.price != null) {
      if (c.lastPrice != null && q.price !== c.lastPrice) {
        const cls = q.price > c.lastPrice ? 'flash-up' : 'flash-down';
        c.price.classList.remove('flash-up', 'flash-down');
        void c.price.offsetWidth;
        c.price.classList.add(cls);
      }
      c.lastPrice = q.price;
    }
    c.price.textContent = fmt(q.price, d);
    c.abs.textContent = signed(q.change, d);
    c.pct.textContent = q.change_pct == null ? '--' : signed(q.change_pct, 2) + '%';
    $('.high', c.el).textContent = fmt(q.high, d);
    $('.low', c.el).textContent = fmt(q.low, d);
    $('.prev', c.el).textContent = fmt(q.prev_close, d);
    $('.time', c.el).textContent = q.quote_ts
      ? (bjDay(q.quote_ts) === bjDay(serverTs) ? bjHMS(q.quote_ts) : `${bj(q.quote_ts).slice(5, 10)} ${bjHMS(q.quote_ts)}`)
      : '--';

    const [kind, text] = badgeOf(q);
    c.badge.dataset.kind = kind;
    c.btxt.textContent = q.source ? `${SRC[q.source] || q.source} · ${text}` : text;
    c.badge.title = [q.message, q.last_update ? `最后成功更新 ${q.last_update}（北京时间）` : ''].filter(Boolean).join('\n');

    if (q.prev_close != null) c.prev = q.prev_close;
    // 实时报价追加到本地分时序列（同一分钟内替换最后一个点）
    if (c.hist && q.quote_ts && q.price != null && q.quote_ts >= (c.hist.session_start || 0)) {
      const pts = c.hist.points;
      const last = pts[pts.length - 1];
      if (!last || q.quote_ts > last[0]) {
        if (last && Math.floor(last[0] / 60000) === Math.floor(q.quote_ts / 60000)) pts[pts.length - 1] = [q.quote_ts, q.price];
        else pts.push([q.quote_ts, q.price]);
      }
    }
    c.quote = q;
    drawChart(c);
    if (K.open && K.sid === q.id) syncModalLive(q);
  }

  // ---------------------------------------------------------------- 迷你分时 (原生 SVG)
  const PAD = { t: 10, b: 18, l: 2, r: 8 };

  function drawChart(c) {
    const w = c.chart.clientWidth, h = c.chart.clientHeight;
    const pts = c.hist ? c.hist.points : [];
    c.chart.classList.toggle('has-data', pts.length > 1);
    if (!w || !h || pts.length < 2) { c.svg.innerHTML = ''; c.geom = null; hideHover(c); return; }
    c.svg.setAttribute('viewBox', `0 0 ${w} ${h}`);

    const prev = c.prev ?? c.hist.prev_close;
    const t0 = pts[0][0], t1 = pts[pts.length - 1][0];
    let lo = Infinity, hi = -Infinity;
    for (const p of pts) { if (p[1] < lo) lo = p[1]; if (p[1] > hi) hi = p[1]; }
    if (prev != null) { lo = Math.min(lo, prev); hi = Math.max(hi, prev); }
    const span = (hi - lo) || hi * 0.001 || 1;
    lo -= span * 0.08; hi += span * 0.08;
    const iw = w - PAD.l - PAD.r, ih = h - PAD.t - PAD.b;
    const x = (t) => PAD.l + (t1 === t0 ? iw : (t - t0) / (t1 - t0) * iw);
    const y = (p) => PAD.t + (hi - p) / (hi - lo) * ih;

    const last = pts[pts.length - 1];
    const base = prev ?? pts[0][1];
    const color = last[1] > base ? 'var(--up)' : last[1] < base ? 'var(--down)' : 'var(--flat)';

    // 每像素列最多保留 2 个点，避免上千点时 DOM 过重
    let d = '', step = Math.max(1, Math.floor(pts.length / (iw * 2)));
    for (let i = 0; i < pts.length; i += step) d += (d ? 'L' : 'M') + x(pts[i][0]).toFixed(1) + ',' + y(pts[i][1]).toFixed(1);
    d += 'L' + x(last[0]).toFixed(1) + ',' + y(last[1]).toFixed(1);
    const area = `${d}L${x(t1).toFixed(1)},${PAD.t + ih}L${x(t0).toFixed(1)},${PAD.t + ih}Z`;
    const lx = x(last[0]), ly = y(last[1]);
    const gid = `g-${c.id}`;
    const label = c.id === 'XAU' ? '昨收' : '昨结';

    let s = `<defs><linearGradient id="${gid}" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0" stop-color="${color}" stop-opacity=".22"/><stop offset="1" stop-color="${color}" stop-opacity="0"/></linearGradient></defs>
      <path d="${area}" fill="url(#${gid})"/>`;
    if (prev != null) {
      const py = y(prev).toFixed(1);
      s += `<line class="ref" x1="${PAD.l}" x2="${w - PAD.r}" y1="${py}" y2="${py}"/>
        <text class="reflbl" x="${PAD.l + 2}" y="${(y(prev) - 4).toFixed(1)}">${label} ${fmt(prev, c.d)}</text>`;
    }
    s += `<path class="line" d="${d}" stroke="${color}"/>
      <text class="axis" x="${PAD.l}" y="${h - 3}">${bjHM(t0)}</text>
      <text class="axis" x="${w - PAD.r}" y="${h - 3}" text-anchor="end">${bjHM(t1)}</text>
      <circle class="pulse" cx="${lx.toFixed(1)}" cy="${ly.toFixed(1)}" r="3" fill="${color}"/>
      <circle cx="${lx.toFixed(1)}" cy="${ly.toFixed(1)}" r="3" fill="${color}"/>
      <g class="hover" visibility="hidden"><line class="hair" y1="${PAD.t}" y2="${PAD.t + ih}"/>
        <circle r="3.5" fill="${color}" stroke="var(--surface)" stroke-width="1.5"/></g>`;
    c.svg.innerHTML = s;
    c.geom = { pts, x, y, t0, t1, iw, prev, w };
    if (c.hoverX != null) showHover(c);
  }

  function showHover(c) {
    const g = c.geom;
    if (!g) return;
    const t = g.t0 + (c.hoverX - PAD.l) / g.iw * (g.t1 - g.t0);
    let lo = 0, hi = g.pts.length - 1;
    while (hi - lo > 1) { const m = (lo + hi) >> 1; if (g.pts[m][0] < t) lo = m; else hi = m; }
    const p = Math.abs(g.pts[lo][0] - t) <= Math.abs(g.pts[hi][0] - t) ? g.pts[lo] : g.pts[hi];
    const px = g.x(p[0]), py = g.y(p[1]);
    const grp = c.svg.querySelector('.hover');
    if (!grp) return;
    grp.setAttribute('visibility', 'visible');
    const line = grp.querySelector('line'), dot = grp.querySelector('circle');
    line.setAttribute('x1', px); line.setAttribute('x2', px);
    dot.setAttribute('cx', px); dot.setAttribute('cy', py);
    const chg = g.prev ? (p[1] - g.prev) / g.prev * 100 : null;
    c.tip.innerHTML = `${bjHM(p[0])}<b>${fmt(p[1], c.d)}</b>${chg == null ? '' : ` <span style="color:${chg > 0 ? 'var(--up)' : chg < 0 ? 'var(--down)' : 'var(--flat)'}">${signed(chg, 2)}%</span>`}`;
    c.tip.hidden = false;
    const tw = c.tip.offsetWidth, th = c.tip.offsetHeight;
    c.tip.style.left = Math.min(Math.max(px - tw / 2, 0), g.w - tw) + 'px';
    c.tip.style.top = (py < th + 14 ? Math.min(py + 10, c.chart.clientHeight - th) : py - th - 10) + 'px';
  }
  function hideHover(c) {
    c.tip.hidden = true;
    const grp = c.svg.querySelector('.hover');
    if (grp) grp.setAttribute('visibility', 'hidden');
  }

  // ---------------------------------------------------------------- 第二面：美股 ETF 列表
  const MPAD = { t: 4, b: 4, l: 2, r: 4 };

  function premiumTier(p) {
    if (p == null || !isFinite(p)) return 'flat';
    if (p < 0) return 'discount';
    if (p < 2) return 'neutral';
    if (p < 5) return 'warn';
    return 'high';
  }

  function showPremPop(r, anchorEl) {
    const q = r.quote;
    if (!q) return;
    const clsOf = (v) => (v == null || !isFinite(v)) ? '' : (v > 0 ? 'up' : v < 0 ? 'down' : '');
    const modeTag = q.premium_mode === 'estimated' ? '实时期货+汇率估算'
      : q.premium_mode === 'estimated_no_fx' ? '仅期货估算'
      : q.premium_mode === 'static' ? '官方净值静态' : '暂无净值';
    const futLbl = q.benchmark === 'ES' ? '标普期货 ES' : '纳指期货 NQ';
    let html = `<div class="pp-title"><span>${q.name_cn} (${q.id})</span><span style="color:var(--muted);font-weight:400">${modeTag}</span></div>`;
    html += `<div class="pp-row"><span>官方净值 (${q.nav_date || '--'})</span><b>${fmt(q.nav, 4)}</b></div>`;
    if (q.iopv != null) {
      html += `<div class="pp-row"><span>官方参考净值 (IOPV)</span><b>${fmt(q.iopv, 4)} · 官方溢价 ${q.official_premium_pct == null ? '--' : signed(q.official_premium_pct, 2) + '%'}</b></div>`;
    }
    if (q.fut_ref != null && q.fut_now != null) {
      html += `<div class="pp-row"><span>${futLbl} (${q.fut_ref_date || '--'} → 现)</span><b class="${clsOf(q.fut_chg_pct)}">${fmt(q.fut_ref, 2)} → ${fmt(q.fut_now, 2)} (${signed(q.fut_chg_pct, 2)}%)</b></div>`;
    }
    if (q.fx_ref != null && q.fx_now != null) {
      html += `<div class="pp-row"><span>离岸汇率 (${q.fx_ref_date || '--'} → 现)</span><b class="${clsOf(q.fx_chg_pct)}">${fmt(q.fx_ref, 4)} → ${fmt(q.fx_now, 4)} (${signed(q.fx_chg_pct, 2)}%)</b></div>`;
    }
    html += `<div class="pp-row"><span>推算预估净值</span><b>${fmt(q.est_nav, 4)}</b></div>`;
    html += `<div class="pp-row"><span>现价 / 估算溢价</span><b>${fmt(q.price, r.d)} / ${q.premium_pct == null ? '--' : signed(q.premium_pct, 2) + '%'}</b></div>`;
    if (q.premium_note) {
      html += `<div class="pp-note">注：${q.premium_note}</div>`;
    }
    premPop.innerHTML = html;
    premPop.hidden = false;
    const rect = anchorEl.getBoundingClientRect();
    const pw = premPop.offsetWidth, ph = premPop.offsetHeight;
    let left = rect.right - pw;
    if (left < 8) left = Math.min(rect.left, window.innerWidth - pw - 8);
    let top = rect.bottom + 6;
    if (top + ph > window.innerHeight - 8) top = Math.max(8, rect.top - ph - 6);
    premPop.style.left = Math.max(8, left) + 'px';
    premPop.style.top = top + 'px';
  }
  function hidePremPop() { premPop.hidden = true; }

  function ensureEtfRow(q) {
    if (etfRows[q.id]) return etfRows[q.id];
    const el = etfRowTpl.content.firstElementChild.cloneNode(true);
    const r = {
      id: q.id, group: q.group, el, d: q.decimals ?? 3,
      lastPrice: null, prev: null, hist: null, geom: null, hoverX: null, quote: null,
      price: $('.r-price', el), pct: $('.r-pct', el), abs: $('.r-abs', el),
      est: $('.r-est', el), navsub: $('.r-navsub', el), offPrem: $('.off-prem-pill', el), prem: $('.prem-cell .prem-pill', el),
      high: $('.r-high', el), low: $('.r-low', el), prevEl: $('.r-prev', el),
      time: $('.r-time', el), badge: $('.r-badge', el), btxt: $('.r-btxt', el),
      chart: $('.r-chart', el), svg: $('.spark', el), tip: $('.tip', el),
    };
    $('.r-cn', el).textContent = q.name_cn;
    $('.r-code', el).textContent = q.name_en;
    r.chart.addEventListener('pointermove', (e) => {
      r.hoverX = e.clientX - r.chart.getBoundingClientRect().left;
      showMiniHover(r);
    });
    r.chart.addEventListener('pointerleave', () => { r.hoverX = null; hideMiniHover(r); });
    for (const cell of [$('.nav-cell', el), $('.off-prem-cell', el), $('.prem-cell', el)]) {
      cell.addEventListener('pointerenter', () => showPremPop(r, cell));
      cell.addEventListener('pointerleave', hidePremPop);
    }
    el.addEventListener('click', () => { hidePremPop(); openKline(q.id); });
    el.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); hidePremPop(); openKline(q.id); }
    });
    const tbody = q.group === 'SP500' ? $('#tbodySP500') : $('#tbodyNDX100');
    tbody.appendChild(el);
    etfRows[q.id] = r;
    if (pendingHist[q.id]) { r.hist = pendingHist[q.id]; delete pendingHist[q.id]; }
    return r;
  }

  function updateEtfRow(q) {
    const r = ensureEtfRow(q);
    const d = r.d;
    const dir = q.change > 0 ? 'up' : q.change < 0 ? 'down' : 'flat';
    r.el.dataset.dir = dir;
    r.el.classList.toggle('dim', q.status === 'stale' || q.status === 'error');

    if (q.price != null) {
      if (r.lastPrice != null && q.price !== r.lastPrice) {
        const cls = q.price > r.lastPrice ? 'flash-up' : 'flash-down';
        r.price.classList.remove('flash-up', 'flash-down');
        void r.price.offsetWidth;
        r.price.classList.add(cls);
      }
      r.lastPrice = q.price;
    }
    r.price.textContent = fmt(q.price, d);
    r.pct.textContent = q.change_pct == null ? '--' : signed(q.change_pct, 2) + '%';
    r.abs.textContent = signed(q.change, d);

    r.est.textContent = fmt(q.est_nav, 4);
    if (q.nav != null) {
      const tag = q.premium_mode === 'static' ? '静态' : q.premium_mode === 'estimated_no_fx' ? '无汇' : '净';
      r.navsub.textContent = `${tag} ${fmt(q.nav, 4)}`;
    } else {
      r.navsub.textContent = '净值暂缺';
    }
    r.offPrem.dataset.tier = premiumTier(q.official_premium_pct);
    r.offPrem.textContent = q.official_premium_pct == null ? '--' : signed(q.official_premium_pct, 2) + '%';
    r.prem.dataset.tier = premiumTier(q.premium_pct);
    r.prem.textContent = q.premium_pct == null ? '--' : signed(q.premium_pct, 2) + '%';

    r.high.textContent = fmt(q.high, d);
    r.low.textContent = fmt(q.low, d);
    r.prevEl.textContent = fmt(q.prev_close, d);
    r.time.textContent = q.quote_ts
      ? (bjDay(q.quote_ts) === bjDay(serverTs) ? bjHMS(q.quote_ts) : `${bj(q.quote_ts).slice(5, 10)} ${bjHMS(q.quote_ts)}`)
      : '--';

    const [kind, text] = badgeOf(q);
    const shortText = text === '休市或无更新' ? '休市' : text === '正常实时' ? '实时' : text;
    r.badge.dataset.kind = kind;
    r.btxt.textContent = q.source ? `${SRC[q.source] || q.source} · ${shortText}` : shortText;
    r.badge.title = [q.message, q.last_update ? `最后成功更新 ${q.last_update}（北京时间）` : ''].filter(Boolean).join('\n');

    if (q.prev_close != null) r.prev = q.prev_close;
    if (r.hist && q.quote_ts && q.price != null && q.quote_ts >= (r.hist.session_start || 0)) {
      const pts = r.hist.points;
      const last = pts[pts.length - 1];
      if (!last || q.quote_ts > last[0]) {
        if (last && Math.floor(last[0] / 60000) === Math.floor(q.quote_ts / 60000)) pts[pts.length - 1] = [q.quote_ts, q.price];
        else pts.push([q.quote_ts, q.price]);
      }
    }
    r.quote = q;
    if (!etfView.hidden) drawMiniChart(r);
    if (K.open && K.sid === q.id) syncModalLive(q);
  }

  function renderBenchmarks(benches) {
    const fx = benches && benches.USDCNH;
    const mkItem = (b, label, dec) => {
      if (!b || b.price == null) return `<span class="bitem"><span>${label}</span><span class="bval">--</span></span>`;
      const cls = b.change > 0 ? 'up' : b.change < 0 ? 'down' : 'flat';
      const pctStr = b.change_pct == null ? '' : `${signed(b.change_pct, 2)}%`;
      return `<span class="bitem"><span>${label}</span><span class="bval">${fmt(b.price, dec)}</span><span class="bchg ${cls}">${pctStr}</span></span>`;
    };
    $('#benchSP500').innerHTML = mkItem(benches && benches.ES, '标普期货 ES', 2) + mkItem(fx, 'USD/CNH', 4);
    $('#benchNDX100').innerHTML = mkItem(benches && benches.NQ, '纳指期货 NQ', 2) + mkItem(fx, 'USD/CNH', 4);
  }

  function syncSortHeaders() {
    for (const btn of document.querySelectorAll('.etf-thead button.th')) {
      const on = btn.dataset.sort === sortState.key;
      btn.classList.toggle('sorted', on);
      const ic = btn.querySelector('i');
      if (ic) ic.textContent = on ? (sortState.dir === 'asc' ? '▲' : '▼') : '';
    }
  }

  function sortGroup(group) {
    const tbody = group === 'SP500' ? $('#tbodySP500') : $('#tbodyNDX100');
    const rows = Object.values(etfRows).filter((r) => r.group === group);
    const cntEl = group === 'SP500' ? $('#cntSP500') : $('#cntNDX100');
    if (cntEl) cntEl.textContent = String(rows.length);
    const { key, dir } = sortState;
    const mult = dir === 'asc' ? 1 : -1;
    rows.sort((a, b) => {
      if (key === 'id') return a.id.localeCompare(b.id) * mult;
      const va = a.quote ? a.quote[key] : null;
      const vb = b.quote ? b.quote[key] : null;
      const na = va == null || !isFinite(va);
      const nb = vb == null || !isFinite(vb);
      if (na && nb) return a.id.localeCompare(b.id);
      if (na) return 1;
      if (nb) return -1;
      if (va !== vb) return (va - vb) * mult;
      return a.id.localeCompare(b.id);
    });
    // 仅在顺序变化时重排 DOM，避免打断 hover 和动画
    let changed = tbody.children.length !== rows.length;
    if (!changed) {
      for (let i = 0; i < rows.length; i++) {
        if (tbody.children[i] !== rows[i].el) { changed = true; break; }
      }
    }
    if (changed) {
      const frag = document.createDocumentFragment();
      for (const r of rows) frag.appendChild(r.el);
      tbody.appendChild(frag);
    }
  }

  function sortAllEtfs() {
    syncSortHeaders();
    sortGroup('SP500');
    sortGroup('NDX100');
  }

  for (const thead of document.querySelectorAll('.etf-thead')) {
    thead.addEventListener('click', (e) => {
      const btn = e.target.closest('button.th[data-sort]');
      if (!btn) return;
      const key = btn.dataset.sort;
      if (sortState.key === key) {
        sortState.dir = sortState.dir === 'asc' ? 'desc' : 'asc';
      } else {
        sortState.key = key;
        sortState.dir = (key === 'premium_pct' || key === 'official_premium_pct' || key === 'id') ? 'asc' : 'desc';
      }
      sortAllEtfs();
    });
  }
  etfView.addEventListener('scroll', hidePremPop);

  function drawMiniChart(r) {
    const w = r.chart.clientWidth, h = r.chart.clientHeight;
    const pts = r.hist ? r.hist.points : [];
    r.chart.classList.toggle('has-data', pts.length > 1);
    if (!w || !h || pts.length < 2) { r.svg.innerHTML = ''; r.geom = null; hideMiniHover(r); return; }
    r.svg.setAttribute('viewBox', `0 0 ${w} ${h}`);

    const prev = r.prev ?? r.hist.prev_close;
    const t0 = pts[0][0], t1 = pts[pts.length - 1][0];
    let lo = Infinity, hi = -Infinity;
    for (const p of pts) { if (p[1] < lo) lo = p[1]; if (p[1] > hi) hi = p[1]; }
    if (prev != null) { lo = Math.min(lo, prev); hi = Math.max(hi, prev); }
    const span = (hi - lo) || hi * 0.001 || 1;
    lo -= span * 0.1; hi += span * 0.1;
    const iw = w - MPAD.l - MPAD.r, ih = h - MPAD.t - MPAD.b;
    const x = (t) => MPAD.l + (t1 === t0 ? iw : (t - t0) / (t1 - t0) * iw);
    const y = (p) => MPAD.t + (hi - p) / (hi - lo) * ih;

    const last = pts[pts.length - 1];
    const base = prev ?? pts[0][1];
    const color = last[1] > base ? 'var(--up)' : last[1] < base ? 'var(--down)' : 'var(--flat)';

    let d = '', step = Math.max(1, Math.floor(pts.length / (iw * 2)));
    for (let i = 0; i < pts.length; i += step) d += (d ? 'L' : 'M') + x(pts[i][0]).toFixed(1) + ',' + y(pts[i][1]).toFixed(1);
    d += 'L' + x(last[0]).toFixed(1) + ',' + y(last[1]).toFixed(1);
    const area = `${d}L${x(t1).toFixed(1)},${MPAD.t + ih}L${x(t0).toFixed(1)},${MPAD.t + ih}Z`;
    const lx = x(last[0]), ly = y(last[1]);
    const gid = `mg-${r.id}`;

    let s = `<defs><linearGradient id="${gid}" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0" stop-color="${color}" stop-opacity=".22"/><stop offset="1" stop-color="${color}" stop-opacity="0"/></linearGradient></defs>
      <path d="${area}" fill="url(#${gid})"/>`;
    if (prev != null) {
      const py = y(prev).toFixed(1);
      s += `<line class="ref" x1="${MPAD.l}" x2="${w - MPAD.r}" y1="${py}" y2="${py}"/>`;
    }
    s += `<path class="line" d="${d}" stroke="${color}"/>
      <circle cx="${lx.toFixed(1)}" cy="${ly.toFixed(1)}" r="2.2" fill="${color}"/>
      <g class="hover" visibility="hidden"><line class="hair" y1="${MPAD.t}" y2="${MPAD.t + ih}"/>
        <circle r="3" fill="${color}" stroke="var(--surface)" stroke-width="1.4"/></g>`;
    r.svg.innerHTML = s;
    r.geom = { pts, x, y, t0, t1, iw, prev, w };
    if (r.hoverX != null) showMiniHover(r);
  }

  function showMiniHover(r) {
    const g = r.geom;
    if (!g) return;
    const t = g.t0 + (r.hoverX - MPAD.l) / g.iw * (g.t1 - g.t0);
    let lo = 0, hi = g.pts.length - 1;
    while (hi - lo > 1) { const m = (lo + hi) >> 1; if (g.pts[m][0] < t) lo = m; else hi = m; }
    const p = Math.abs(g.pts[lo][0] - t) <= Math.abs(g.pts[hi][0] - t) ? g.pts[lo] : g.pts[hi];
    const px = g.x(p[0]), py = g.y(p[1]);
    const grp = r.svg.querySelector('.hover');
    if (!grp) return;
    grp.setAttribute('visibility', 'visible');
    const line = grp.querySelector('line'), dot = grp.querySelector('circle');
    line.setAttribute('x1', px); line.setAttribute('x2', px);
    dot.setAttribute('cx', px); dot.setAttribute('cy', py);
    const chg = g.prev ? (p[1] - g.prev) / g.prev * 100 : null;
    r.tip.innerHTML = `${bjHM(p[0])}<b>${fmt(p[1], r.d)}</b>${chg == null ? '' : ` <span style="color:${chg > 0 ? 'var(--up)' : chg < 0 ? 'var(--down)' : 'var(--flat)'}">${signed(chg, 2)}%</span>`}`;
    r.tip.hidden = false;
    const tw = r.tip.offsetWidth;
    r.tip.style.left = Math.min(Math.max(px - tw / 2, -20), g.w - tw + 20) + 'px';
    r.tip.style.top = '-26px';
  }
  function hideMiniHover(r) {
    r.tip.hidden = true;
    const grp = r.svg.querySelector('.hover');
    if (grp) grp.setAttribute('visibility', 'hidden');
  }

  // ---------------------------------------------------------------- K线弹窗（原生 HiDPI Canvas）
  const modal = $('#klineModal');
  const mStage = $('#mStage');
  const kCanvas = $('#kCanvas');
  const mHud = $('#mHud');
  const mMsg = $('#mMsg');
  const mMeta = $('#mMeta');
  const K = {
    open: false, sid: null, period: 'day', d: 2, bars: [], ma5: [], ma10: [], ma20: [],
    endIdx: 0, count: 90, hoverIdx: -1, hoverY: null, reqSeq: 0,
    drag: null, source: null, stale: false,
  };

  function calcMA(bars, n) {
    const out = new Array(bars.length).fill(null);
    let sum = 0;
    for (let i = 0; i < bars.length; i++) {
      sum += bars[i].c;
      if (i >= n) sum -= bars[i - n].c;
      if (i >= n - 1) out[i] = sum / n;
    }
    return out;
  }

  function syncPeriodBtns() {
    for (const b of $('#kPeriodSeg').children) {
      b.setAttribute('aria-pressed', String(b.dataset.p === K.period));
    }
  }

  function syncModalLive(q) {
    if (!q) return;
    const d = q.decimals ?? 2;
    const dir = q.change > 0 ? 'up' : q.change < 0 ? 'down' : 'flat';
    $('#mLive').dataset.dir = dir;
    $('#mPx').textContent = fmt(q.price, d);
    $('#mChg').textContent = q.change == null ? '--'
      : `${signed(q.change, d)} (${signed(q.change_pct, 2)}%)`;
    // 实时价格同步到最后一根 K 线
    if (K.bars.length && q.price != null) {
      const last = K.bars[K.bars.length - 1];
      last.c = q.price;
      if (q.high != null && q.high > last.h) last.h = q.high;
      if (q.price > last.h) last.h = q.price;
      if (q.low != null && q.low < last.l) last.l = q.low;
      if (q.price < last.l) last.l = q.price;
      K.ma5 = calcMA(K.bars, 5);
      K.ma10 = calcMA(K.bars, 10);
      K.ma20 = calcMA(K.bars, 20);
      drawKline();
    }
  }

  function openKline(sid) {
    const c = cards[sid] || etfRows[sid];
    if (!c) return;
    K.open = true;
    K.sid = sid;
    K.d = c.d;
    K.hoverIdx = -1;
    K.hoverY = null;
    $('#mCn').textContent = c.quote ? c.quote.name_cn : sid;
    $('#mEn').textContent = c.quote
      ? (c.quote.asset_type === 'etf' ? c.quote.name_en : `${c.quote.name_en} · ${sid}`)
      : sid;
    syncModalLive(c.quote);
    syncPeriodBtns();
    modal.hidden = false;
    loadKline();
  }

  function closeKline() {
    K.open = false;
    modal.hidden = true;
    K.drag = null;
    mStage.classList.remove('dragging');
  }

  async function loadKline() {
    const seq = ++K.reqSeq;
    K.bars = [];
    K.hoverIdx = -1;
    K.hoverY = null;
    mMsg.textContent = '加载K线数据中…';
    mMsg.hidden = false;
    mHud.innerHTML = '';
    mMeta.textContent = '加载中…';
    drawKline();
    try {
      const data = await getJSON(`/api/kline?symbol=${encodeURIComponent(K.sid)}&period=${K.period}`);
      if (seq !== K.reqSeq || !K.open) return;
      K.bars = Array.isArray(data.bars) ? data.bars : [];
      K.source = data.source;
      K.stale = Boolean(data.stale);
      if (!K.bars.length) {
        mMsg.textContent = data.error ? `暂无K线数据（${data.error}）` : '暂无K线数据';
        mMsg.hidden = false;
        mMeta.textContent = '加载失败';
        return;
      }
      K.ma5 = calcMA(K.bars, 5);
      K.ma10 = calcMA(K.bars, 10);
      K.ma20 = calcMA(K.bars, 20);
      K.count = Math.min(PERIOD_DEF[K.period] || 90, K.bars.length);
      K.endIdx = K.bars.length - 1;
      mMsg.hidden = true;
      const srcLabel = SRC_FULL[K.source] || K.source || '上游';
      const adjTag = data.adjusted ? ' · 前复权' : '';
      mMeta.textContent = `${srcLabel}${K.stale ? '（缓存）' : ''}${adjTag} · 共 ${K.bars.length} 根 · 更新 ${data.updated_at || '--'}`;
      drawKline();
    } catch (e) {
      if (seq !== K.reqSeq || !K.open) return;
      mMsg.textContent = '加载K线失败，请稍后重试';
      mMsg.hidden = false;
      mMeta.textContent = '请求失败';
    }
  }

  function renderHud(idx) {
    if (!K.bars.length) { mHud.innerHTML = ''; return; }
    const i = idx >= 0 && idx < K.bars.length ? idx : K.bars.length - 1;
    const b = K.bars[i];
    const prev = i > 0 ? K.bars[i - 1].c : b.o;
    const pct = prev ? (b.c - prev) / prev * 100 : 0;
    const cls = b.c > prev ? 'up' : b.c < prev ? 'down' : '';
    const d = K.d;
    const dateLabel = K.period === 'month' ? b.d.slice(0, 7) : b.d;
    const ma = (arr, name, c) => arr[i] == null ? ''
      : `<span class="item ${c}"><span>${name}</span><span>${fmt(arr[i], d)}</span></span>`;
    mHud.innerHTML =
      `<span class="item"><b>${dateLabel}</b></span>` +
      `<span class="item"><span class="lbl">开</span><span>${fmt(b.o, d)}</span></span>` +
      `<span class="item"><span class="lbl">高</span><span class="up">${fmt(b.h, d)}</span></span>` +
      `<span class="item"><span class="lbl">低</span><span class="down">${fmt(b.l, d)}</span></span>` +
      `<span class="item"><span class="lbl">收</span><span class="${cls}">${fmt(b.c, d)}</span></span>` +
      `<span class="item"><span class="lbl">幅</span><span class="${cls}">${signed(pct, 2)}%</span></span>` +
      ma(K.ma5, 'MA5', 'ma5') + ma(K.ma10, 'MA10', 'ma10') + ma(K.ma20, 'MA20', 'ma20');
  }

  const KPAD = { t: 14, r: 78, b: 26, l: 12 };

  function kRange() {
    const n = K.bars.length;
    const count = Math.min(Math.max(Math.round(K.count), 15), Math.max(n, 15));
    const end = Math.min(Math.max(Math.round(K.endIdx), Math.min(count - 1, n - 1)), n - 1);
    const start = Math.max(0, end - count + 1);
    return { start, end, vis: end - start + 1 };
  }

  function drawKline() {
    if (!K.open) return;
    const w = mStage.clientWidth, h = mStage.clientHeight;
    if (!w || !h) return;
    const dpr = window.devicePixelRatio || 1;
    if (kCanvas.width !== Math.round(w * dpr) || kCanvas.height !== Math.round(h * dpr)) {
      kCanvas.width = Math.round(w * dpr);
      kCanvas.height = Math.round(h * dpr);
    }
    const ctx = kCanvas.getContext('2d');
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);
    if (!K.bars.length) { renderHud(-1); return; }

    const { start, end, vis } = kRange();
    const cw = w - KPAD.l - KPAD.r;
    const ch = h - KPAD.t - KPAD.b;
    if (cw <= 10 || ch <= 10) return;

    let lo = Infinity, hi = -Infinity;
    for (let i = start; i <= end; i++) {
      const b = K.bars[i];
      if (b.l < lo) lo = b.l;
      if (b.h > hi) hi = b.h;
      for (const arr of [K.ma5, K.ma10, K.ma20]) {
        const v = arr[i];
        if (v != null) { if (v < lo) lo = v; if (v > hi) hi = v; }
      }
    }
    const span = (hi - lo) || hi * 0.01 || 1;
    lo -= span * 0.07;
    hi += span * 0.07;

    const step = cw / vis;
    const xOf = (i) => KPAD.l + (i - start + 0.5) * step;
    const yOf = (p) => KPAD.t + (hi - p) / (hi - lo) * ch;
    const pOf = (y) => hi - (y - KPAD.t) / ch * (hi - lo);

    ctx.font = '12px -apple-system, "Segoe UI", "Microsoft YaHei", sans-serif';

    // 水平网格与右侧价格刻度
    const lastBar = K.bars[K.bars.length - 1];
    const lyLast = lastBar ? Math.min(Math.max(yOf(lastBar.c), KPAD.t), KPAD.t + ch) : -999;
    const ticks = 5;
    ctx.lineWidth = 1;
    ctx.textBaseline = 'middle';
    ctx.textAlign = 'left';
    for (let t = 0; t <= ticks; t++) {
      const y = Math.round(KPAD.t + (ch * t) / ticks) + 0.5;
      const p = hi - ((hi - lo) * t) / ticks;
      ctx.strokeStyle = '#232c38';
      ctx.setLineDash([3, 4]);
      ctx.beginPath(); ctx.moveTo(KPAD.l, y); ctx.lineTo(w - KPAD.r, y); ctx.stroke();
      if (Math.abs(y - lyLast) >= 16) {
        ctx.fillStyle = '#8b97a6';
        ctx.fillText(fmt(p, K.d), w - KPAD.r + 8, y);
      }
    }
    ctx.setLineDash([]);

    // 右侧与底部坐标轴分割线
    ctx.strokeStyle = '#232c38';
    ctx.beginPath();
    ctx.moveTo(w - KPAD.r + 0.5, KPAD.t); ctx.lineTo(w - KPAD.r + 0.5, KPAD.t + ch);
    ctx.moveTo(KPAD.l, KPAD.t + ch + 0.5); ctx.lineTo(w - KPAD.r, KPAD.t + ch + 0.5);
    ctx.stroke();

    // 底部日期刻度
    const maxLabels = Math.max(2, Math.floor(cw / 105));
    const stride = Math.max(1, Math.ceil(vis / maxLabels));
    ctx.fillStyle = '#8b97a6';
    ctx.textAlign = 'center';
    ctx.textBaseline = 'top';
    for (let i = start; i <= end; i += stride) {
      const x = xOf(i);
      const lbl = K.period === 'month' ? K.bars[i].d.slice(0, 7) : K.bars[i].d.slice(2);
      ctx.fillText(lbl, Math.min(Math.max(x, KPAD.l + 30), w - KPAD.r - 30), KPAD.t + ch + 7);
    }

    // K 线蜡烛（红涨绿跌）
    const bw = Math.max(1.5, Math.min(14, step * 0.68));
    for (let i = start; i <= end; i++) {
      const b = K.bars[i];
      const cx = Math.round(xOf(i)) + 0.5;
      const yo = yOf(b.o), yc = yOf(b.c), yh = yOf(b.h), yl = yOf(b.l);
      const up = b.c >= b.o;
      const col = up ? '#f0565c' : '#22b07d';
      ctx.strokeStyle = col;
      ctx.fillStyle = col;
      ctx.lineWidth = 1;
      ctx.beginPath(); ctx.moveTo(cx, yh); ctx.lineTo(cx, yl); ctx.stroke();
      const top = Math.min(yo, yc);
      const bh = Math.max(1.5, Math.abs(yc - yo));
      ctx.fillRect(cx - bw / 2, top, bw, bh);
    }

    // 均线 MA5 / MA10 / MA20
    const drawMA = (arr, color) => {
      ctx.strokeStyle = color;
      ctx.lineWidth = 1.25;
      ctx.beginPath();
      let started = false;
      for (let i = start; i <= end; i++) {
        const v = arr[i];
        if (v == null) { started = false; continue; }
        const x = xOf(i), y = yOf(v);
        if (!started) { ctx.moveTo(x, y); started = true; } else ctx.lineTo(x, y);
      }
      ctx.stroke();
    };
    drawMA(K.ma5, '#e6b450');
    drawMA(K.ma10, '#4cb5d3');
    drawMA(K.ma20, '#a08cff');

    // 最新价参考线与右侧标签
    if (lastBar) {
      const ly = lyLast;
      const col = lastBar.c >= lastBar.o ? '#f0565c' : '#22b07d';
      ctx.strokeStyle = col;
      ctx.globalAlpha = 0.55;
      ctx.setLineDash([4, 4]);
      ctx.beginPath(); ctx.moveTo(KPAD.l, ly); ctx.lineTo(w - KPAD.r, ly); ctx.stroke();
      ctx.setLineDash([]);
      ctx.globalAlpha = 1;
      ctx.fillStyle = col;
      ctx.fillRect(w - KPAD.r + 2, ly - 9, KPAD.r - 4, 18);
      ctx.fillStyle = '#0d1117';
      ctx.textAlign = 'left';
      ctx.textBaseline = 'middle';
      ctx.fillText(fmt(lastBar.c, K.d), w - KPAD.r + 7, ly + 0.5);
    }

    // 十字光标
    if (K.hoverIdx >= start && K.hoverIdx <= end) {
      const hx = Math.round(xOf(K.hoverIdx)) + 0.5;
      const hy = K.hoverY != null
        ? Math.min(Math.max(Math.round(K.hoverY) + 0.5, KPAD.t), KPAD.t + ch)
        : Math.round(yOf(K.bars[K.hoverIdx].c)) + 0.5;
      ctx.strokeStyle = 'rgba(139, 151, 166, 0.65)';
      ctx.lineWidth = 1;
      ctx.setLineDash([3, 3]);
      ctx.beginPath();
      ctx.moveTo(hx, KPAD.t); ctx.lineTo(hx, KPAD.t + ch);
      ctx.moveTo(KPAD.l, hy); ctx.lineTo(w - KPAD.r, hy);
      ctx.stroke();
      ctx.setLineDash([]);

      // 右侧光标价格标签
      const hp = pOf(hy);
      ctx.fillStyle = '#2b3646';
      ctx.fillRect(w - KPAD.r + 2, hy - 9, KPAD.r - 4, 18);
      ctx.fillStyle = '#e6ebf1';
      ctx.textAlign = 'left';
      ctx.textBaseline = 'middle';
      ctx.fillText(fmt(hp, K.d), w - KPAD.r + 7, hy + 0.5);

      // 底部光标日期标签
      const dTxt = K.period === 'month' ? K.bars[K.hoverIdx].d.slice(0, 7) : K.bars[K.hoverIdx].d;
      const tw = ctx.measureText(dTxt).width + 14;
      const bx = Math.min(Math.max(hx - tw / 2, KPAD.l), w - KPAD.r - tw);
      ctx.fillStyle = '#2b3646';
      ctx.fillRect(bx, KPAD.t + ch + 3, tw, 19);
      ctx.fillStyle = '#e6ebf1';
      ctx.textAlign = 'center';
      ctx.textBaseline = 'middle';
      ctx.fillText(dTxt, bx + tw / 2, KPAD.t + ch + 12.5);
    }

    renderHud(K.hoverIdx);
  }

  // K线交互：切换周期 / 悬停 / 拖拽平移 / 滚轮缩放 / 键盘关闭
  $('#kPeriodSeg').addEventListener('click', (e) => {
    const b = e.target.closest('button');
    if (!b || b.dataset.p === K.period) return;
    K.period = b.dataset.p;
    syncPeriodBtns();
    loadKline();
  });
  $('#mClose').addEventListener('click', closeKline);
  modal.addEventListener('click', (e) => { if (e.target === modal) closeKline(); });
  document.addEventListener('keydown', (e) => {
    if (!K.open) return;
    if (e.key === 'Escape') closeKline();
    else if (e.key === '1' || e.key === '2' || e.key === '3') {
      const p = { '1': 'day', '2': 'week', '3': 'month' }[e.key];
      if (p !== K.period) { K.period = p; syncPeriodBtns(); loadKline(); }
    }
  });

  mStage.addEventListener('pointerdown', (e) => {
    if (!K.bars.length) return;
    mStage.setPointerCapture(e.pointerId);
    K.drag = { x: e.clientX, endIdx: K.endIdx };
    mStage.classList.add('dragging');
  });
  mStage.addEventListener('pointermove', (e) => {
    if (!K.bars.length) return;
    const rect = mStage.getBoundingClientRect();
    const x = e.clientX - rect.left, y = e.clientY - rect.top;
    const cw = rect.width - KPAD.l - KPAD.r;
    if (K.drag) {
      const { vis } = kRange();
      const dx = e.clientX - K.drag.x;
      const shift = Math.round(dx / Math.max(cw / vis, 1));
      const minEnd = Math.min(vis - 1, K.bars.length - 1);
      K.endIdx = Math.min(Math.max(K.drag.endIdx - shift, minEnd), K.bars.length - 1);
      K.hoverIdx = -1;
      drawKline();
      return;
    }
    if (x >= KPAD.l && x <= rect.width - KPAD.r && y >= KPAD.t && y <= rect.height - KPAD.b) {
      const { start, end, vis } = kRange();
      const idx = start + Math.floor(((x - KPAD.l) / cw) * vis);
      K.hoverIdx = Math.min(Math.max(idx, start), end);
      K.hoverY = y;
    } else {
      K.hoverIdx = -1;
      K.hoverY = null;
    }
    drawKline();
  });
  const endDrag = () => { K.drag = null; mStage.classList.remove('dragging'); };
  mStage.addEventListener('pointerup', endDrag);
  mStage.addEventListener('pointercancel', endDrag);
  mStage.addEventListener('pointerleave', () => {
    if (!K.drag) { K.hoverIdx = -1; K.hoverY = null; drawKline(); }
  });
  mStage.addEventListener('wheel', (e) => {
    if (!K.bars.length) return;
    e.preventDefault();
    const factor = e.deltaY > 0 ? 1.18 : 0.85;
    K.count = Math.min(Math.max(Math.round(K.count * factor), 20), Math.min(240, K.bars.length));
    drawKline();
  }, { passive: false });
  mStage.addEventListener('dblclick', () => {
    if (!K.bars.length) return;
    K.count = Math.min(PERIOD_DEF[K.period] || 90, K.bars.length);
    K.endIdx = K.bars.length - 1;
    drawKline();
  });

  new ResizeObserver(() => {
    if (K.open) requestAnimationFrame(drawKline);
  }).observe(mStage);

  let raf = 0;
  new ResizeObserver(() => {
    cancelAnimationFrame(raf);
    raf = requestAnimationFrame(() => {
      if (activePage === 'futures') Object.values(cards).forEach(drawChart);
      else Object.values(etfRows).forEach(drawMiniChart);
    });
  }).observe(document.body);

  // ---------------------------------------------------------------- 数据拉取（只访问本地接口）
  async function getJSON(url, opts = {}) {
    const ctrl = new AbortController();
    const to = setTimeout(() => ctrl.abort(), 8000);
    try {
      const r = await fetch(url, { cache: 'no-store', signal: ctrl.signal, ...opts });
      if (!r.ok) throw new Error('HTTP ' + r.status);
      return await r.json();
    } finally { clearTimeout(to); }
  }

  let timer = 0;
  async function poll(manual = false) {
    clearTimeout(timer);
    const page = activePage;
    try {
      const url = manual
        ? `/api/refresh?interval=${interval}&cid=${cid}&scope=${page}`
        : (page === 'etf' ? `/api/etfs?interval=${interval}&cid=${cid}` : `/api/quotes?interval=${interval}&cid=${cid}`);
      const data = await getJSON(url, manual ? { method: 'POST' } : {});
      serverTs = data.server_ts || Date.now();
      pageState[page].overall = data.overall || 'error';
      pageState[page].serverTs = serverTs;
      pageState[page].loaded = true;
      if (page === activePage) syncPageHeader();
      if (page === 'etf') {
        renderBenchmarks(data.benchmarks || {});
        (data.quotes || []).forEach(updateEtfRow);
        sortAllEtfs();
      } else {
        (data.quotes || []).forEach(updateCard);
      }
    } catch (e) {
      pageState[page].overall = 'offline';
      if (page === activePage) syncPageHeader();
    } finally {
      timer = setTimeout(poll, interval * 1000);
    }
  }

  async function loadHistory(page = activePage) {
    try {
      const data = await getJSON(`/api/history?scope=${page}`);
      pageState[page].histLoaded = true;
      for (const [id, h] of Object.entries(data.history || {})) {
        if (!h || !Array.isArray(h.points)) continue;
        if (cards[id]) {
          cards[id].hist = h;
          if (cards[id].prev == null) cards[id].prev = h.prev_close;
          if (!grid.hidden) drawChart(cards[id]);
        } else if (etfRows[id]) {
          etfRows[id].hist = h;
          if (etfRows[id].prev == null) etfRows[id].prev = h.prev_close;
          if (!etfView.hidden) drawMiniChart(etfRows[id]);
        } else {
          pendingHist[id] = h;
        }
      }
    } catch (e) { /* 下次重试 */ }
  }

  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) { poll(); loadHistory(activePage); }
  });

  syncSortHeaders();
  setPage(activePage, false);
  setInterval(() => loadHistory(activePage), HIST_EVERY);
})();
