// ============================================================
// Index Trading: trade desk (take, manage and exit Nifty / Sensex option positions)
// Talks to /api/index-options. Loaded after app.js (uses API_BASE, _authUser, switchTab).
// ============================================================

const IO_API = `${API_BASE}/api/index-options`;
const _io = {
    tab: 'desk', side: 'CE', quote: null, strike: null, status: null, positions: null, settings: null,
    timers: [], lastAlert: null, editing: {}, openEvents: {}, lockScroll: {},
    live: { es: null, px: {}, stream: false, retryAt: 0, reload: null },
    sound: localStorage.getItem('io-sound') !== 'off',
};

// ── helpers ──────────────────────────────────────────────────────────────

function ioEsc(s) {
    return String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}
function ioRs(x, d = 0) {
    if (x === null || x === undefined || x === '' || Number.isNaN(Number(x))) return '—';
    const n = Number(x);
    return (n < 0 ? '−₹' : '₹') + Math.abs(n).toLocaleString('en-IN', { minimumFractionDigits: d, maximumFractionDigits: d });
}
function ioN(x, d = 0) {
    if (x === null || x === undefined || x === '' || Number.isNaN(Number(x))) return '—';
    return Number(x).toLocaleString('en-IN', { minimumFractionDigits: d, maximumFractionDigits: d });
}
function ioSigned(x) { return (Number(x) > 0 ? '+' : '') + ioRs(x); }
function ioPnlColor(x) { return (x || 0) > 0 ? '#22c55e' : (x || 0) < 0 ? '#ef4444' : 'var(--text-muted)'; }
function ioVal(id) { const el = document.getElementById(id); const v = el ? String(el.value).trim() : ''; return v === '' ? null : Number(v); }
function ioSet(id, v) { const el = document.getElementById(id); if (el) el.value = (v === null || v === undefined) ? '' : v; }
function ioTime(iso) { return iso ? String(iso).slice(11, 19) : ''; }
// Dhan's names: INTRADAY = Intraday, MARGIN = Normal (NRML, carries overnight)
function ioProduct(p) { return p === 'INTRADAY' ? 'Intraday' : 'Normal (NRML)'; }

async function ioFetch(path, opts = {}) {
    const resp = await fetch(`${IO_API}${path}`, {
        headers: { 'Content-Type': 'application/json' }, ...opts,
        body: opts.body ? JSON.stringify(opts.body) : undefined,
    });
    let data = null;
    try { data = await resp.json(); } catch (_) { data = null; }
    if (!resp.ok) throw new Error((data && (data.detail || data.message)) || `HTTP ${resp.status}`);
    return data;
}

function ioPills(groupId, value) {
    document.querySelectorAll(`#${groupId} .filter-pill`).forEach(b => b.classList.toggle('active', b.dataset.value === value));
}
function ioChip(text, kind = '') { return `<span class="io-chip ${kind}">${text}</span>`; }

// ── lifecycle ────────────────────────────────────────────────────────────

function ioInit() {
    ioLeave();
    ioRenderSoundBtn();
    ioLoadSettings(false);
    ioLoadStatus();
    ioLoadPositions();
    ioLoadQuote(true);
    ioLoadActivity();
    ioLiveStart();
    let tick = 0;
    _io.timers.push(setInterval(() => {
        if (document.hidden) return;
        tick += 1;
        const busy = (_io.positions?.open || []).length > 0;
        if (busy || tick % 5 === 0) ioLoadPositions();
        if (tick % 5 === 0) ioLoadStatus();
        if (tick % 3 === 0) ioLoadActivity();
    }, 2000));
    _io.timers.push(setInterval(() => { if (!document.hidden && _io.tab === 'desk') ioLoadQuote(); }, 30000));
    _io.timers.push(setInterval(() => { ioLiveAges(); if (!_io.live.es && !document.hidden) ioLiveStart(); }, 1000));
    ioShow(_io.tab);
}

function ioLeave() {
    _io.timers.forEach(clearInterval);
    _io.timers = [];
    ioLiveStop();
}

function ioShow(tab) {
    _io.tab = tab;
    ioPills('io-tabs', tab);
    document.querySelectorAll('#content-index .io-panel').forEach(p => p.classList.add('hidden'));
    document.getElementById(`io-panel-${tab}`)?.classList.remove('hidden');
    if (tab === 'journal') ioLoadJournal();
    if (tab === 'settings') ioLoadSettings(true);
}

// ── status bar ───────────────────────────────────────────────────────────

async function ioLoadStatus() {
    try {
        const st = await ioFetch('/status');
        _io.status = st;
        ioRenderStatus(st);
        ioApplyLive();
    } catch (e) {
        document.getElementById('io-bar').innerHTML = `<div class="io-metric"><span>Status</span><b style="color:#ef4444">${ioEsc(e.message)}</b></div>`;
    }
}

function ioRenderStatus(st) {
    const chip = document.getElementById('io-ctl-chip');
    const on = !!st.enabled;
    chip.textContent = !on ? 'Controller off' : st.locked ? 'Locked for today' : (st.loop === 'running' ? 'Controller on' : `On · ${st.loop || 'starting'}`);
    chip.style.color = !on ? '#94a3b8' : st.locked ? '#ef4444' : '#22c55e';
    chip.style.cursor = 'pointer';
    chip.title = on ? 'Click to turn the controller off' : 'Click to turn the controller on';
    chip.onclick = () => ioSetController(!on);
    const fs = st.streams || {};
    const dot = ok => `<span style="color:${ok ? '#22c55e' : '#f59e0b'}">●</span>`;
    document.getElementById('io-streams').innerHTML = on
        ? `${dot(fs.market_feed?.connected)} prices ${fs.market_feed?.connected ? 'live' : 'polling'} · ${dot(fs.order_feed?.connected)} orders ${fs.order_feed?.connected ? 'live' : 'polling'}`
        : '';
    const lim = Number(st.daily_max_loss || 0);
    const pnl = st.day_pnl;
    const used = lim && pnl !== null && pnl !== undefined ? Math.min(100, Math.max(0, -Number(pnl) / lim * 100)) : 0;
    const idx = st.indices || {};
    const funds = st.funds || {};
    document.getElementById('io-bar').innerHTML = `
        ${Object.entries(idx).map(([k, v]) => `<div class="io-metric"><span>${k === 'NIFTY' ? 'Nifty 50' : 'Sensex'}</span><b class="io-live-idx" data-k="${ioEsc((st.index_keys || {})[k] || '')}">${ioN(v, 2)}</b></div>`).join('')}
        <div class="io-metric"><span>Day P&amp;L (index options)</span><b id="io-day-pnl" style="color:${ioPnlColor(pnl)}">${pnl === null || pnl === undefined ? '—' : ioSigned(pnl)}</b>
            <div class="io-meter"><div style="width:${used}%;background:${used > 75 ? '#ef4444' : '#f59e0b'}"></div></div>
            <small>daily limit −${ioRs(lim)}${st.locked ? ' · reached' : ''}</small></div>
        <div class="io-metric"><span>Free margin</span><b>${ioRs(funds.available)}</b></div>
        <div class="io-metric"><span>Last check</span><b>${ioEsc(ioTime(st.last_tick) || '—')}</b><small>${ioEsc(st.price_source ? 'prices: ' + st.price_source : '')}</small></div>`;
}

// ── live push (prices, events, alerts as they happen; the 2-second refresh stays as backup) ──

const IO_LIVE_FRESH_MS = 5000;

function ioLiveStart() {
    const L = _io.live;
    if (L.es || document.hidden || !window.EventSource || Date.now() < L.retryAt) return;
    if (document.getElementById('content-index')?.classList.contains('hidden')) return;
    let es;
    try { es = new EventSource(`${IO_API}/live`); } catch (_) { L.retryAt = Date.now() + 30000; return; }
    L.es = es;
    es.onmessage = ev => {
        let m;
        try { m = JSON.parse(ev.data); } catch (_) { return; }
        L.stream = !!m.stream;
        const now = Date.now();
        Object.entries(m.prices || {}).forEach(([k, v]) => { L.px[k] = [Number(v), now]; });
        const evs = m.events || [];
        if (evs.some(e => e.kind === 'alert')) ioPollAlerts();          // toasts (deduplicated by id)
        if (evs.some(e => e.kind === 'event')) {                       // a position changed: refresh the cards
            clearTimeout(L.reload);
            L.reload = setTimeout(() => { ioLoadPositions(); ioLoadActivity(); }, 300);
        }
        ioApplyLive();
    };
    es.onerror = () => {
        // a normal end of connection reconnects by itself; a refused one (busy, logged out) is closed:
        // fall back to the 2-second refresh and try again in 30 s
        if (es.readyState === EventSource.CLOSED) { ioLiveStop(); L.retryAt = Date.now() + 30000; }
    };
}

function ioLiveStop() {
    const L = _io.live;
    if (L.es) { try { L.es.close(); } catch (_) { } }
    L.es = null;
}

function ioLivePx(k) {
    const hit = k && _io.live.px[k];
    return hit && Date.now() - hit[1] <= IO_LIVE_FRESH_MS ? hit[0] : null;
}

function ioApplyLive() {
    document.querySelectorAll('.io-live-ltp').forEach(el => {
        const px = ioLivePx(el.dataset.k);
        if (px !== null) el.textContent = ioRs(px, 2);
    });
    document.querySelectorAll('.io-live-idx').forEach(el => {
        const px = ioLivePx(el.dataset.k);
        if (px !== null) el.textContent = ioN(px, 2);
    });
    document.querySelectorAll('.io-live-pnl').forEach(el => {
        const px = ioLivePx(el.dataset.k);
        if (px === null) return;
        const pnl = (px - Number(el.dataset.avg)) * Number(el.dataset.qty);
        el.textContent = ioSigned(pnl);
        if (!el.dataset.plain) el.style.color = ioPnlColor(pnl);
    });
    // day P&L = realized today (from Dhan) + open P&L at the newest prices
    const day = document.getElementById('io-day-pnl');
    const realized = _io.status?.day_realized;
    const open = _io.positions?.open || [];
    if (day && realized !== undefined && realized !== null && open.length) {
        let total = Number(realized), live = false;
        open.forEach(t => {
            const px = ioLivePx(t.live_key);
            const ltp = px !== null ? px : t.ltp;
            if (px !== null) live = true;
            if (ltp) total += (ltp - t.avg) * t.qty;
        });
        if (live) { day.textContent = ioSigned(total); day.style.color = ioPnlColor(total); }
    }
    ioLiveAges();
}

function ioLiveAges() {
    document.querySelectorAll('.io-age').forEach(el => {
        const hit = _io.live.px[el.dataset.k];
        const age = hit ? (Date.now() - hit[1]) / 1000 : null;
        let txt = 'polling', color = '#94a3b8', tip = 'Live prices are not arriving; the card refreshes every 2 s.';
        if (age !== null && age < 2) { txt = 'live'; color = '#22c55e'; tip = 'Price updates as Dhan sends it.'; }
        else if (age !== null && age <= IO_LIVE_FRESH_MS / 1000) { txt = `${Math.round(age)} s old`; color = '#f59e0b'; tip = 'No new price for a few seconds (quiet market or a slow stream).'; }
        else if (_io.live.es && _io.live.stream) { txt = 'quiet'; tip = 'The live stream is up but this option has not traded for a few seconds.'; }
        el.textContent = txt;
        el.style.color = color;
        el.title = tip;
    });
}

document.addEventListener('visibilitychange', () => {
    if (document.hidden) ioLiveStop();
    else if (_io.timers.length) ioLiveStart();
});

// ── positions ────────────────────────────────────────────────────────────

async function ioLoadPositions() {
    try {
        const res = await ioFetch('/positions');
        _io.positions = res;
        // don't wipe a rules form you are typing in: refresh the rest once it is closed
        const typing = document.activeElement?.classList?.contains('io-lock-custom');
        if (typing || Object.values(_io.editing).some(Boolean)) { ioRenderOff(res); return; }
        ioRenderPositions(res);
    } catch (e) {
        document.getElementById('io-positions').innerHTML = `<div class="glass-card-sm p-4 text-2xs" style="color:#ef4444">${ioEsc(e.message)}</div>`;
    }
}

function ioRenderOff(res) {
    const box = document.getElementById('io-off');
    const enabled = res.status?.enabled;
    if (enabled) { box.classList.add('hidden'); return; }
    box.classList.remove('hidden');
    const un = res.unmanaged || [];
    box.innerHTML = `<b>The trade controller is off.</b> Nothing is picked up, changed or sold.
        <button class="btn-primary px-3 py-0.5 rounded text-2xs ml-2" onclick="ioSetController(true)">Turn on</button>
        ${un.length ? `<div class="mt-1">These Dhan positions will be picked up at once with the default rules:
            ${un.map(p => `<span class="io-chip">${ioEsc(p.label)} · ${p.qty} qty · avg ${ioRs(p.avg, 2)} · ${ioEsc(p.product)} · P&amp;L ${ioSigned(p.pnl)}</span>`).join(' ')}
            <div style="color:#f59e0b">Check the default loss stop and profit lock against these before switching on: a position already in profit gets its lock straight away.</div></div>` : ''}`;
}

function ioRenderPositions(res) {
    ioRenderOff(res);
    const open = res.open || [];
    document.getElementById('io-open-count').textContent = open.length || '';
    const wrap = document.getElementById('io-positions');
    if (!open.length) {
        wrap.innerHTML = `<div class="glass-card-sm p-6 text-center text-2xs" style="color:var(--text-muted)">
            No managed positions. Buy from the ticket, or buy a Nifty / Sensex option in the Dhan app: it is picked up within seconds.</div>`;
    } else {
        wrap.innerHTML = open.map(ioPositionCard).join('');
        ioRestoreLockRows();
        ioApplyLive();
    }
    const closed = res.closed_today || [];
    document.getElementById('io-closed-today').innerHTML = closed.length ? `
        <div class="glass-card-sm p-2 text-2xs"><div class="font-semibold mb-1" style="color:var(--text-muted)">Closed today</div>
        <table class="io-table"><tr><th>Position</th><th>Qty</th><th>Avg</th><th>Exit</th><th>P&amp;L</th><th>Reason</th><th>At</th></tr>
        ${closed.map(t => `<tr><td>${ioEsc(t.label)}</td><td>${ioN(t.qty || 0)}</td><td>${ioRs(t.avg, 2)}</td>
            <td>${ioRs(t.exit_price, 2)}</td><td style="color:${ioPnlColor(t.realized)}">${ioSigned(t.realized)}</td>
            <td>${ioEsc(t.exit_reason || '')}</td><td>${ioEsc(ioTime(t.exit_at))}</td></tr>`).join('')}</table></div>` : '';
}

function ioPositionCard(t) {
    const r = t.rules || {};
    const b = t.backup || {};
    const pnl = t.pnl_open;
    const startNow = t.expiry_lock_active ? r.expiry_trail_start : r.trail_start;
    const lockTxt = t.lock === null || t.lock === undefined ? `from ${ioRs(startNow)} profit` : (t.lock > 0 ? `locked ${ioRs(t.lock)}` : 'at cost');
    const stopPx = t.loss_limit && t.qty ? t.avg - t.loss_limit / t.qty : null;
    const lvl = r.level_on && r.level ? `${t.index} 15-min close ${t.side === 'PE' ? 'above' : 'below'} ${ioN(r.level)}` : 'Level stop off';
    const bp = b.premium || {}, bl = b.level || {};
    const editing = _io.editing[t.id];
    const showEv = _io.openEvents[t.id];
    return `<div class="glass-card-sm p-3 io-pos ${t.managed ? '' : 'io-dim'}" id="io-pos-${t.id}">
        <div class="flex items-baseline justify-between gap-2 flex-wrap">
            <div><b style="color:var(--text-heading)">${ioEsc(t.label)}</b>
                <span style="color:var(--text-muted)"> · ${ioEsc(t.expiry || '')} · ${t.qty} qty (${ioN(t.lots, t.lots % 1 ? 2 : 0)} lot${t.lots === 1 ? '' : 's'}) · ${ioProduct(t.product)} · from ${t.source === 'DESK' ? 'desk' : 'Dhan app'}</span>
                ${t.managed ? '' : ioChip('paused', 'warn')} ${t.exiting ? ioChip('exiting…', 'warn') : ''}</div>
            <span><span class="io-age" data-k="${ioEsc(t.live_key)}"></span>
            <b class="io-live-pnl" data-k="${ioEsc(t.live_key)}" data-avg="${t.avg}" data-qty="${t.qty}" style="color:${ioPnlColor(pnl)};font-size:0.85rem">${pnl === null ? '—' : ioSigned(pnl)}</b></span>
        </div>
        <div class="text-2xs mt-0.5" style="color:var(--text-muted)">Avg ${ioRs(t.avg, 2)} → LTP <span class="io-live-ltp" data-k="${ioEsc(t.live_key)}">${ioRs(t.ltp, 2)}</span> · ${ioEsc(t.index)} <span class="io-live-idx" data-k="${ioEsc(t.index_key)}">${ioN(t.index_price, 2)}</span> · peak profit ${ioRs(t.peak_profit)}${t.realized ? ` · booked ${ioSigned(t.realized)}` : ''}</div>
        <div class="flex gap-1 flex-wrap mt-1.5">
            ${ioChip(`Loss stop ${ioRs(t.loss_limit)}${stopPx ? ` (≈ ₹${ioN(stopPx, 2)})` : ''}`, 'danger')}
            ${ioChip(`Profit lock ${lockTxt}`, t.lock !== null && t.lock !== undefined ? 'good' : '')}
            ${t.expiry_lock_active ? ioChip(`Expiry day: lock from ${ioRs(r.expiry_trail_start)}, ${ioRs(r.expiry_trail_step)} steps`, 'warn') : ''}
            ${ioChip(ioEsc(lvl), r.level_on && r.level ? '' : 'muted')}
            ${ioChip(`Dhan stop ${bp.id ? '✓ ₹' + ioN(bp.trigger, 2) : (r.backup_premium ? '✗' : 'off')}`, bp.id ? '' : (r.backup_premium ? 'warn' : 'muted'))}
            ${ioChip(`Dhan level ${bl.id ? '✓ ' + ioN(bl.level) : (r.backup_level && r.level_on && r.level ? '✗' : 'off')}`, bl.id ? '' : (r.backup_level && r.level_on && r.level ? 'warn' : 'muted'))}
        </div>
        ${t.managed ? ioLockRow(t) : ''}
        ${r.level_reason ? `<div class="io-reasons">Level: ${ioEsc(r.level_reason)}</div>` : ''}
        ${(t.warnings || []).map(w => `<div class="io-warn">⚠ ${ioEsc(w)}</div>`).join('')}
        <div class="flex gap-1.5 flex-wrap mt-2">
            <button class="btn-secondary px-2 py-0.5 rounded text-2xs" onclick="ioEdit(${t.id})">${editing ? 'Close rules' : 'Edit rules'}</button>
            <button class="btn-secondary px-2 py-0.5 rounded text-2xs" onclick="ioAct(${t.id}, 'level', 'Recalculate the automatic level?')">Auto level</button>
            <button class="btn-secondary px-2 py-0.5 rounded text-2xs" onclick="ioAct(${t.id}, 'cost')">Stop to cost</button>
            <button class="btn-secondary px-2 py-0.5 rounded text-2xs" onclick="ioAct(${t.id}, 'half', 'Sell half of ${ioEsc(t.label)} now?')" ${t.lots >= 2 ? '' : 'disabled'}>Book half</button>
            <button class="btn-secondary px-2 py-0.5 rounded text-2xs" onclick="ioAct(${t.id}, '${t.managed ? 'pause' : 'resume'}', '${t.managed ? 'Pause: stop applying rules and remove the Dhan backups for this position?' : ''}')">${t.managed ? 'Pause' : 'Resume'}</button>
            <button class="io-btn-danger px-2 py-0.5 rounded text-2xs" onclick="ioAct(${t.id}, 'exit', 'Exit ${ioEsc(t.label)} (${t.qty} qty) now?')">Exit</button>
            <button class="btn-secondary px-2 py-0.5 rounded text-2xs ml-auto" onclick="ioToggleEvents(${t.id})">${showEv ? 'Hide log' : 'Log'}</button>
        </div>
        ${editing ? ioRulesForm(t) : ''}
        ${showEv ? `<div class="io-events mt-2">${(t.events || []).slice().reverse().map(e => `<div><span>${ioEsc(ioTime(e.at))}</span> ${ioEsc(ioEventText(e))}</div>`).join('')}</div>` : ''}
    </div>`;
}

// ── lock tiles: -20K … -1K (loss stop) | +1K … +20K (profit lock), plus a custom amount ──
const IO_LOCK_STEPS = Array.from({ length: 20 }, (_, i) => (i + 1) * 1000);

function ioLockRow(t) {
    const pnl = Number(t.pnl_open ?? 0);
    const lossNow = t.loss_limit;
    const tile = amt => {
        const profit = amt > 0;
        const active = profit ? Number(t.lock) === amt : Number(lossNow) === -amt;
        const blocked = profit ? pnl <= amt : pnl <= amt;              // would exit immediately
        const label = `${profit ? '+' : '−'}${Math.abs(amt) / 1000}K`;
        const title = profit ? `Exit if open profit falls back to ₹${ioN(amt)}` : `Exit if open loss reaches ₹${ioN(-amt)}`;
        return `<button class="io-lock ${profit ? 'up' : 'down'} ${active ? 'on' : ''}" ${blocked ? 'disabled' : ''}
            title="${blocked ? 'Would exit now at the current P&L' : title}" onclick="ioLock(${t.id}, ${amt})">${label}</button>`;
    };
    return `<div class="io-lockbar">
        <div class="io-lockrow" id="io-lockrow-${t.id}" onscroll="_io.lockScroll[${t.id}] = this.scrollLeft">
            ${IO_LOCK_STEPS.slice().reverse().map(a => tile(-a)).join('')}
            <span class="io-lock-zero io-live-pnl" data-k="${ioEsc(t.live_key)}" data-avg="${t.avg}" data-qty="${t.qty}" data-plain="1" title="Open P&L now">${ioSigned(pnl)}</span>
            ${IO_LOCK_STEPS.map(a => tile(a)).join('')}
        </div>
        <input class="io-lock-custom themed-input rounded px-2 py-1 text-2xs" id="io-lock-custom-${t.id}" type="number" step="100"
            placeholder="₹ e.g. 2500 or -1500" onkeydown="if (event.key === 'Enter') ioLockCustom(${t.id})">
        <button class="btn-secondary px-2 py-0.5 rounded text-2xs" onclick="ioLockCustom(${t.id})">Lock</button>
    </div>`;
}

function ioRestoreLockRows() {
    document.querySelectorAll('.io-lockrow').forEach(row => {
        const id = Number(row.id.replace('io-lockrow-', ''));
        if (_io.lockScroll[id] !== undefined) { row.scrollLeft = _io.lockScroll[id]; return; }
        const zero = row.querySelector('.io-lock-zero');
        if (zero) row.scrollLeft = zero.offsetLeft - row.offsetLeft - (row.clientWidth - zero.offsetWidth) / 2;
    });
}

async function ioLock(id, amount) {
    try {
        await ioFetch(`/positions/${id}/lock`, { method: 'POST', body: { amount } });
    } catch (e) { alert(`Not locked: ${e.message}`); }
    ioLoadPositions();
}

function ioLockCustom(id) {
    const el = document.getElementById(`io-lock-custom-${id}`);
    const v = Number(el?.value);
    if (!v) { alert('Enter an amount: positive locks profit, negative sets the loss stop'); return; }
    el.value = '';
    el.blur();
    ioLock(id, v);
}

function ioEventText(e) {
    const m = {
        picked_up: () => `picked up ${e.qty} qty at ₹${e.avg} (${e.source === 'DESK' ? 'desk' : 'Dhan app'})`,
        added: () => `lots added: avg ₹${e.old_avg} → ₹${e.avg}, ${e.qty} qty, loss stop ${ioRs(e.loss_limit)}`,
        reduced: () => `reduced to ${e.qty} qty outside the controller`,
        backup_stop: () => `Dhan stop placed at ₹${e.trigger} for ${e.qty}`,
        backup_level: () => `Dhan level order at ${e.level} for ${e.qty}`,
        backup_failed: () => `Dhan backup problem: ${e.detail}`,
        lock_raised: () => e.why ? `stop moved to cost` : `profit lock raised to ${ioRs(e.lock)}`,
        sold: () => `sold ${e.qty} at ₹${e.price} (${e.reason})`,
        closed: () => `closed: ${e.reason} · ${ioSigned(e.pnl)}`,
        exit_failed: () => `exit not done (${e.reason}): ${e.detail}`,
        rules_changed: () => `rules changed: ${Object.entries(e).filter(([k]) => !['at', 'event', 'trade_id'].includes(k)).map(([k, v]) => `${k} ${v}`).join(', ')}`,
        level_set: () => `auto level ${e.level}: ${e.reason}`,
        lock_set: () => `profit lock set to ${ioRs(e.lock)}${e.frm != null ? ` (was ${ioRs(e.frm)})` : ''}`,
        loss_set: () => `loss stop set to ${ioRs(e.loss)}${e.frm != null ? ` (was ${ioRs(e.frm)})` : ''}`,
        paused: () => 'paused', resumed: () => 'resumed',
    };
    return (m[e.event] || (() => e.event))();
}

function ioToggleEvents(id) { _io.openEvents[id] = !_io.openEvents[id]; ioRenderPositions(_io.positions); }
function ioEdit(id) { _io.editing[id] = !_io.editing[id]; ioRenderPositions(_io.positions); }

function ioRulesForm(t) {
    const r = t.rules || {};
    const f = (key, label, val, step = 100) => `<label class="io-field">${label}<input id="io-r-${t.id}-${key}" type="number" step="${step}" value="${val ?? ''}" class="themed-input rounded px-2 py-1 text-2xs"></label>`;
    const c = (key, label, val) => `<label class="io-field flex-row items-center gap-1"><input id="io-r-${t.id}-${key}" type="checkbox" ${val ? 'checked' : ''}> ${label}</label>`;
    return `<div class="io-rules mt-2">
        <div class="grid grid-cols-3 md:grid-cols-6 gap-2">
            ${f('loss_per_lot', 'Loss ₹/lot', r.loss_per_lot)}${f('loss_cap', 'Loss cap ₹', r.loss_cap)}
            ${f('trail_start', 'Lock from ₹', r.trail_start)}${f('trail_lock', 'First lock ₹', r.trail_lock)}${f('trail_step', 'Step ₹', r.trail_step)}
            ${f('level', `${t.index} level`, r.level, 5)}
            ${f('expiry_trail_start', 'Expiry: lock from ₹', r.expiry_trail_start)}${f('expiry_trail_lock', 'Expiry: first lock ₹', r.expiry_trail_lock)}
            ${f('expiry_trail_step', 'Expiry: step ₹', r.expiry_trail_step)}
        </div>
        <div class="flex gap-3 flex-wrap mt-1.5 items-center">
            ${c('level_on', 'Level stop', r.level_on)}${c('backup_premium', 'Dhan stop', r.backup_premium)}${c('backup_level', 'Dhan level order', r.backup_level)}${c('expiry_tight', 'Tighter lock on expiry day', r.expiry_tight !== false)}
            <button class="btn-primary px-3 py-0.5 rounded text-2xs ml-auto" onclick="ioSaveRules(${t.id})">Save rules</button>
        </div>
        <div class="io-reasons">0 turns a rupee rule off. Editing the level makes it yours (auto level stops). The Dhan backups follow every change.</div>
    </div>`;
}

async function ioSaveRules(id) {
    const num = k => ioVal(`io-r-${id}-${k}`);
    const chk = k => !!document.getElementById(`io-r-${id}-${k}`)?.checked;
    const body = {
        loss_per_lot: num('loss_per_lot') ?? 0, loss_cap: num('loss_cap') ?? 0, trail_start: num('trail_start') ?? 0,
        trail_lock: num('trail_lock') ?? 0, trail_step: num('trail_step') ?? 0,
        level_on: chk('level_on'), backup_premium: chk('backup_premium'), backup_level: chk('backup_level'),
        expiry_tight: chk('expiry_tight'), expiry_trail_start: num('expiry_trail_start') ?? 0,
        expiry_trail_lock: num('expiry_trail_lock') ?? 0, expiry_trail_step: num('expiry_trail_step') ?? 0,
    };
    const pos = (_io.positions?.open || []).find(p => p.id === id);
    const lvl = num('level');
    if (lvl !== null && (!pos || Number(pos.rules?.level) !== lvl)) body.level = lvl;
    try {
        await ioFetch(`/positions/${id}/rules`, { method: 'POST', body });
        _io.editing[id] = false;
        ioLoadPositions();
    } catch (e) { alert(`Rules not saved: ${e.message}`); }
}

async function ioAct(id, action, confirmText) {
    if (confirmText && !confirm(confirmText)) return;
    try {
        await ioFetch(`/positions/${id}/${action}`, { method: 'POST' });
    } catch (e) { alert(e.message); }
    ioLoadPositions();
}

async function ioExitAll() {
    const n = (_io.positions?.open || []).filter(p => p.managed).length;
    if (!n) { alert('No managed positions to exit'); return; }
    if (!confirm(`Exit all ${n} managed index position(s) now?`)) return;
    try { await ioFetch('/exit-all', { method: 'POST' }); } catch (e) { alert(e.message); }
    ioLoadPositions();
}

// ── ticket ───────────────────────────────────────────────────────────────

function ioSetSide(side) {
    _io.side = side;
    ioPills('io-t-side', side);
    ioRenderStrikes();
}

function ioSetIndex(name) {
    document.getElementById('io-t-index').value = name;
    ioPills('io-t-index-pills', name);
    ioLoadQuote(true);
}

async function ioLoadQuote(resetExpiry = false) {
    const index = document.getElementById('io-t-index').value;
    const sel = document.getElementById('io-t-expiry');
    const exp = resetExpiry ? '' : sel.value;
    try {
        const q = await ioFetch(`/desk/quote?index=${index}${exp ? `&expiry=${exp}` : ''}`);
        const first = !_io.quote;
        _io.quote = q;
        sel.innerHTML = (q.expiries || []).map(e => `<option value="${e}" ${e === q.expiry ? 'selected' : ''}>${e}</option>`).join('');
        if (first || resetExpiry) {
            const d = q.defaults || {};
            ioSet('io-t-loss-lot', d.loss_per_lot); ioSet('io-t-loss-cap', d.loss_cap);
            ioSet('io-t-trail-start', d.trail_start); ioSet('io-t-trail-lock', d.trail_lock); ioSet('io-t-trail-step', d.trail_step);
            document.getElementById('io-t-level-on').checked = d.level_stop !== false;
            if (d.desk_product) document.getElementById('io-t-product').value = d.desk_product;
        }
        if (resetExpiry || !_io.strike || !(q.rows || []).some(r => r.strike === _io.strike)) _io.strike = q.atm;
        ioRenderStrikes();
    } catch (e) {
        document.getElementById('io-strikes').innerHTML = `<span style="color:#ef4444">${ioEsc(e.message)}</span>`;
    }
}

function ioRenderStrikes() {
    const q = _io.quote;
    if (!q) return;
    const side = _io.side;
    document.getElementById('io-strikes').innerHTML = (q.rows || []).map(r => {
        const o = r[side];
        if (!o) return '';
        const cls = ['io-strike', r.strike === q.atm ? 'atm' : '', r.strike === _io.strike ? 'sel' : ''].join(' ');
        return `<button class="${cls}" onclick="ioPickStrike(${r.strike})" title="bid ${o.bid} · ask ${o.ask} · Δ ${o.delta ?? '—'} · OI ${ioN(o.oi)}">
            <b>${ioN(r.strike)}</b><span>₹${ioN(o.ltp, 2)}</span></button>`;
    }).join('');
    // one scrollable row: keep the selected strike in the middle
    const box = document.getElementById('io-strikes');
    const sel = box.querySelector('.io-strike.sel') || box.querySelector('.io-strike.atm');
    if (sel) requestAnimationFrame(() => {
        const x = box.scrollLeft + sel.getBoundingClientRect().left - box.getBoundingClientRect().left
            - (box.clientWidth - sel.offsetWidth) / 2;
        box.scrollTo({ left: Math.max(0, x), behavior: 'auto' });
    });
    const lv = (q.levels || {})[side] || {};
    const lvlInput = document.getElementById('io-t-level');
    lvlInput.placeholder = lv.level ? `Auto ${ioN(lv.level)}` : 'Auto';
    document.getElementById('io-t-level-why').textContent = lv.reason ? `Auto level: ${lv.reason}` : '';
    ioPreview();
}

function ioPickStrike(k) { _io.strike = k; ioRenderStrikes(); }

function ioPreview() {
    const q = _io.quote;
    const box = document.getElementById('io-preview');
    const btn = document.getElementById('btn-io-buy');
    const sum = document.getElementById('io-t-rules-sum');
    if (!q) { box.innerHTML = ''; return; }
    const row = (q.rows || []).find(r => r.strike === _io.strike);
    const o = row && row[_io.side];
    if (!o) { box.innerHTML = 'Pick a strike'; return; }
    const lots = Math.max(1, Math.floor(ioVal('io-t-lots') || 1));
    const qty = lots * q.lot_size;
    const px = o.ask > 0 ? o.ask : o.ltp;
    const perLot = ioVal('io-t-loss-lot') || 0, cap = ioVal('io-t-loss-cap') || 0;
    const lims = [perLot * lots, cap].filter(x => x > 0);
    const lim = lims.length ? Math.min(...lims) : null;
    const lv = ioVal('io-t-level') ?? ((q.levels || {})[_io.side] || {}).level;
    const levelOn = document.getElementById('io-t-level-on').checked;
    const start = ioVal('io-t-trail-start');
    box.innerHTML = `<div><b>${qty} qty</b> · limit at ask <b>₹${ioN(px, 2)}</b> · cost ≈ <b>${ioRs(px * qty)}</b>
        · loss stop <b style="color:#ef4444">${lim ? `${ioRs(lim)} (≈ ₹${ioN(Math.max(0.05, px - lim / qty), 2)})` : 'off'}</b></div>
        ${q.locked ? '<div class="io-warn">Daily loss limit reached: buys are blocked today.</div>' : ''}
        ${q.enabled ? '' : '<div class="io-warn">Controller is off: turn it on to buy.</div>'}`;
    const d = q.defaults || {};
    const expToday = q.expiry === new Date().toLocaleDateString('en-CA') && d.expiry_tight_lock !== false;
    sum.textContent = `· loss ${perLot ? ioRs(perLot) + '/lot' : 'off'}${cap ? ', cap ' + ioRs(cap) : ''} · lock ${start ? 'from ' + ioRs(start) : 'off'}`
        + (expToday ? ` (expiry today: from ${ioRs(d.expiry_trail_start)}, ${ioRs(d.expiry_trail_step)} steps)` : '')
        + ` · level ${levelOn && lv ? `${_io.side === 'PE' ? 'above' : 'below'} ${ioN(lv)}` : 'off'}`;
    btn.textContent = `Buy ${q.index} ${ioN(_io.strike)} ${_io.side} · ${lots} lot${lots > 1 ? 's' : ''}`;
    btn.disabled = !!q.locked || !q.enabled;
}

async function ioBuy() {
    const q = _io.quote;
    if (!q || !_io.strike) return;
    const lots = Math.max(1, Math.floor(ioVal('io-t-lots') || 1));
    const product = document.getElementById('io-t-product').value;
    const body = {
        index: q.index, side: _io.side, strike: _io.strike, expiry: q.expiry, lots, product,
        loss_per_lot: ioVal('io-t-loss-lot') ?? 0, loss_cap: ioVal('io-t-loss-cap') ?? 0,
        trail_start: ioVal('io-t-trail-start') ?? 0, trail_lock: ioVal('io-t-trail-lock') ?? 0, trail_step: ioVal('io-t-trail-step') ?? 0,
        level_on: document.getElementById('io-t-level-on').checked,
    };
    const lvl = ioVal('io-t-level');
    if (lvl !== null) body.level = lvl;
    const qty = lots * q.lot_size;
    if (!confirm(`LIVE order: buy ${qty} × ${q.index} ${_io.strike} ${_io.side} (${q.expiry}, ${ioProduct(product)}) with a limit at the ask, then market for any rest after a few seconds?`)) return;
    const msg = document.getElementById('io-buy-msg');
    const btn = document.getElementById('btn-io-buy');
    btn.disabled = true;
    msg.textContent = 'Placing…';
    try {
        const res = await ioFetch('/desk/buy', { method: 'POST', body });
        msg.style.color = '#22c55e';
        msg.textContent = `Bought ${res.filled} at ₹${ioN(res.avg, 2)}${res.warning ? ` · ${res.warning}` : ''}`;
        ioLoadPositions();
    } catch (e) {
        msg.style.color = '#ef4444';
        msg.textContent = e.message;
    } finally {
        btn.disabled = false;
        ioPreview();
    }
}

// ── activity + journal ───────────────────────────────────────────────────

async function ioLoadActivity() {
    try {
        const res = await ioFetch('/activity');
        const items = (res.alerts || []).slice(-40).reverse();
        const orders = (res.orders || []).slice(-10).reverse();
        document.getElementById('io-activity').innerHTML = (items.length || orders.length)
            ? items.map(a => `<div class="${a.level === 'high' ? 'io-act-high' : ''}"><span>${ioEsc(ioTime(a.at))}</span> <b>${ioEsc(a.title)}</b> ${ioEsc(a.body || '')}</div>`).join('')
              + (orders.length ? `<div class="mt-1" style="color:var(--text-muted)">Dhan order updates: ${orders.map(o => `${ioEsc(o.at)} ${ioEsc(o.symbol || o.security_id)} ${ioEsc(o.txn)} ${ioEsc(o.status)}`).join(' · ')}</div>` : '')
            : '<span style="color:var(--text-muted)">Nothing yet today.</span>';
    } catch (_) { /* keep the last view */ }
}

async function ioLoadJournal() {
    const days = document.getElementById('io-j-days').value;
    const box = document.getElementById('io-journal');
    try {
        const j = await ioFetch(`/journal?days=${days}`);
        const s = j.summary || {};
        box.innerHTML = `
            <div class="io-bar mb-2">
                <div class="io-metric"><span>Positions</span><b>${s.n}</b></div>
                <div class="io-metric"><span>Net P&amp;L</span><b style="color:${ioPnlColor(s.net)}">${ioSigned(s.net)}</b></div>
                <div class="io-metric"><span>Win rate</span><b>${s.win_rate === null ? '—' : s.win_rate + '%'}</b></div>
                <div class="io-metric"><span>Avg win / loss</span><b>${ioRs(s.avg_win)} / ${ioRs(s.avg_loss)}</b></div>
                <div class="io-metric"><span>Profit factor</span><b>${s.profit_factor ?? '—'}</b></div>
            </div>
            <div class="glass-card-sm p-2 mb-2"><div class="font-semibold mb-1" style="color:var(--text-muted)">By exit reason</div>
                ${Object.entries(j.by_exit || {}).map(([k, v]) => `<span class="io-chip">${ioEsc(k || '—')}: ${v.n} · ${ioSigned(v.net)}</span>`).join(' ') || '—'}</div>
            <div class="glass-card-sm overflow-auto"><table class="io-table">
                <tr><th>Closed</th><th>Position</th><th>Source</th><th>Product</th><th>Qty</th><th>Avg</th><th>Exit</th><th>P&amp;L</th><th>Reason</th></tr>
                ${(j.trades || []).map(t => `<tr><td>${ioEsc((t.exit_at || '').replace('T', ' ').slice(0, 16))}</td><td>${ioEsc(t.label)}</td>
                    <td>${t.source === 'DESK' ? 'desk' : 'Dhan app'}</td><td>${ioProduct(t.product)}</td>
                    <td>${ioN(t.qty)}</td><td>${ioRs(t.avg, 2)}</td><td>${ioRs(t.exit_price, 2)}</td>
                    <td style="color:${ioPnlColor(t.realized)}">${ioSigned(t.realized)}</td><td>${ioEsc(t.exit_reason || '')}</td></tr>`).join('')}
            </table></div>`;
    } catch (e) { box.innerHTML = `<span style="color:#ef4444">${ioEsc(e.message)}</span>`; }
}

// ── settings ─────────────────────────────────────────────────────────────

const IO_SETTINGS_GROUPS = [
    ['Controller', [
        ['controller_enabled', 'Trade controller on', 'bool', 'Picks up and manages every Nifty / Sensex option position in your Dhan account, and sells it when a rule fires.'],
        ['underlyings', 'Managed indices', 'indices'],
        ['daily_max_loss', 'Daily loss limit ₹', 'num', 'At this day loss every index position is exited and desk buys stop until tomorrow.'],
        ['squareoff_time', 'Square-off (intraday)', 'text'],
        ['expiry_day_exit', 'Exit on expiry day at square-off', 'bool'],
    ]],
    ['Default rules for new positions', [
        ['loss_per_lot', 'Loss ₹ per lot', 'num'], ['loss_cap', 'Loss cap ₹ per position', 'num'],
        ['trail_start', 'Profit lock from ₹', 'num'], ['trail_lock', 'First lock ₹', 'num'], ['trail_step', 'Lock step ₹', 'num'],
        ['expiry_tight_lock', 'Tighter lock on expiry day', 'bool', 'On the option\'s expiry day the step lock below replaces the normal one (backtest: kept more on expiry days).'],
        ['expiry_trail_start', 'Expiry day: lock from ₹', 'num'], ['expiry_trail_lock', 'Expiry day: first lock ₹', 'num'],
        ['expiry_trail_step', 'Expiry day: step ₹', 'num'],
        ['level_stop', 'Index level stop (15-min close)', 'bool'],
    ]],
    ['Automatic level', [
        ['level_atr_buffer', 'Buffer × ATR', 'num'], ['level_wall_atr', 'OI wall reach × ATR', 'num'],
        ['level_min_atr', 'Min distance × ATR', 'num'], ['level_max_atr', 'Max distance × ATR', 'num'],
    ]],
    ['Backups at Dhan and exits', [
        ['backup_premium', 'Dhan stop order at the rupee stop / lock', 'bool'],
        ['backup_level', 'Dhan conditional order on the index level', 'bool', 'Sits beyond the app\'s own level and fires on a touch, as a safety net when this app is down.'],
        ['backup_level_extra_atr', 'Dhan level order extra × ATR', 'num'],
        ['exit_limit_wait_s', 'Limit at bid, then market after (s)', 'num'],
        ['desk_product', 'Desk default product', 'product'],
    ]],
    ['Alerts', [
        ['telegram_alerts', 'Telegram alerts', 'bool'],
        ['telegram_buttons', 'Telegram action buttons', 'bool', 'Needs the Telegram callback hook (not enabled yet).'],
    ]],
];

async function ioLoadSettings(render = true) {
    try {
        _io.settings = await ioFetch('/settings');
        if (render) ioRenderSettings();
    } catch (e) { document.getElementById('io-settings-msg').textContent = e.message; }
}

function ioRenderSettings() {
    const s = _io.settings || {};
    const field = ([key, label, type, help]) => {
        const v = s[key];
        let input = '';
        if (type === 'bool') input = `<input type="checkbox" id="io-s-${key}" ${v ? 'checked' : ''}>`;
        else if (type === 'indices') input = ['NIFTY', 'SENSEX'].map(n => `<label class="mr-2"><input type="checkbox" class="io-s-idx" value="${n}" ${(v || []).includes(n) ? 'checked' : ''}> ${n === 'NIFTY' ? 'Nifty' : 'Sensex'}</label>`).join('');
        else if (type === 'product') input = `<select id="io-s-${key}" class="themed-input rounded px-2 py-1 text-2xs"><option value="INTRADAY" ${v === 'INTRADAY' ? 'selected' : ''}>Intraday</option><option value="MARGIN" ${v === 'MARGIN' ? 'selected' : ''}>Normal (NRML)</option></select>`;
        else input = `<input id="io-s-${key}" type="${type === 'num' ? 'number' : 'text'}" step="any" value="${ioEsc(v ?? '')}" class="themed-input rounded px-2 py-1 text-2xs">`;
        const hint = help ? `<small style="color:var(--text-muted)">${ioEsc(help)}</small>` : '';
        if (type === 'bool') return `<div class="io-field"><label class="flex items-center gap-2" style="color:var(--text-heading)">${input} ${label}</label>${hint}</div>`;
        return `<label class="io-field">${label}${input}${hint}</label>`;
    };
    document.getElementById('io-settings-form').innerHTML = IO_SETTINGS_GROUPS.map(([title, fields]) => `
        <div><div class="font-semibold mb-1" style="color:var(--text-heading)">${title}</div>
        <div class="grid grid-cols-2 md:grid-cols-4 gap-2">${fields.map(field).join('')}</div></div>`).join('');
}

async function ioSaveSettings() {
    const s = _io.settings || {};
    const out = {};
    IO_SETTINGS_GROUPS.forEach(([, fields]) => fields.forEach(([key, , type]) => {
        if (type === 'bool') out[key] = !!document.getElementById(`io-s-${key}`)?.checked;
        else if (type === 'indices') out[key] = [...document.querySelectorAll('.io-s-idx:checked')].map(x => x.value);
        else if (type === 'num') { const v = ioVal(`io-s-${key}`); if (v !== null) out[key] = v; }
        else out[key] = document.getElementById(`io-s-${key}`)?.value;
    }));
    if (out.controller_enabled && !s.controller_enabled) {
        const un = (_io.positions?.unmanaged || []).map(p => p.label).join(', ');
        if (!confirm(`Turn the trade controller ON?\n\nIt will manage${un ? ` ${un} and` : ''} every new Nifty / Sensex option position in your Dhan account and sell when a rule fires (loss ₹${out.loss_per_lot}/lot, cap ₹${out.loss_cap}, profit lock from ₹${out.trail_start}).`)) return;
    }
    const msg = document.getElementById('io-settings-msg');
    try {
        _io.settings = await ioFetch('/settings', { method: 'POST', body: out });
        msg.style.color = '#22c55e';
        msg.textContent = 'Saved';
        ioRenderSettings();
        ioLoadStatus();
        ioLoadPositions();
        ioLoadQuote();
    } catch (e) { msg.style.color = '#ef4444'; msg.textContent = e.message; }
}

async function ioSetController(on) {
    let s = _io.settings;
    if (!s) { try { s = _io.settings = await ioFetch('/settings'); } catch (e) { alert(e.message); return; } }
    if (on) {
        const un = (_io.positions?.unmanaged || []).map(p => p.label).join(', ');
        if (!confirm(`Turn the trade controller ON?\n\nIt will manage${un ? ` ${un} and` : ''} every new Nifty / Sensex option position in your Dhan account and sell when a rule fires (loss ₹${s.loss_per_lot}/lot, cap ₹${s.loss_cap}, profit lock from ₹${s.trail_start}).`)) return;
    } else if (!confirm('Turn the trade controller OFF?\n\nRules stop being applied. Backup stop orders already at Dhan stay in place: if you then close a position yourself, cancel its Dhan stop order too, or it could sell again.')) return;
    try {
        _io.settings = await ioFetch('/settings', { method: 'POST', body: { controller_enabled: !!on } });
        if (!!_io.settings.controller_enabled !== !!on) throw new Error('The server did not save the change');
        if (_io.tab === 'settings') ioRenderSettings();
        ioLoadStatus();
        ioLoadPositions();
        ioLoadQuote();
    } catch (e) { alert(`Not changed: ${e.message}`); }
}

// ── sound, toasts, global alert poll ─────────────────────────────────────

function ioRenderSoundBtn() {
    const b = document.getElementById('io-sound-btn');
    if (b) b.textContent = _io.sound ? '🔔 On' : '🔕 Off';
}
function ioToggleSound() {
    _io.sound = !_io.sound;
    localStorage.setItem('io-sound', _io.sound ? 'on' : 'off');
    ioRenderSoundBtn();
    if (_io.sound) ioBeep('info');
}
function ioEnableDesktopNotifications() {
    if (!('Notification' in window)) { alert('This browser does not support notifications'); return; }
    Notification.requestPermission().then(p => {
        document.getElementById('io-settings-msg').textContent = p === 'granted' ? 'Desktop notifications on' : 'Notifications not allowed';
    });
}

let _ioAudio = null;
function ioBeep(level) {
    if (!_io.sound) return;
    try {
        _ioAudio = _ioAudio || new (window.AudioContext || window.webkitAudioContext)();
        const tones = level === 'high' ? [880, 1175, 880] : [660];
        tones.forEach((f, i) => {
            const o = _ioAudio.createOscillator(), g = _ioAudio.createGain();
            o.frequency.value = f; o.type = 'sine';
            g.gain.setValueAtTime(0.0001, _ioAudio.currentTime + i * 0.18);
            g.gain.exponentialRampToValueAtTime(0.25, _ioAudio.currentTime + i * 0.18 + 0.02);
            g.gain.exponentialRampToValueAtTime(0.0001, _ioAudio.currentTime + i * 0.18 + 0.16);
            o.connect(g).connect(_ioAudio.destination);
            o.start(_ioAudio.currentTime + i * 0.18); o.stop(_ioAudio.currentTime + i * 0.18 + 0.17);
        });
    } catch (_) { /* audio blocked until the user interacts with the page */ }
}

function ioToast(a) {
    let wrap = document.getElementById('io-toasts');
    if (!wrap) {
        wrap = document.createElement('div');
        wrap.id = 'io-toasts';
        document.body.appendChild(wrap);
    }
    const el = document.createElement('div');
    el.className = `io-toast ${a.level === 'high' ? 'io-toast-high' : ''}`;
    el.innerHTML = `<b>${ioEsc(a.title)}</b>${a.body ? `<div>${ioEsc(a.body)}</div>` : ''}`;
    el.onclick = () => { el.remove(); if (typeof switchTab === 'function') switchTab('index'); };
    wrap.appendChild(el);
    setTimeout(() => el.remove(), a.level === 'high' ? 30000 : 10000);
}

async function ioPollAlerts() {
    if (!_authUser) return;
    try {
        const after = _io.lastAlert === null ? 0 : _io.lastAlert;
        const res = await ioFetch(`/activity?after=${after}`);
        const items = res.alerts || [];
        if (_io.lastAlert === null) {          // first poll: remember where we are, don't replay history
            _io.lastAlert = items.length ? items[items.length - 1].id : 0;
            return;
        }
        if (!items.length) return;
        _io.lastAlert = items[items.length - 1].id;
        let high = false;
        items.forEach(a => {
            ioToast(a);
            if (a.level === 'high') high = true;
            if ('Notification' in window && Notification.permission === 'granted' && document.hidden) {
                try { new Notification(a.title, { body: a.body }); } catch (_) { }
            }
        });
        ioBeep(high ? 'high' : 'info');
        const onTab = !document.getElementById('content-index')?.classList.contains('hidden');
        if (onTab) { ioLoadPositions(); ioLoadActivity(); }
    } catch (_) { /* offline or logged out: try again next tick */ }
}

setInterval(ioPollAlerts, 10000);
setTimeout(ioPollAlerts, 3000);
