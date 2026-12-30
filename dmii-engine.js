/**
 * DMII 貼邊雲帶前端共用指標引擎 (1 比 1 對齊 app.py / dmii_overlay.py / dmii_stock_overlay.py)
 * 支援兩種模式：
 *   1. 本機 uvicorn 模式（localhost/127.0.0.1）：直接呼叫 /api/*
 *   2. 免費靜態託管模式（GitHub Pages + Google Apps Script 代理）：
 *      - 期貨歷史 K 線：直接從公開 GitHub tw-kline-data 下載並以瀏覽器原生 DecompressionStream 解壓
 *      - 即時報價與八大排行：透過免綁卡 Google Apps Script Web App 代理抓取
 */
(function (global) {
  'use strict';

  var GAS_PROXY_URL = 'https://script.google.com/macros/s/AKfycbwlh830hbNVn2CXFv4SyoFlThXbZ6AqrSE3X5SsQ7l_oPbiqeMoRIrfDZODsUkL7Qzx/exec';
  var GH_KLINE_BASE = 'https://raw.githubusercontent.com/xswcde12345-byte/tw-kline-data/main/data/shioaji/TXFR1';
  var DMII_LIVE_RANKINGS_URL = 'https://raw.githubusercontent.com/xswcde12345-byte/mystery-levels/dmii-live/rankings.json';

  var _mem = {};
  function _cget(k) {
    var it = _mem[k];
    return (it && Date.now() < it.exp) ? it.val : null;
  }
  function _cset(k, val, ttlSec) {
    _mem[k] = { exp: Date.now() + ttlSec * 1000, val: val };
    return val;
  }

  function _nowTwStr() {
    try {
      return new Intl.DateTimeFormat('en-GB', {
        timeZone: 'Asia/Taipei', hour12: false,
        hour: '2-digit', minute: '2-digit', second: '2-digit'
      }).format(new Date());
    } catch (e) {
      return new Date().toTimeString().slice(0, 8);
    }
  }

  function _todayTwIso() {
    try {
      var parts = new Intl.DateTimeFormat('en-CA', {
        timeZone: 'Asia/Taipei', year: 'numeric', month: '2-digit', day: '2-digit'
      }).formatToParts(new Date());
      var g = function (t) { var p = parts.find(function (x) { return x.type === t; }); return p ? p.value : ''; };
      return g('year') + '-' + g('month') + '-' + g('day');
    } catch (e) {
      return new Date(Date.now() + 8 * 3600000).toISOString().slice(0, 10);
    }
  }

  function _round2(v) { return Math.round(v * 100) / 100; }

  function _sma(vals, period) {
    var out = new Array(vals.length).fill(null);
    var acc = 0;
    for (var i = 0; i < vals.length; i++) {
      acc += vals[i];
      if (i >= period) acc -= vals[i - period];
      if (i >= period - 1) out[i] = acc / period;
    }
    return out;
  }

  function _ema(vals, period) {
    if (!vals.length) return [];
    var k = 2.0 / (period + 1.0);
    var out = [vals[0]];
    for (var i = 1; i < vals.length; i++) {
      out.push(vals[i] * k + out[i - 1] * (1.0 - k));
    }
    return out;
  }

  function _isDaySession(tsStr) {
    if (!tsStr || tsStr.length < 16) return true;
    var hhmm = tsStr.slice(11, 16);
    return hhmm >= '08:45' && hhmm <= '13:45';
  }

  function computeIndicators(bars, splitBwSession) {
    var n = bars.length;
    if (!n) return [];
    var opens = bars.map(function (b) { return Number(b.open); });
    var highs = bars.map(function (b) { return Number(b.high); });
    var lows = bars.map(function (b) { return Number(b.low); });
    var closes = bars.map(function (b) { return Number(b.close); });
    var ma5 = _sma(closes, 5);
    var ma20 = _sma(closes, 20);

    // 1) DMII (Wilder 14) + ADX(14) + ADXR(14)
    var p = 14;
    var tr = new Array(n).fill(0), pdm = new Array(n).fill(0), mdm = new Array(n).fill(0);
    for (var i = 0; i < n; i++) {
      if (i === 0) {
        tr[i] = highs[i] - lows[i];
      } else {
        tr[i] = Math.max(highs[i] - lows[i], Math.abs(highs[i] - closes[i - 1]), Math.abs(lows[i] - closes[i - 1]));
        var up = highs[i] - highs[i - 1];
        var dn = lows[i - 1] - lows[i];
        pdm[i] = (up > dn && up > 0) ? up : 0;
        mdm[i] = (dn > up && dn > 0) ? dn : 0;
      }
    }

    var atr14 = new Array(n).fill(0), spdm = new Array(n).fill(0), smdm = new Array(n).fill(0);
    var pdi = new Array(n).fill(0), mdi = new Array(n).fill(0), dx = new Array(n).fill(0);
    var adx = new Array(n).fill(0), adxr = new Array(n).fill(0);
    for (var i = 0; i < n; i++) {
      if (i === 0) {
        atr14[i] = tr[i]; spdm[i] = pdm[i]; smdm[i] = mdm[i];
      } else if (i < p) {
        atr14[i] = atr14[i - 1] + tr[i]; spdm[i] = spdm[i - 1] + pdm[i]; smdm[i] = smdm[i - 1] + mdm[i];
      } else if (i === p) {
        atr14[i] = (atr14[i - 1] + tr[i]) / p; spdm[i] = (spdm[i - 1] + pdm[i]) / p; smdm[i] = (smdm[i - 1] + mdm[i]) / p;
      } else {
        atr14[i] = (atr14[i - 1] * (p - 1) + tr[i]) / p;
        spdm[i] = (spdm[i - 1] * (p - 1) + pdm[i]) / p;
        smdm[i] = (smdm[i - 1] * (p - 1) + mdm[i]) / p;
      }
      var denom = atr14[i] > 1e-9 ? atr14[i] : 1e-9;
      pdi[i] = 100.0 * spdm[i] / denom;
      mdi[i] = 100.0 * smdm[i] / denom;
      var sdi = pdi[i] + mdi[i];
      dx[i] = sdi > 1e-9 ? 100.0 * Math.abs(pdi[i] - mdi[i]) / sdi : 0;
      if (i === 0) adx[i] = dx[i];
      else if (i < p) adx[i] = (adx[i - 1] * i + dx[i]) / (i + 1);
      else adx[i] = (adx[i - 1] * (p - 1) + dx[i]) / p;
      adxr[i] = (adx[i] + adx[Math.max(0, i - p)]) * 0.5;
    }

    // 2) DMIIOSC & Signal (EMA 9)
    var osc = pdi.map(function (v, idx) { return v - mdi[idx]; });
    var oscSig = _ema(osc, 9);

    // 3) MAO(5,20) + M3BS
    var mao = new Array(n).fill(0), m3bs = new Array(n).fill(0);
    for (var i = 0; i < n; i++) {
      var m5 = ma5[i] !== null ? ma5[i] : closes[i];
      var m20 = ma20[i] !== null ? ma20[i] : closes[i];
      mao[i] = m5 - m20;
      m3bs[i] = closes[i] - m20;
    }

    // 4) SuperTrend(10, 2.5)
    var stP = 10, stM = 2.5;
    var atr10 = new Array(n).fill(0);
    for (var i = 0; i < n; i++) {
      if (i === 0) atr10[i] = tr[i];
      else if (i < stP) atr10[i] = (atr10[i - 1] * i + tr[i]) / (i + 1);
      else atr10[i] = (atr10[i - 1] * (stP - 1) + tr[i]) / stP;
    }
    var upper = new Array(n).fill(0), lower = new Array(n).fill(0);
    var stVal = new Array(n).fill(0), stBull = new Array(n).fill(true);
    for (var i = 0; i < n; i++) {
      var hl2 = 0.5 * (highs[i] + lows[i]);
      var bu = hl2 + stM * atr10[i], bl = hl2 - stM * atr10[i];
      if (i === 0) {
        upper[i] = bu; lower[i] = bl; stBull[i] = true; stVal[i] = bl;
      } else {
        upper[i] = (bu < upper[i - 1] || closes[i - 1] > upper[i - 1]) ? bu : upper[i - 1];
        lower[i] = (bl > lower[i - 1] || closes[i - 1] < lower[i - 1]) ? bl : lower[i - 1];
        if (stBull[i - 1]) {
          if (closes[i] < lower[i]) { stBull[i] = false; stVal[i] = upper[i]; }
          else { stBull[i] = true; stVal[i] = lower[i]; }
        } else {
          if (closes[i] > upper[i]) { stBull[i] = true; stVal[i] = lower[i]; }
          else { stBull[i] = false; stVal[i] = upper[i]; }
        }
      }
    }

    // 5) FastKD(5, 3) + 防呆
    var fastK = new Array(n).fill(50), fastD = new Array(n).fill(50), fkdGuard = new Array(n).fill('');
    for (var i = 0; i < n; i++) {
      var w0 = Math.max(0, i - 4);
      var hh = highs[w0], ll = lows[w0];
      for (var j = w0 + 1; j <= i; j++) { if (highs[j] > hh) hh = highs[j]; if (lows[j] < ll) ll = lows[j]; }
      fastK[i] = (hh - ll) > 1e-9 ? 100.0 * (closes[i] - ll) / (hh - ll) : 50.0;
    }
    for (var i = 0; i < n; i++) {
      var w0 = Math.max(0, i - 2), s = 0;
      for (var j = w0; j <= i; j++) s += fastK[j];
      fastD[i] = s / (i - w0 + 1);
    }
    for (var i = 1; i < n; i++) {
      if (fastK[i] > 80 && stBull[i] && osc[i] > 0) fkdGuard[i] = 'ob_trap';
      else if (fastK[i] < 20 && !stBull[i] && osc[i] < 0) fkdGuard[i] = 'os_trap';
      else if (fastK[i - 1] < 20 && fastK[i] >= 20 && stBull[i]) fkdGuard[i] = 'bull_ok';
      else if (fastK[i - 1] > 80 && fastK[i] <= 80 && !stBull[i]) fkdGuard[i] = 'bear_ok';
    }

    // 6) Bollinger Bandwidth (20, 2.0, ddof=0) + 100根分位 + 突破
    var bbUp = new Array(n).fill(null), bbLo = new Array(n).fill(null), bbBw = new Array(n).fill(null);
    for (var i = 19; i < n; i++) {
      var sum = 0;
      for (var j = i - 19; j <= i; j++) sum += closes[j];
      var mean = sum / 20.0, vsum = 0;
      for (var j = i - 19; j <= i; j++) { var d = closes[j] - mean; vsum += d * d; }
      var sd = Math.sqrt(vsum / 20.0);
      bbUp[i] = mean + 2.0 * sd;
      bbLo[i] = mean - 2.0 * sd;
      bbBw[i] = Math.abs(mean) > 1e-9 ? (4.0 * sd / mean * 100.0) : null;
    }

    var bbState = new Array(n).fill(''), bbBwPct = new Array(n).fill(null);
    var dayHist = [], nightHist = [], allHist = [];
    for (var i = 0; i < n; i++) {
      var bw = bbBw[i];
      if (bw === null) continue;
      var bucket = splitBwSession ? (_isDaySession(String(bars[i].time)) ? dayHist : nightHist) : allHist;
      bucket.push(bw);
      if (bucket.length > 100) bucket.shift();
      if (bucket.length >= 20) {
        var cnt = 0;
        for (var j = 0; j < bucket.length; j++) if (bucket[j] <= bw) cnt++;
        var rank = cnt / bucket.length * 100.0;
        bbBwPct[i] = Math.round(rank * 10) / 10;
        if (rank <= 20.0) bbState[i] = 'squeeze';
        else if (rank >= 80.0) bbState[i] = 'hot';
      }
    }

    var bbBreakout = new Array(n).fill('');
    for (var i = 20; i < n; i++) {
      if (bbUp[i] === null || bbLo[i] === null) continue;
      var hadSq = false;
      for (var j = Math.max(0, i - 10); j < i; j++) { if (bbState[j] === 'squeeze') { hadSq = true; break; } }
      if (!hadSq) continue;
      if (closes[i] > bbUp[i] && closes[i - 1] <= (bbUp[i - 1] != null ? bbUp[i - 1] : closes[i - 1])) bbBreakout[i] = 'long';
      else if (closes[i] < bbLo[i] && closes[i - 1] >= (bbLo[i - 1] != null ? bbLo[i - 1] : closes[i - 1])) bbBreakout[i] = 'short';
    }

    var out = new Array(n);
    for (var i = 0; i < n; i++) {
      out[i] = {
        time: String(bars[i].time),
        open: _round2(opens[i]),
        high: _round2(highs[i]),
        low: _round2(lows[i]),
        close: _round2(closes[i]),
        volume: Math.round(Number(bars[i].volume || 0)),
        ma5: ma5[i] !== null ? _round2(ma5[i]) : null,
        ma20: ma20[i] !== null ? _round2(ma20[i]) : null,
        pdi: _round2(pdi[i]),
        mdi: _round2(mdi[i]),
        a1: _round2(adx[i]),
        a2: _round2(adxr[i]),
        osc: _round2(osc[i]),
        osc_sig: _round2(oscSig[i]),
        mao: _round2(mao[i]),
        m3bs: _round2(m3bs[i]),
        st_val: _round2(stVal[i]),
        st_bull: !!stBull[i],
        fast_k: _round2(fastK[i]),
        fast_d: _round2(fastD[i]),
        fkd_guard: fkdGuard[i],
        bb_state: bbState[i],
        bb_bw_pct: bbBwPct[i],
        bb_breakout: bbBreakout[i]
      };
    }
    return out;
  }

  function _resample1m(bars1m, minutes) {
    if (minutes <= 1) return bars1m;
    var buckets = {}, order = [];
    for (var i = 0; i < bars1m.length; i++) {
      var b = bars1m[i];
      var ts = b.time;
      if (!ts || ts.length < 16) continue;
      var mm = parseInt(ts.slice(14, 16), 10);
      var mBucket = Math.floor(mm / minutes) * minutes;
      var key = ts.slice(0, 14) + (mBucket < 10 ? '0' + mBucket : '' + mBucket);
      if (!buckets[key]) {
        buckets[key] = { time: key, open: b.open, high: b.high, low: b.low, close: b.close, volume: b.volume || 0 };
        order.push(key);
      } else {
        var cur = buckets[key];
        if (b.high > cur.high) cur.high = b.high;
        if (b.low < cur.low) cur.low = b.low;
        cur.close = b.close;
        cur.volume += (b.volume || 0);
      }
    }
    return order.map(function (k) { return buckets[k]; });
  }

  function _gasConfigured() {
    return GAS_PROXY_URL && GAS_PROXY_URL.indexOf('https://script.google.com/') === 0;
  }

  function _useLocalApi() {
    if (typeof location === 'undefined') return false;
    return (location.hostname === '127.0.0.1' || location.hostname === 'localhost') && !_gasConfigured();
  }

  async function _fetchGunzipText(url) {
    var resp = await fetch(url, { cache: 'no-cache' });
    if (!resp.ok) throw new Error('HTTP ' + resp.status);
    if (typeof DecompressionStream === 'undefined') throw new Error('Browser lacks DecompressionStream');
    var ds = new DecompressionStream('gzip');
    var stream = resp.body.pipeThrough(ds);
    return await new Response(stream).text();
  }

  async function _fetchFuturesHistory(tf, session) {
    var tfKey = tf === '1h' ? '60m' : tf;
    var fname = session === 'day' ? ('TXFR1_day_' + tfKey + '.csv.gz') : ('TXFR1_' + tfKey + '.csv.gz');
    var ckey = 'gh_fut_' + fname;
    var hit = _cget(ckey);
    if (hit) return hit;
    try {
      var text = await _fetchGunzipText(GH_KLINE_BASE + '/' + fname);
      var lines = text.split(/\r?\n/);
      var start = Math.max(1, lines.length - 520);
      var rows = [];
      for (var i = start; i < lines.length; i++) {
        var ln = lines[i];
        if (!ln) continue;
        var p = ln.split(',');
        if (p.length < 5) continue;
        var c = parseFloat(p[4]);
        if (!(c > 0)) continue;
        rows.push({
          time: p[0].slice(0, 16).replace('T', ' '),
          open: parseFloat(p[1]),
          high: parseFloat(p[2]),
          low: parseFloat(p[3]),
          close: c,
          volume: Math.round(parseFloat(p[5] || '0'))
        });
      }
      return _cset(ckey, rows.slice(-500), 300);
    } catch (e) {
      return [];
    }
  }

  async function _fetchGasJson(params) {
    if (!_gasConfigured()) return null;
    var qs = Object.keys(params).map(function (k) {
      return encodeURIComponent(k) + '=' + encodeURIComponent(params[k]);
    }).join('&');
    var r = await fetch(GAS_PROXY_URL + '?' + qs, { cache: 'no-store' });
    if (!r.ok) return null;
    return await r.json();
  }

  async function fetchFutures(tf, session) {
    if (_useLocalApi()) {
      var r = await fetch('/api/futures?tf=' + encodeURIComponent(tf) + '&session=' + encodeURIComponent(session));
      return await r.json();
    }
    var pair = await Promise.all([
      _fetchFuturesHistory(tf, session),
      _fetchGasJson({ op: 'taifex' }).catch(function () { return null; })
    ]);
    var hist = pair[0] || [];
    var liveResObj = pair[1];
    var symName = (liveResObj && liveResObj.name) ? liveResObj.name : '';
    var live1m = (liveResObj && Array.isArray(liveResObj.bars_1m))
      ? liveResObj.bars_1m.map(function (x) {
          return { time: x[0], open: x[1], high: x[2], low: x[3], close: x[4], volume: x[5] || 0 };
        })
      : [];

    var tfMin = { '3m': 3, '5m': 5, '15m': 15, '1h': 60 }[tf] || 5;
    var liveRes = live1m.length ? _resample1m(live1m, tfMin) : [];
    if (session === 'day') liveRes = liveRes.filter(function (b) { return _isDaySession(b.time); });

    var map = {};
    for (var i = 0; i < hist.length; i++) map[hist[i].time] = hist[i];
    for (var j = 0; j < liveRes.length; j++) map[liveRes[j].time] = liveRes[j];
    var keys = Object.keys(map).sort();
    var merged = keys.slice(-360).map(function (k) { return map[k]; });
    var bars = computeIndicators(merged, session === 'all');
    var src = liveRes.length ? ('TAIFEX(' + symName + ')') : (hist.length ? 'GitHub歷史' : '連線中');
    return { tf: tf, session: session, source: src, updated_at: _nowTwStr(), bars: bars };
  }

  async function fetchStock(symbol, tf) {
    if (_useLocalApi()) {
      var r = await fetch('/api/stock?symbol=' + encodeURIComponent(symbol) + '&tf=' + encodeURIComponent(tf));
      return await r.json();
    }
    var sym = String(symbol || '2330').trim().toUpperCase();
    var pair = await Promise.all([
      _fetchGasJson({ op: 'yahoo', symbol: sym, tf: tf }).catch(function () { return null; }),
      _fetchGasJson({ op: 'cnyes', symbol: sym }).catch(function () { return null; })
    ]);
    var yh = pair[0], cn = pair[1];
    var barsRaw = (yh && Array.isArray(yh.bars))
      ? yh.bars.map(function (x) { return { time: x[0], open: x[1], high: x[2], low: x[3], close: x[4], volume: x[5] || 0 }; })
      : [];
    var name = (yh && yh.name) ? yh.name : sym;
    var changePct = null;
    var src = 'Yahoo';
    var live = (cn && cn.live) ? cn.live : null;
    if (live) {
      if (live.name) name = String(live.name);
      if (live.close > 0 && live.prev > 0) changePct = (live.close - live.prev) / live.prev * 100.0;
      if (live.close > 0 && barsRaw.length) {
        var today = _todayTwIso();
        var hi = live.high || live.close, lo = live.low || live.close, op = live.open || live.close;
        var lastB = barsRaw[barsRaw.length - 1];
        if (tf === '1d') {
          if (lastB.time.indexOf(today) === 0) {
            lastB.close = live.close;
            lastB.high = Math.max(lastB.high, hi, live.close);
            lastB.low = Math.min(lastB.low, lo, live.close);
          } else {
            barsRaw.push({ time: today, open: op, high: hi, low: lo, close: live.close, volume: live.vol || 0 });
          }
        } else {
          lastB.close = live.close;
          lastB.high = Math.max(lastB.high, live.close);
          lastB.low = Math.min(lastB.low, live.close);
        }
        src = 'Yahoo+Cnyes';
      }
    }
    if (changePct === null && barsRaw.length >= 2) {
      var lastClose = barsRaw[barsRaw.length - 1].close;
      var refClose = 0;
      if (tf === '15m') {
        var lastDay = String(barsRaw[barsRaw.length - 1].time || '').slice(0, 10);
        for (var bi = barsRaw.length - 2; bi >= 0; bi--) {
          if (String(barsRaw[bi].time || '').slice(0, 10) !== lastDay && barsRaw[bi].close > 0) {
            refClose = barsRaw[bi].close;
            break;
          }
        }
      }
      if (!(refClose > 0)) refClose = barsRaw[barsRaw.length - 2].close;
      if (refClose > 0) changePct = (lastClose - refClose) / refClose * 100.0;
    }

    var bars = computeIndicators(barsRaw, false);
    return {
      symbol: sym,
      name: name,
      change_pct: changePct !== null ? _round2(changePct) : null,
      tf: tf,
      source: src,
      updated_at: _nowTwStr(),
      bars: bars
    };
  }

  async function _loadStaticJson(relPath, ckey) {
    var hit = _cget(ckey);
    if (hit) return hit;
    try {
      var r = await fetch(relPath, { cache: 'force-cache' });
      if (!r.ok) return {};
      return _cset(ckey, await r.json(), 3600);
    } catch (e) {
      return {};
    }
  }

  async function fetchRankings(board) {
    if (_useLocalApi()) {
      var r = await fetch('/api/rankings?board=' + encodeURIComponent(board));
      return await r.json();
    }
    // 優先讀取 GitHub Actions 盤中即時好神通八大排行（dmii-live 分支，0.2 秒秒開）
    try {
      var livePkg = _cget('dmii_live_rankings');
      if (!livePkg) {
        var lr = await fetch(DMII_LIVE_RANKINGS_URL + '?t=' + Math.floor(Date.now() / 30000), { cache: 'no-cache' });
        if (lr.ok) {
          var lj = await lr.json();
          if (lj && lj.boards && lj.boards[board]) {
            livePkg = _cset('dmii_live_rankings', lj, 30);
          }
        }
      }
      if (livePkg && livePkg.boards && livePkg.boards[board]) {
        var bObj = livePkg.boards[board];
        return {
          board: board,
          col_label: bObj.col_label || '指標',
          updated_at: livePkg.updated_at || _nowTwStr(),
          items: bObj.items || []
        };
      }
    } catch (e) {}

    var hitWg = _cget('wantgoo_rows');
    var trio = await Promise.all([
      hitWg ? Promise.resolve(hitWg) : _fetchGasJson({ op: 'wantgoo' }).then(function (j) {
        var rows = (j && Array.isArray(j.rows)) ? j.rows : [];
        if (rows.length) _cset('wantgoo_rows', rows, 25);
        return rows;
      }).catch(function () { return []; }),
      _loadStaticJson('data/dmii/shares_cache.json', 'shares_cache'),
      _loadStaticJson('data/dmii/ref5d_cache.json', 'ref5d_cache'),
      _loadStaticJson('data/dmii/prev_vol_cache.json', 'prev_vol_cache')
    ]);
    var rawRows = trio[0] || [];
    var sharesMap = (trio[1] && trio[1].shares) ? trio[1].shares : (trio[1] || {});
    var ref5dMap = (trio[2] && trio[2].prices) ? trio[2].prices : (trio[2] || {});
    var prevVolMap = (trio[3] && trio[3].volumes) ? trio[3].volumes : (trio[3] || {});
    var cachedRatioMap = (trio[3] && trio[3].vol_ratios) ? trio[3].vol_ratios : {};

    var rows = [];
    for (var i = 0; i < rawRows.length; i++) {
      var x = rawRows[i];
      var code = x[0], name = x[1], close = Number(x[2]), prev = Number(x[3]), vol = Number(x[4]), prevVol = Number(x[5]);
      if (!(close > 0 && prev > 0)) continue;
      var sameAsVol = (!(prevVol > 0) || prevVol === vol);
      var volRatio = 0;
      if (sameAsVol && Number(cachedRatioMap[code] || 0) > 0) {
        volRatio = Number(cachedRatioMap[code]);
      } else {
        if (sameAsVol && Number(prevVolMap[code] || 0) > 0) prevVol = Number(prevVolMap[code]);
        volRatio = prevVol > 0 ? (vol / prevVol) : 0;
      }
      var isEtf = code.indexOf('00') === 0;
      var pct = (close - prev) / prev * 100.0;
      var shares = Number(sharesMap[code] || 0);
      var turnover = shares > 0 ? (vol * 1000.0 / shares * 100.0) : 0;
      var ref5 = Number(ref5dMap[code] || 0);
      var pct5d = ref5 > 0 ? ((close - ref5) / ref5 * 100.0) : null;
      rows.push({ code: code, name: name, is_etf: isEtf, close: close, pct: pct, vol: vol, vol_ratio: volRatio, turnover: turnover, pct_5d: pct5d });
    }

    var colLabels = {
      vol_ratio: '量比', turnover: '周轉率', vol_surge: '張數', etf: '張數',
      strong: '張數', weak: '張數', strong_5d: '5日漲跌', weak_5d: '5日漲跌'
    };
    var filt = [], fmt = function (r) { return Math.round(r.vol).toLocaleString('en-US'); };
    if (board === 'vol_ratio') {
      filt = rows.filter(function (r) { return !r.is_etf && r.vol >= 500 && r.vol_ratio > 0; }).sort(function (a, b) { return b.vol_ratio - a.vol_ratio; });
      fmt = function (r) { return r.vol_ratio.toFixed(2) + 'x'; };
    } else if (board === 'turnover') {
      filt = rows.filter(function (r) { return !r.is_etf && r.turnover > 0; }).sort(function (a, b) { return b.turnover - a.turnover; });
      fmt = function (r) { return r.turnover.toFixed(2) + '%'; };
    } else if (board === 'vol_surge') {
      filt = rows.filter(function (r) { return !r.is_etf && r.vol >= 1000 && r.vol_ratio >= 1.5; }).sort(function (a, b) { return b.vol - a.vol; });
      if (!filt.length) {
        filt = rows.filter(function (r) { return !r.is_etf && r.vol >= 1000 && r.vol_ratio > 1.0; }).sort(function (a, b) { return b.vol_ratio - a.vol_ratio; });
      }
    } else if (board === 'etf') {
      filt = rows.filter(function (r) { return r.is_etf && r.vol >= 500; }).sort(function (a, b) { return Math.abs(b.pct) - Math.abs(a.pct); });
    } else if (board === 'strong') {
      filt = rows.filter(function (r) { return !r.is_etf && r.vol >= 1000; }).sort(function (a, b) { return b.pct - a.pct; });
    } else if (board === 'weak') {
      filt = rows.filter(function (r) { return !r.is_etf && r.vol >= 1000; }).sort(function (a, b) { return a.pct - b.pct; });
    } else if (board === 'strong_5d') {
      filt = rows.filter(function (r) { return !r.is_etf && r.vol >= 500 && r.pct_5d !== null; }).sort(function (a, b) { return b.pct_5d - a.pct_5d; });
      fmt = function (r) { return (r.pct_5d >= 0 ? '+' : '') + r.pct_5d.toFixed(1) + '%'; };
    } else {
      filt = rows.filter(function (r) { return !r.is_etf && r.vol >= 500 && r.pct_5d !== null; }).sort(function (a, b) { return a.pct_5d - b.pct_5d; });
      fmt = function (r) { return (r.pct_5d >= 0 ? '+' : '') + r.pct_5d.toFixed(1) + '%'; };
    }

    var items = filt.slice(0, 40).map(function (r) {
      return {
        code: r.code,
        name: r.name,
        close: r.close.toFixed(2).replace(/\.?0+$/, ''),
        pct: _round2(r.pct),
        metric: fmt(r)
      };
    });
    return { board: board, col_label: colLabels[board] || '指標', updated_at: _nowTwStr(), items: items };
  }
  function _fetchJsonp(url, varName, timeoutMs) {
    return new Promise(function (resolve, reject) {
      if (typeof document === 'undefined') { reject(new Error('no document')); return; }
      var done = false, sc = document.createElement('script');
      var timer = setTimeout(function () { if (done) return; done = true; cleanup(); reject(new Error('jsonp timeout')); }, timeoutMs || 12000);
      function cleanup() { clearTimeout(timer); if (sc.parentNode) sc.parentNode.removeChild(sc); try { delete window[varName]; } catch (e) { window[varName] = undefined; } }
      sc.onload = function () { if (done) return; done = true; var data = window[varName]; cleanup(); resolve(data); };
      sc.onerror = function () { if (done) return; done = true; cleanup(); reject(new Error('jsonp load error')); };
      sc.src = url; document.head.appendChild(sc);
    });
  }

  async function fetchNQ(tf) {
    var varName = '__nq_cb_' + Date.now() + '_' + Math.floor(Math.random() * 10000);
    var url = 'https://stock2.finance.sina.com.cn/futures/api/jsonp.php/var%20' + varName + '=/GlobalFuturesService.getGlobalFuturesMinLine?symbol=NQ&_=' + Date.now();
    var obj = await _fetchJsonp(url, varName, 12000);
    var raw = (obj && Array.isArray(obj.minLine_1d)) ? obj.minLine_1d : [];
    var bars1m = [];
    for (var i = 0; i < raw.length; i++) {
      var r = raw[i];
      if (!Array.isArray(r) || r.length < 6) continue;
      var price = Number(r.length >= 10 ? r[5] : r[1]);
      var ts = String(r[r.length - 1] || '').slice(0, 16);
      if (!(price > 0) || ts.length < 16) continue;
      if (bars1m.length && bars1m[bars1m.length - 1].time === ts) {
        var last = bars1m[bars1m.length - 1];
        last.high = Math.max(last.high, price); last.low = Math.min(last.low, price); last.close = price;
      } else {
        bars1m.push({ time: ts, open: price, high: price, low: price, close: price, volume: 0 });
      }
    }
    var tfMin = { '3m': 3, '5m': 5, '15m': 15, '60m': 60, '1h': 60 }[tf] || 5;
    var res = bars1m.length ? _resample1m(bars1m, tfMin) : [];
    var bars = computeIndicators(res.slice(-360), false);
    return { tf: tf, session: 'all', source: bars.length ? 'NQ即時' : '連線中', updated_at: _nowTwStr(), bars: bars };
  }

  global.DMIIEngine = {
    fetchNQ: fetchNQ,
    computeIndicators: computeIndicators,
    fetchFutures: fetchFutures,
    fetchStock: fetchStock,
    fetchRankings: fetchRankings
  };
})(typeof window !== 'undefined' ? window : globalThis);
