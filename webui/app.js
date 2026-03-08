'use strict';

// ── 时钟 ──────────────────────────────────────────────────────────────────
function updateClock() {
  document.getElementById('clock').textContent = new Date().toLocaleTimeString('zh-CN');
}
setInterval(updateClock, 1000);
updateClock();

// ── 交易面板状态 ──────────────────────────────────────────────────────────
let _action    = 'open';    // 'open' | 'close'
let _direction = 'long';    // 'long' | 'short'
let _orderType = 'market';  // 'market' | 'limit'

function setAction(a) {
  _action = a;
  document.getElementById('btn-open').classList.toggle('active', a === 'open');
  document.getElementById('btn-close').classList.toggle('active', a === 'close');
  document.getElementById('row-qty').style.display        = a === 'open' ? 'flex' : 'none';
  document.getElementById('row-stop-price').style.display = a === 'open' ? 'flex' : 'none';
}

function setDirection(d) {
  _direction = d;
  document.getElementById('btn-long').classList.toggle('active', d === 'long');
  document.getElementById('btn-short').classList.toggle('active', d === 'short');
}

function setOrderType(t) {
  _orderType = t;
  document.getElementById('btn-mkt').classList.toggle('active', t === 'market');
  document.getElementById('btn-lmt').classList.toggle('active', t === 'limit');
  document.getElementById('row-limit-price').style.display = t === 'limit' ? 'flex' : 'none';
}

// ── 数据轮询 ──────────────────────────────────────────────────────────────
let _lastStatus = null;

async function fetchStatus() {
  try {
    const res = await fetch('/api/status');
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    _lastStatus = await res.json();
    render(_lastStatus);
  } catch {
    setConnBadge({ connected: false, running: false });
  }
}
setInterval(fetchStatus, 1000);
fetchStatus();

// ── 渲染 ──────────────────────────────────────────────────────────────────
function render(data) {
  setConnBadge(data);
  syncSignalToggle(data.signal_enabled !== false);
  renderContracts(data.contracts || []);
  syncSelects(data.contracts || []);

  // 模拟盘标签
  const demoBadge = document.getElementById('demo-badge');
  if (demoBadge) demoBadge.style.display = data.demo_mode ? 'inline' : 'none';

  renderAccount(data.account || {}, data.contracts || []);
}

function syncSignalToggle(enabled) {
  const cb  = document.getElementById('signal-enabled');
  const lbl = document.getElementById('signal-label');
  if (cb)  cb.checked = enabled;
  if (lbl) {
    lbl.textContent = enabled ? '已启用' : '已暂停';
    lbl.className   = 'toggle-label ' + (enabled ? 'on' : 'off');
  }
}

// ── 账户权益栏 ───────────────────────────────────────────────────────────
function renderAccount(acct, contracts) {
  const totalEqEl = document.getElementById('acct-total-eq');
  const uplEl     = document.getElementById('acct-unrealized-pnl');
  const availEl   = document.getElementById('acct-avail-eq');

  if (acct.total_equity != null && totalEqEl) {
    totalEqEl.textContent = fmtAcct(acct.total_equity) + ' USDT';
  }
  if (availEl && acct.available_equity != null) {
    availEl.textContent = fmtAcct(acct.available_equity) + ' USDT';
  }

  // 未实现盈亏：优先使用账户级数据，其次从各合约聚合
  let upl = acct.unrealized_pnl;
  if (upl == null) {
    upl = contracts.reduce((s, c) => s + (c.unrealized_pnl || 0), 0);
  }
  if (uplEl) {
    uplEl.textContent = (upl >= 0 ? '+' : '') + fmtAcct(upl) + ' USDT';
    uplEl.className = 'acct-val ' + (upl > 0 ? 'pos' : upl < 0 ? 'neg' : '');
  }
}

function setConnBadge(data) {
  const el = document.getElementById('conn-badge');
  if (data.connected && data.running) {
    el.textContent = '已连接';
    el.className = 'badge badge-online';
  } else {
    el.textContent = '离线';
    el.className = 'badge badge-offline';
  }
}

// ── 合约卡片 ──────────────────────────────────────────────────────────────
function renderContracts(contracts) {
  const grid = document.getElementById('contracts-grid');
  if (!contracts.length) { grid.innerHTML = '<div class="empty-hint">无启用合约</div>'; return; }

  const ids = contracts.map(c => c.inst_id);
  [...grid.children].forEach(el => { if (!ids.includes(el.dataset.key)) el.remove(); });

  contracts.forEach(c => {
    let card = grid.querySelector(`[data-key="${c.inst_id}"]`);
    if (!card) {
      card = document.createElement('div');
      card.className = 'contract-card';
      card.dataset.key = c.inst_id;
      card.innerHTML = '<div class="card-display"></div>' + buildCardControls(c);
      grid.appendChild(card);
    }
    card.querySelector('.card-display').innerHTML = buildCardDisplay(c);
    syncCardControlValues(card, c);
  });
}

function fmt(v, d = 2) {
  if (v == null) return '—';
  return Number(v).toLocaleString(undefined, { minimumFractionDigits: d, maximumFractionDigits: d });
}

function fmtAcct(v) {
  const n = parseFloat(v);
  if (isNaN(n)) return String(v);
  return n.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

function buildCardDisplay(c) {
  const posClass = c.position_side === 'long' ? 'pos-long' : c.position_side === 'short' ? 'pos-short' : 'pos-flat';
  const posLabel = c.position_side === 'long'  ? `多头 ${c.position}` :
                   c.position_side === 'short' ? `空头 ${Math.abs(c.position)}` : '平仓';

  let posInfoHTML = '';
  if (c.position_side !== 'flat') {
    const pnlVal = c.unrealized_pnl != null ? c.unrealized_pnl : c.pnl_pts;
    const pnlClass = pnlVal > 0 ? 'pnl-pos' : pnlVal < 0 ? 'pnl-neg' : '';
    const pnlLabel = c.unrealized_pnl != null ? '浮盈(USDT)' : '浮盈(pt)';
    posInfoHTML = `
      <div class="pos-info-row">
        <div class="pos-info-cell">
          <div class="label">开仓均价</div>
          <div class="val">${fmt(c.entry_price, 2)}</div>
        </div>
        <div class="pos-info-cell">
          <div class="label">当前价</div>
          <div class="val">${fmt(c.current_price, 2)}</div>
        </div>
        <div class="pos-info-cell">
          <div class="label">止损价</div>
          <div class="val" style="color:var(--red)">${fmt(c.stop_price, 2)}</div>
        </div>
        <div class="pos-info-cell">
          <div class="label">${pnlLabel}</div>
          <div class="val ${pnlClass}">${fmt(pnlVal, 2)}</div>
        </div>
      </div>`;
  }

  const kn = c.current_bar;
  const k1 = c.k1;
  const k2 = c.k2;
  const klineHTML = c.klines_ready && kn ? `
    <div class="kline-row">
      ${klineCell('Kn 价', kn.close)}
      ${klineCell('Kn 高', kn.high, 'var(--green)')}
      ${klineCell('K-1 高', k1?.high, 'var(--green)')} ${klineCell('K-2 高', k2?.high, 'var(--green)')}
    </div>
    <div class="kline-row">
      ${klineCell('成交量', kn.volume, null, 0)} ${klineCell('Kn 低', kn.low, 'var(--red)')}
      ${klineCell('K-1 低', k1?.low, 'var(--red)')} ${klineCell('K-2 低', k2?.low, 'var(--red)')}
    </div>`
    : `<div class="not-ready-hint">⏳ K 线缓冲区预热中（${c.bars_buffered}/2 根）</div>`;

  let reversalHTML = '';
  if (c.buy_target || c.sell_target) {
    const buyPart  = c.buy_target  ? `<span class="reversal-buy">抄底 ${fmt(c.buy_target)}</span>`   : '';
    const sellPart = c.sell_target ? `<span class="reversal-sell">摸顶 ${fmt(c.sell_target)}</span>` : '';
    const qtyPart  = `<span class="reversal-qty">${c.reversal_qty} 张</span>`;
    reversalHTML = `<div class="reversal-row">${buyPart}${sellPart}${qtyPart}</div>`;
  }

  const sigOn = _lastStatus && _lastStatus.signal_enabled !== false;
  const sigText = sigOn ? (c.last_signal || '—') : '已暂停';
  const sigClass = !sigOn ? 'signal-paused' :
                   c.last_signal === 'CLOSE_LONG'  ? 'signal-close-long'  :
                   c.last_signal === 'CLOSE_SHORT' ? 'signal-close-short' : 'signal-none';
  const sigTime = c.last_signal_time ? ` @ ${c.last_signal_time.slice(11, 19)}` : '';

  const ema20HTML = c.ema20 != null
    ? `<div class="kline-row"><div class="kline-cell" style="grid-column:1/3">
        <div class="label">EMA20</div>
        <div class="val" style="color:var(--yellow)">${fmt(c.ema20, 2)}</div>
      </div></div>`
    : '';

  return `
    <div class="card-header">
      <span class="card-title">${c.inst_id}
        <small style="font-weight:400;font-size:12px;color:var(--text-dim)">${c.timeframe}</small>
      </span>
      <span class="pos-badge ${posClass}">${posLabel}</span>
    </div>
    <div class="card-body">
      ${posInfoHTML}
      ${reversalHTML}
      ${klineHTML}
      ${ema20HTML}
      <div class="signal-row ${sigClass}">双K止损信号: ${sigText}${sigTime}</div>
    </div>`;
}

function klineCell(label, val, color, d = 2) {
  return `<div class="kline-cell">
    <div class="label">${label}</div>
    <div class="val" style="${color ? `color:${color}` : ''}">${fmt(val, d)}</div>
  </div>`;
}

function buildCardControls(c) {
  const safeId = c.inst_id.replace(/-/g, '_');
  return `
    <div class="card-controls">
      <div class="ctrl-label">抄底 / 摸顶</div>
      <div class="ctrl-row">
        <input id="rc-buy-${safeId}"  class="ctrl-input" type="number" step="0.01" placeholder="抄底价" />
        <input id="rc-sell-${safeId}" class="ctrl-input" type="number" step="0.01" placeholder="摸顶价" />
        <input id="rc-qty-${safeId}"  class="ctrl-input ctrl-qty" type="number" min="1" step="1" placeholder="张" />
        <button class="btn btn-xs btn-primary"   onclick="setCardReversal('${c.inst_id}')">设置</button>
        <button class="btn btn-xs btn-secondary" onclick="clearCardReversal('${c.inst_id}')">清空</button>
      </div>
      <div id="rc-msg-${safeId}" class="msg"></div>
    </div>`;
}

function syncCardControlValues(card, c) {
  const safeId = c.inst_id.replace(/-/g, '_');
  const buyEl  = document.getElementById(`rc-buy-${safeId}`);
  const sellEl = document.getElementById(`rc-sell-${safeId}`);
  const qtyEl  = document.getElementById(`rc-qty-${safeId}`);
  if (buyEl  && document.activeElement !== buyEl)
    buyEl.placeholder  = c.buy_target  ? `抄底 ${fmt(c.buy_target)}`  : '抄底价';
  if (sellEl && document.activeElement !== sellEl)
    sellEl.placeholder = c.sell_target ? `摸顶 ${fmt(c.sell_target)}` : '摸顶价';
  if (qtyEl  && document.activeElement !== qtyEl && !qtyEl.value)
    qtyEl.placeholder  = `张 (当前 ${c.reversal_qty})`;
}

// ── 下拉框同步 ───────────────────────────────────────────────────────────
function syncSelects(contracts) {
  ['trade-key', 'stop-key'].forEach(id => {
    const sel = document.getElementById(id);
    const cur = sel.value;
    const opts = contracts.map(c => {
      const pos = c.position !== 0 ? ` [${c.position > 0 ? '多' : '空'} ${Math.abs(c.position)}]` : '';
      const stop = c.stop_price ? ` SL:${c.stop_price}` : '';
      return `<option value="${c.inst_id}"${c.inst_id === cur ? ' selected' : ''}>${c.inst_id}${pos}${stop}</option>`;
    });
    sel.innerHTML = '<option value="">— 选择合约 —</option>' + opts.join('');
    if (cur) sel.value = cur;
  });
}

// ── 统一交易提交 ──────────────────────────────────────────────────────────
async function submitTrade() {
  const inst_id = document.getElementById('trade-key').value;
  if (!inst_id) return showMsg('trade-msg', '请选择合约', false);

  if (_action === 'open') {
    const qty = parseFloat(document.getElementById('trade-qty').value);
    if (!qty || qty <= 0) return showMsg('trade-msg', '数量必须大于 0', false);

    const body = { inst_id, direction: _direction, qty, order_type: _orderType };

    if (_orderType === 'limit') {
      const lp = parseFloat(document.getElementById('trade-limit-price').value);
      if (!lp) return showMsg('trade-msg', '限价单必须填限价', false);
      body.limit_price = lp;
    }

    const sp = parseFloat(document.getElementById('trade-stop-price').value);
    if (sp) body.stop_price = sp;

    const dir = _direction === 'long' ? '多' : '空';
    const typeLabel = _orderType === 'market' ? '市价' : '限价';
    await apiCall('/api/trade/open', body, 'trade-msg',
      `开仓已发送（${dir} ${qty} 张 ${typeLabel}${sp ? ' 止损@' + sp : ''}）`);

  } else {
    const body = { inst_id, order_type: _orderType };

    if (_orderType === 'limit') {
      const lp = parseFloat(document.getElementById('trade-limit-price').value);
      if (!lp) return showMsg('trade-msg', '限价平仓必须填限价', false);
      body.limit_price = lp;
    }

    const typeLabel = _orderType === 'market' ? '市价' : '限价';
    await apiCall('/api/trade/close', body, 'trade-msg', `平仓已发送（${typeLabel}）`);
  }
}

// ── 止损设置 ──────────────────────────────────────────────────────────────
async function submitSetStop() {
  const inst_id = document.getElementById('stop-key').value;
  if (!inst_id) return showMsg('stop-msg', '请选择合约', false);
  const sp = parseFloat(document.getElementById('stop-price').value);
  if (!sp) return showMsg('stop-msg', '请填写止损价', false);
  await apiCall('/api/trade/set_stop', { inst_id, stop_price: sp }, 'stop-msg', `止损价已设置: ${sp}`);
}

async function submitCancelStop() {
  const inst_id = document.getElementById('stop-key').value;
  if (!inst_id) return showMsg('stop-msg', '请选择合约', false);
  await apiCall('/api/trade/cancel_stop', { inst_id }, 'stop-msg', '止损单已撤销');
}

// ── 抄底摸顶（卡片内联操作）────────────────────────────────────────────
async function setCardReversal(inst_id) {
  const safeId = inst_id.replace(/-/g, '_');
  const buy  = parseFloat(document.getElementById(`rc-buy-${safeId}`).value);
  const sell = parseFloat(document.getElementById(`rc-sell-${safeId}`).value);
  const qty  = parseFloat(document.getElementById(`rc-qty-${safeId}`).value);
  const body = { inst_id };
  if (!isNaN(buy)  && buy  > 0) body.buy_target  = buy;
  if (!isNaN(sell) && sell > 0) body.sell_target = sell;
  if (!isNaN(qty)  && qty  > 0) body.qty = qty;
  if (!body.buy_target && !body.sell_target)
    return showMsg(`rc-msg-${safeId}`, '请至少填写一个目标价', false);
  const parts = [];
  if (body.buy_target)  parts.push(`抄底@${buy}`);
  if (body.sell_target) parts.push(`摸顶@${sell}`);
  await apiCall('/api/params/reversal', body, `rc-msg-${safeId}`, `已设置: ${parts.join(' / ')}`);
  document.getElementById(`rc-buy-${safeId}`).value  = '';
  document.getElementById(`rc-sell-${safeId}`).value = '';
}

async function clearCardReversal(inst_id) {
  const safeId = inst_id.replace(/-/g, '_');
  await apiCall('/api/params/reversal',
    { inst_id, buy_target: 0, sell_target: 0 },
    `rc-msg-${safeId}`, '已清空');
}

// ── 策略参数 ──────────────────────────────────────────────────────────────
async function setSignalEnabled(enabled) {
  await apiCall('/api/params/strategy', { signal_enabled: enabled }, 'strategy-msg',
    enabled ? '双K止损已启用' : '双K止损已暂停');
}

async function saveStrategy() {
  const v = document.getElementById('param-cooldown').value;
  if (!v) return;
  await apiCall('/api/params/strategy', { signal_cooldown_sec: parseInt(v) }, 'strategy-msg', '冷却时间已保存');
}

// ── 通知测试 ──────────────────────────────────────────────────────────────
async function testNotify() {
  await apiCall('/api/notify/test', null, 'notify-msg', 'Telegram 消息已发送', 'POST', true);
}

// ── 通用请求工具 ──────────────────────────────────────────────────────────
async function apiCall(url, body, msgId, successText, method = 'POST', noBody = false) {
  try {
    const opts = { method, headers: { 'Content-Type': 'application/json' } };
    if (!noBody && body) opts.body = JSON.stringify(body);
    const res = await fetch(url, opts);
    const data = await res.json();
    if (res.ok) showMsg(msgId, successText, true);
    else showMsg(msgId, data.detail || '操作失败', false);
  } catch (e) {
    showMsg(msgId, `网络错误: ${e.message}`, false);
  }
}

function showMsg(id, text, ok) {
  const el = document.getElementById(id);
  if (!el) return;
  el.textContent = text;
  el.className = 'msg ' + (ok ? 'ok' : 'err');
  setTimeout(() => { el.textContent = ''; el.className = 'msg'; }, 5000);
}
