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
  var TAIFEX_LIVE_BRIDGE_URL = 'https://raw.githubusercontent.com/xswcde12345-byte/mystery-levels/dmii-live/taifex_1m.json';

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

  function _rma(vals, period) {
    if (!vals.length) return [];
    var alpha = 1.0 / period;
    var out = [vals[0]];
    for (var i = 1; i < vals.length; i++) {
      out.push(alpha * vals[i] + (1.0 - alpha) * out[i - 1]);
    }
    return out;
  }

  function _isDaySession(tsStr) {
    if (!tsStr || tsStr.length < 16) return true;
    var hhmm = tsStr.slice(11, 16);
    return hhmm >= '08:45' && hhmm <= '13:45';
  }

  // 指標核心 1 比 1 對齊本機 dmii_overlay.py compute_dmii（2026-12-31 統一）
  // DMII EMA(11,11)、OSC SIG EMA5、M3BS=MA3-BBI、ST(10,2.5,Wilder RMA)、
  // FastKD(5,3) Fast%D=SMA3、布林帶寬 pct<=25 壓縮 / >=85 過熱。
  function computeIndicators(bars, splitBwSession) {
    if (!Array.isArray(bars) || !bars.length) return [];
    var cleanBars = [];
    for (var ci = 0; ci < bars.length; ci++) {
      var cb = bars[ci];
      if (!cb) continue;
      var cc = Number(cb.close);
      if (!Number.isFinite(cc) || cc <= 0) continue;
      var co = Number(cb.open); if (!Number.isFinite(co) || co <= 0) co = cc;
      var ch = Number(cb.high); if (!Number.isFinite(ch) || ch <= 0) ch = Math.max(co, cc);
      var cl = Number(cb.low); if (!Number.isFinite(cl) || cl <= 0) cl = Math.min(co, cc);
      ch = Math.max(ch, co, cc);
      cl = Math.min(cl, co, cc);
      cleanBars.push({ time: String(cb.time || ''), open: co, high: ch, low: cl, close: cc, volume: Number(cb.volume || 0) });
    }
    bars = cleanBars;
    var n = bars.length;
    if (!n) return [];
    var opens = bars.map(function (b) { return b.open; });
    var highs = bars.map(function (b) { return b.high; });
    var lows = bars.map(function (b) { return b.low; });
    var closes = bars.map(function (b) { return b.close; });
    var gmmaFastP = [3, 5, 8, 10, 12, 15];
    var gmmaSlowP = [30, 35, 40, 45, 50, 60];
    var gmmaFastSeries = gmmaFastP.map(function (p) { return _ema(closes, p); });
    var gmmaSlowSeries = gmmaSlowP.map(function (p) { return _ema(closes, p); });

    // 1) DMII (N=11, MM=11)：TR/DMP/DMM 用 EMA11，ADX/ADXR 用 EMA11
    var trRaw = new Array(n), dmpRaw = new Array(n), dmmRaw = new Array(n);
    for (var i = 0; i < n; i++) {
      if (i === 0) {
        trRaw[i] = highs[i] - lows[i];
        dmpRaw[i] = 0;
        dmmRaw[i] = 0;
      } else {
        trRaw[i] = Math.max(highs[i] - lows[i],
          Math.abs(highs[i] - closes[i - 1]), Math.abs(lows[i] - closes[i - 1]));
        var hd = highs[i] - highs[i - 1];
        var ld = lows[i - 1] - lows[i];
        dmpRaw[i] = (hd > 0 && hd > ld) ? hd : 0;
        dmmRaw[i] = (ld > 0 && ld > hd) ? ld : 0;
      }
    }
    var tr1 = _ema(trRaw, 11), dmp = _ema(dmpRaw, 11), dmm = _ema(dmmRaw, 11);
    var pdi = new Array(n), mdi = new Array(n), dx = new Array(n);
    for (var i = 0; i < n; i++) {
      if (tr1[i] > 0) {
        pdi[i] = dmp[i] * 100.0 / tr1[i];
        mdi[i] = dmm[i] * 100.0 / tr1[i];
      } else {
        pdi[i] = 0;
        mdi[i] = 0;
      }
      var denom = mdi[i] + pdi[i];
      dx[i] = denom > 0 ? Math.abs(mdi[i] - pdi[i]) / denom * 100.0 : 0;
    }
    var adx = _ema(dx, 11);
    var adxr = _ema(adx, 11);

    // 2) DMII_OSC & Signal (EMA 5)
    var osc = pdi.map(function (v, idx) { return v - mdi[idx]; });
    var oscSig = _ema(osc, 5);

    // 3) MAO(5,20) + M3BS = MA3 - BBI(3,6,12,24)，暖機不足為 0
    var ma3 = _sma(closes, 3), ma5 = _sma(closes, 5), ma6 = _sma(closes, 6);
    var ma12 = _sma(closes, 12), ma20 = _sma(closes, 20), ma24 = _sma(closes, 24);
    var mao = new Array(n).fill(0), m3bs = new Array(n).fill(0);
    for (var i = 0; i < n; i++) {
      mao[i] = (ma5[i] !== null && ma20[i] !== null) ? ma5[i] - ma20[i] : 0;
      if (ma3[i] !== null && ma6[i] !== null && ma12[i] !== null && ma24[i] !== null) {
        m3bs[i] = ma3[i] - (ma3[i] + ma6[i] + ma12[i] + ma24[i]) / 4.0;
      }
    }

    // 4) FastKD(5, 3)：Fast%K 5根 RSV，Fast%D = SMA(Fast%K,3)，暖機用 Fast%K
    var fastK = new Array(n), fastD = new Array(n);
    for (var i = 0; i < n; i++) {
      var w0 = Math.max(0, i - 4);
      var hh = highs[w0], ll = lows[w0];
      for (var j = w0 + 1; j <= i; j++) {
        if (highs[j] > hh) hh = highs[j];
        if (lows[j] < ll) ll = lows[j];
      }
      var span = hh - ll;
      var fk = span > 0 ? (closes[i] - ll) / span * 100.0 : 0;
      fastK[i] = Math.max(0, Math.min(100, fk));
    }
    var fastDRaw = _sma(fastK, 3);
    for (var i = 0; i < n; i++) fastD[i] = fastDRaw[i] !== null ? fastDRaw[i] : fastK[i];

    // 5) SuperTrend(10, 2.5)，ATR 用 Wilder RMA10
    var stAtr = _rma(trRaw, 10), stM = 2.5;
    var upper = new Array(n), lower = new Array(n);
    var stVal = new Array(n), stBull = new Array(n);
    for (var i = 0; i < n; i++) {
      var midP = (highs[i] + lows[i]) * 0.5;
      var bu = midP + stM * stAtr[i], bl = midP - stM * stAtr[i];
      if (i === 0) {
        upper[i] = bu; lower[i] = bl; stBull[i] = true; stVal[i] = bl;
      } else {
        upper[i] = (bu < upper[i - 1] || closes[i - 1] > upper[i - 1]) ? bu : upper[i - 1];
        lower[i] = (bl > lower[i - 1] || closes[i - 1] < lower[i - 1]) ? bl : lower[i - 1];
        if (stBull[i - 1]) stBull[i] = closes[i] < lower[i] ? false : true;
        else stBull[i] = closes[i] > upper[i] ? true : false;
        stVal[i] = stBull[i] ? lower[i] : upper[i];
      }
    }

    // 6) 布林帶寬 (20, 2.0, ddof=0)，近100根 pct<=25 壓縮 / >=85 過熱
    var bbBw = new Array(n).fill(null);
    for (var i = 19; i < n; i++) {
      var sum = 0;
      for (var j = i - 19; j <= i; j++) sum += closes[j];
      var mean = sum / 20.0;
      if (mean > 0) {
        var vsum = 0;
        for (var j = i - 19; j <= i; j++) { var d = closes[j] - mean; vsum += d * d; }
        bbBw[i] = 4.0 * Math.sqrt(vsum / 20.0) / mean * 100.0;
      }
    }

    var out = new Array(n);
    var dayHist = [], nightHist = [], allHist = [];
    var lastSqIdx = -999, lastSqIsDay = null, lastBoSqIdx = -999;
    for (var i = 0; i < n; i++) {
      // FastKD 防呆（對齊本機：金叉/死叉 + ST + 紅黑K + OSC 是否擴大）
      var curOsc = osc[i], prevOsc = i > 0 ? osc[i - 1] : curOsc;
      var curK = fastK[i], curD = fastD[i];
      var prevK = i > 0 ? fastK[i - 1] : curK;
      var prevD = i > 0 ? fastD[i - 1] : curD;
      var oscGreenExpanding = curOsc < 0 && i > 0 && curOsc <= prevOsc;
      var oscRedExpanding = curOsc > 0 && i > 0 && curOsc >= prevOsc;
      var kdGoldLow = i > 0 && prevK <= prevD && curK > curD && Math.min(prevK, curK) < 40;
      var kdDeadHigh = i > 0 && prevK >= prevD && curK < curD && Math.max(prevK, curK) > 60;
      var fkdGuard = '';
      if (kdGoldLow && stBull[i] && closes[i] > opens[i] && !oscGreenExpanding) fkdGuard = 'bull_ok';
      else if (kdDeadHigh && !stBull[i] && closes[i] < opens[i] && !oscRedExpanding) fkdGuard = 'bear_ok';
      else if ((curK < 20 || kdGoldLow) && oscGreenExpanding) fkdGuard = 'os_trap';
      else if ((curK > 80 || kdDeadHigh) && oscRedExpanding) fkdGuard = 'ob_trap';

      var isDay = _isDaySession(String(bars[i].time || ''));
      var bwPct = null, bbState = '';
      if (bbBw[i] !== null) {
        var hist = splitBwSession ? (isDay ? dayHist : nightHist) : allHist;
        hist.push(bbBw[i]);
        var win = hist.slice(-100);
        if (win.length >= 20) {
          var cnt = 0;
          for (var j = 0; j < win.length; j++) if (win[j] <= bbBw[i]) cnt++;
          bwPct = cnt / win.length * 100.0;
          if (bwPct <= 25.0) bbState = 'squeeze';
          else if (bwPct >= 85.0) bbState = 'hot';
        }
      }
      if (bbState === 'squeeze') { lastSqIdx = i; lastSqIsDay = isDay; }
      var bbBreakout = '';
      if (bbState === '' && lastSqIsDay === isDay &&
          i - lastSqIdx > 0 && i - lastSqIdx <= 6 && lastBoSqIdx !== lastSqIdx) {
        var stFlipBull = i > 0 && stBull[i] && !stBull[i - 1];
        var stFlipBear = i > 0 && !stBull[i] && stBull[i - 1];
        if (stFlipBull || fkdGuard === 'bull_ok') { bbBreakout = 'long'; lastBoSqIdx = lastSqIdx; }
        else if (stFlipBear || fkdGuard === 'bear_ok') { bbBreakout = 'short'; lastBoSqIdx = lastSqIdx; }
      }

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
        bull: pdi[i] >= mdi[i],
        osc: _round2(osc[i]),
        osc_sig: _round2(oscSig[i]),
        mao: _round2(mao[i]),
        m3bs: _round2(m3bs[i]),
        st_val: _round2(stVal[i]),
        st_bull: !!stBull[i],
        fast_k: _round2(fastK[i]),
        fast_d: _round2(fastD[i]),
        fkd_guard: fkdGuard,
        bb_bw: bbBw[i] !== null ? _round2(bbBw[i]) : null,
        bb_state: bbState,
        bb_bw_pct: bwPct !== null ? Math.round(bwPct * 10) / 10 : null,
        bb_breakout: bbBreakout,
        gmma_fast: gmmaFastSeries.map(function (s) { return _round2(s[i]); }),
        gmma_slow: gmmaSlowSeries.map(function (s) { return _round2(s[i]); }),
        _raw: {
          close: closes[i],
          ma20: ma20[i],
          pdi: pdi[i],
          mdi: mdi[i],
          a1: adx[i],
          osc: osc[i]
        },
        gmma_state: (function () {
          var fMin = Infinity, fMax = -Infinity, sMin = Infinity, sMax = -Infinity;
          for (var g = 0; g < gmmaFastSeries.length; g++) { var v = gmmaFastSeries[g][i]; if (v < fMin) fMin = v; if (v > fMax) fMax = v; }
          for (var g = 0; g < gmmaSlowSeries.length; g++) { var v = gmmaSlowSeries[g][i]; if (v < sMin) sMin = v; if (v > sMax) sMax = v; }
          if (fMin > sMax) return 'bull';
          if (fMax < sMin) return 'bear';
          return 'tangle';
        })()
      };
    }
    return out;
  }

  function _normTs(s) {
    var str = String(s || '').trim().replace('T', ' ').replace(/\//g, '-');
    if (str.length >= 16) return str.slice(0, 16);
    if (str.length >= 10) return str.slice(0, 10);
    return '';
  }

  function _canOverwriteTs(curTs, newTs) {
    if (curTs && !newTs) return false; // 缺 last_ts 不得覆寫有戳者
    if (curTs && newTs && newTs < curTs) return false; // 較舊不得覆寫較新
    return true;
  }

  function _sanitizeRawBar(b) {
    if (!b || !b.time) return null;
    var t = _normTs(b.time);
    if (!t) return null;
    var c = Number(b.close);
    if (!Number.isFinite(c) || c <= 0) return null;
    var o = Number(b.open); if (!Number.isFinite(o) || o <= 0) o = c;
    var h = Number(b.high); if (!Number.isFinite(h) || h <= 0) h = Math.max(o, c);
    var l = Number(b.low); if (!Number.isFinite(l) || l <= 0) l = Math.min(o, c);
    h = Math.max(h, o, c);
    l = Math.min(l, o, c);
    var v = Number(b.volume || 0);
    if (!Number.isFinite(v) || v < 0) v = 0;
    return { time: t, open: o, high: h, low: l, close: c, volume: v, last_ts: _normTs(b.last_ts) };
  }

  function _barEndToStart(ts) {
    var d = new Date(ts.slice(0, 10) + 'T' + ts.slice(11, 16) + ':00Z');
    d.setUTCMinutes(d.getUTCMinutes() - 1);
    return d.toISOString().slice(0, 16).replace('T', ' ');
  }

  function _resample1m(bars1m, minutes) {
    if (minutes <= 1) return bars1m;
    var buckets = {}, order = [];
    for (var i = 0; i < bars1m.length; i++) {
      var b = bars1m[i];
      var ts = b.time;
      if (!ts || ts.length < 16) continue;
      // 期交所/GAS 1分K 時間戳為 Bar END，先減 1 分鐘對齊 Bar START（同本機 dmii_overlay.py）
      var start = _barEndToStart(ts);
      var hh = parseInt(start.slice(11, 13), 10);
      var mm = parseInt(start.slice(14, 16), 10);
      var key;
      if (minutes === 60 && (hh * 60 + mm) >= (8 * 60 + 45) && (hh * 60 + mm) < (13 * 60 + 45)) {
        // 日盤 60m 對齊 Shioaji CSV 桶位：08:45 / 09:45 / 10:45 / 11:45 / 12:45
        var bMins = (8 * 60 + 45) + Math.floor(((hh * 60 + mm) - (8 * 60 + 45)) / 60) * 60;
        var bh = Math.floor(bMins / 60), bm = bMins % 60;
        key = start.slice(0, 11) + (bh < 10 ? '0' + bh : '' + bh) + ':' + (bm < 10 ? '0' + bm : '' + bm);
      } else {
        var mBucket = Math.floor(mm / minutes) * minutes;
        key = start.slice(0, 14) + (mBucket < 10 ? '0' + mBucket : '' + mBucket);
      }
      if (!buckets[key]) {
        buckets[key] = { time: key, open: b.open, high: b.high, low: b.low, close: b.close, volume: b.volume || 0, last_ts: _normTs(start) };
        order.push(key);
      } else {
        var cur = buckets[key];
        if (b.high > cur.high) cur.high = b.high;
        if (b.low < cur.low) cur.low = b.low;
        cur.close = b.close;
        cur.volume += (b.volume || 0);
        var stNorm = _normTs(start);
        if (stNorm && stNorm >= (cur.last_ts || '')) cur.last_ts = stNorm;
      }
    }
    order.sort();
    return order.map(function (k) { return buckets[k]; });
  }

  // 台灣期貨／台股平日休市日（證交所／期交所公告，2026 年底～2027 年底，每年需更新）
  var TW_HOLIDAYS = {
    '2026-12-25': 1,
    '2027-01-01': 1,
    '2027-02-02': 1, '2027-02-03': 1, '2027-02-04': 1, '2027-02-05': 1,
    '2027-02-08': 1, '2027-02-09': 1, '2027-02-10': 1,
    '2027-03-01': 1,
    '2027-04-05': 1, '2027-04-06': 1, '2027-04-30': 1,
    '2027-06-09': 1,
    '2027-09-15': 1, '2027-09-28': 1,
    '2027-10-11': 1, '2027-10-25': 1,
    '2027-12-24': 1, '2027-12-31': 1
  };

  function _isTwTradingDate(dtObj) {
    var wd = dtObj.getUTCDay();
    if (wd === 0 || wd === 6) return false;
    return !TW_HOLIDAYS[dtObj.toISOString().slice(0, 10)];
  }

  // 日線聚合：日盤以日曆日為一根；全盤以交易日為一根
  // （15:00 後的夜盤與休市日凌晨歸入下一個交易日，自動跳過週末與國定假日）
  function _tradingDate(ts, session) {
    var d = String(ts).slice(0, 10);
    if (session !== 'all') return d;
    var hh = parseInt(String(ts).slice(11, 13), 10);
    var dt = new Date(d + 'T00:00:00Z');
    if (hh >= 15) dt.setUTCDate(dt.getUTCDate() + 1);
    while (!_isTwTradingDate(dt)) dt.setUTCDate(dt.getUTCDate() + 1);
    return dt.toISOString().slice(0, 10);
  }

  function _aggregateDaily(bars, session) {
    var buckets = {}, order = [];
    for (var i = 0; i < bars.length; i++) {
      var b = bars[i];
      if (!b.time || String(b.time).length < 10) continue;
      var key = _tradingDate(b.time, session);
      if (!buckets[key]) {
        buckets[key] = { time: key, open: b.open, high: b.high, low: b.low, close: b.close, volume: b.volume || 0, last_ts: _normTs(b.time) };
        order.push(key);
      } else {
        var cur = buckets[key];
        if (b.high > cur.high) cur.high = b.high;
        if (b.low < cur.low) cur.low = b.low;
        cur.close = b.close;
        cur.volume += (b.volume || 0);
        var btNorm = _normTs(b.time);
        if (btNorm && btNorm >= (cur.last_ts || '')) cur.last_ts = btNorm;
      }
    }
    order.sort();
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
    var tfKey = (tf === '1h' || tf === '1d') ? '60m' : tf;
    var fname = session === 'day' ? ('TXFR1_day_' + tfKey + '.csv.gz') : ('TXFR1_' + tfKey + '.csv.gz');
    var ckey = 'gh_fut_' + fname + (tf === '1d' ? '_daily' : '');
    var hit = _cget(ckey);
    if (hit) return hit;
    try {
      var text = await _fetchGunzipText(GH_KLINE_BASE + '/' + fname);
      var lines = text.split(/\r?\n/);
      var start = tf === '1d' ? 1 : Math.max(1, lines.length - 720);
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
      if (tf === '1d') rows = _aggregateDaily(rows, session);
      return _cset(ckey, rows.slice(-700), 300);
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

  function _mergeLayers(tf, layers) {
    var map = {};
    for (var l = 0; l < layers.length; l++) {
      var arr = layers[l] || [];
      for (var i = 0; i < arr.length; i++) {
        var b = _sanitizeRawBar(arr[i]);
        if (!b) continue;
        var key = tf === '1d' ? b.time.slice(0, 10) : b.time;
        b.time = key;
        var prev = map[key];
        if (prev) {
          var prevTs = _normTs(prev.last_ts);
          var curTs = _normTs(b.last_ts);
          // 全週期統一套用嚴格 last_ts 防倒退裁決（OHLC 與 volume 同套）
          if (!_canOverwriteTs(prevTs, curTs)) continue;
          if (tf === '1d') {
            map[key] = {
              time: key,
              open: prev.open,
              high: Math.max(prev.high, b.high),
              low: Math.min(prev.low, b.low),
              close: b.close,
              volume: Math.max(prev.volume || 0, b.volume || 0),
              last_ts: curTs || prevTs
            };
          } else {
            map[key] = {
              time: key, open: b.open, high: b.high, low: b.low,
              close: b.close, volume: b.volume || 0,
              last_ts: curTs || prevTs
            };
          }
        } else {
          map[key] = b;
        }
      }
    }
    var keys = Object.keys(map).sort();
    return keys.map(function (k) { return map[k]; });
  }

  function _loadFutLocalCache(tf, session) {
    if (typeof localStorage === 'undefined') return [];
    try {
      var v4Key = 'dmii_fut_v4_' + tf + '_' + session;
      var raw = localStorage.getItem(v4Key);
      var migrated = false;
      if (!raw) {
        // 自動遷移舊版 dmii_fut_v3_ 快取並清理舊鍵，避免無 last_ts 舊快取殘留
        var legacyKey = 'dmii_fut_v3_' + tf + '_' + session;
        raw = localStorage.getItem(legacyKey);
        if (raw) {
          migrated = true;
          try { localStorage.removeItem(legacyKey); } catch (e0) {}
        }
      }
      if (!raw) return [];
      var obj = JSON.parse(raw);
      if (!obj || !Array.isArray(obj.bars) || (Date.now() - Number(obj.ts || 0)) > 14 * 86400 * 1000) {
        try { localStorage.removeItem(v4Key); } catch (e1) {}
        return [];
      }
      // 不拿存檔時間偽造 bar 的 last_ts，僅逐根驗證 OHLC 合法性
      var out = [];
      for (var i = 0; i < obj.bars.length; i++) {
        var sb = _sanitizeRawBar(obj.bars[i]);
        if (sb) out.push(sb);
      }
      if (migrated && out.length) {
        try { localStorage.setItem(v4Key, JSON.stringify({ v: 4, ts: Number(obj.ts || Date.now()), bars: out.slice(-240) })); } catch (e2) {}
      }
      return out;
    } catch (e) {
      return [];
    }
  }

  function _saveFutLocalCache(tf, session, bars) {
    if (typeof localStorage === 'undefined' || !bars || !bars.length) return;
    try {
      var prev = _loadFutLocalCache(tf, session);
      var merged = _mergeLayers(tf, [prev, bars]).slice(-240);
      localStorage.setItem('dmii_fut_v4_' + tf + '_' + session, JSON.stringify({ v: 4, ts: Date.now(), bars: merged }));
    } catch (e) {}
  }

  async function _fetchTaifexLiveBridge() {
    var hit = _cget('taifex_bridge_1m');
    if (hit) return hit;
    try {
      var r = await fetch(TAIFEX_LIVE_BRIDGE_URL + '?t=' + Math.floor(Date.now() / 60000), { cache: 'no-cache' });
      if (!r.ok) return null;
      var j = await r.json();
      if (j && Array.isArray(j.bars_1m) && j.bars_1m.length) {
        return _cset('taifex_bridge_1m', j, 60);
      }
    } catch (e) {}
    return null;
  }

  async function fetchFutures(tf, session) {
    if (_useLocalApi()) {
      var r = await fetch('/api/futures?tf=' + encodeURIComponent(tf) + '&session=' + encodeURIComponent(session));
      return await r.json();
    }
    var trio = await Promise.all([
      _fetchFuturesHistory(tf, session),
      _fetchTaifexLiveBridge().catch(function () { return null; }),
      _fetchGasJson({ op: 'taifex' }).catch(function () { return null; })
    ]);
    var hist = trio[0] || [];
    var bridgeObj = trio[1];
    var liveResObj = trio[2];
    var symName = (liveResObj && liveResObj.name) ? liveResObj.name : ((bridgeObj && bridgeObj.name) ? bridgeObj.name : '');

    // 合併雙盤 1 分 K 橋接快照（含日盤＋前一夜盤）與 GAS 15 秒即時 1 分 K（含結算換月合約保護與 null 過濾）
    var live1mMap = {};
    var bridgeSid = String((bridgeObj && (bridgeObj.symbol_id || bridgeObj.symbol)) || '');
    var gasSid = String((liveResObj && (liveResObj.symbol_id || liveResObj.symbol)) || '');
    var isContractSwitch = !!(bridgeSid && gasSid && bridgeSid !== gasSid);
    var bridgeArr = (bridgeObj && Array.isArray(bridgeObj.bars_1m)) ? bridgeObj.bars_1m : [];
    for (var bi = 0; bi < bridgeArr.length; bi++) {
      var bx = bridgeArr[bi];
      if (!Array.isArray(bx) || bx.length < 5 || !bx[0]) continue;
      var sb1 = _sanitizeRawBar({ time: bx[0], open: bx[1], high: bx[2], low: bx[3], close: bx[4], volume: bx[5] || 0 });
      if (sb1) live1mMap[sb1.time] = sb1;
    }
    var gasArr = (liveResObj && Array.isArray(liveResObj.bars_1m)) ? liveResObj.bars_1m : [];
    for (var gi = 0; gi < gasArr.length; gi++) {
      var gx = gasArr[gi];
      if (!Array.isArray(gx) || gx.length < 5 || !gx[0]) continue;
      var sb2 = _sanitizeRawBar({ time: gx[0], open: gx[1], high: gx[2], low: gx[3], close: gx[4], volume: gx[5] || 0 });
      if (!sb2) continue;
      if (isContractSwitch && live1mMap[sb2.time]) continue; // 合約不同時不覆寫舊合約同時間戳歷史
      live1mMap[sb2.time] = sb2;
    }
    var live1mKeys = Object.keys(live1mMap).sort();
    var live1m = live1mKeys.map(function (k) { return live1mMap[k]; });

    var tfMin = { '3m': 3, '5m': 5, '15m': 15, '1h': 60, '60m': 60 }[tf] || 5;
    var liveRes;
    if (tf === '1d') {
      var start1m = live1m.map(function (b) {
        return { time: _barEndToStart(b.time), open: b.open, high: b.high, low: b.low, close: b.close, volume: b.volume || 0 };
      });
      var liveSrc = session === 'day'
        ? start1m.filter(function (b) { return _isDaySession(b.time); })
        : start1m;
      liveRes = liveSrc.length ? _aggregateDaily(liveSrc, session) : [];
    } else {
      liveRes = live1m.length ? _resample1m(live1m, tfMin) : [];
      if (session === 'day') liveRes = liveRes.filter(function (b) { return _isDaySession(b.time); });
    }

    var localCache = _loadFutLocalCache(tf, session);
    if (liveRes.length) _saveFutLocalCache(tf, session, liveRes);

    // 三層無縫合併：GitHub 歷史 → localStorage 跨盤快取 → 雙盤即時合併
    var merged = _mergeLayers(tf, [hist, localCache, liveRes]).slice(-600);
    var bars = computeIndicators(merged, tf !== '1d' && session === 'all');
    var src = gasArr.length ? ('TAIFEX(' + symName + ')') : (bridgeArr.length ? ('TAIFEX快照(' + symName + ')') : (hist.length ? 'GitHub歷史' : '連線中'));
    return { tf: tf, session: session, source: src, updated_at: _nowTwStr(), bars: bars };
  }

  function _loadStockLocalCache(sym, tf) {
    if (typeof localStorage === 'undefined') return [];
    try {
      var v2Key = 'dmii_stk_v2_' + sym + '_' + tf;
      var raw = localStorage.getItem(v2Key);
      var migrated = false;
      if (!raw) {
        // 自動遷移舊版 dmii_stk_v1_ 快取並正規化 15m/1w 殘留尾棒後移除舊鍵
        var legacyKey = 'dmii_stk_v1_' + sym + '_' + tf;
        raw = localStorage.getItem(legacyKey);
        if (raw) {
          migrated = true;
          try { localStorage.removeItem(legacyKey); } catch (e0) {}
        }
      }
      if (!raw) return [];
      var obj = JSON.parse(raw);
      if (!obj || !Array.isArray(obj.bars) || (Date.now() - Number(obj.ts || 0)) > 14 * 86400 * 1000) {
        try { localStorage.removeItem(v2Key); } catch (e1) {}
        return [];
      }
      var out = [];
      for (var i = 0; i < obj.bars.length; i++) {
        var sb = _sanitizeRawBar(obj.bars[i]);
        if (sb) out.push(sb);
      }
      if (migrated && out.length) {
        if (tf === '15m') out = _normalizeStock15m(out);
        else if (tf === '1w') out = _normalizeStockWeekly(out);
        try { localStorage.setItem(v2Key, JSON.stringify({ v: 2, ts: Number(obj.ts || Date.now()), bars: out.slice(-360) })); } catch (e2) {}
      }
      return out;
    } catch (e) { return []; }
  }

  function _saveStockLocalCache(sym, tf, bars) {
    if (typeof localStorage === 'undefined' || !bars || !bars.length) return;
    try {
      var prev = _loadStockLocalCache(sym, tf);
      var merged = _mergeLayers(tf === '1d' || tf === '1w' ? '1d' : tf, [prev, bars]).slice(-360);
      localStorage.setItem('dmii_stk_v2_' + sym + '_' + tf, JSON.stringify({ v: 2, ts: Date.now(), bars: merged }));
    } catch (e) {}
  }

  function _normalizeStock15m(bars) {
    // 合併 Yahoo 每天收盤 13:30 零量尾棒至當日 13:15，對齊筆電版與鉅亨網（每日 18 根 09:00~13:15）
    var map = {}, order = [];
    for (var i = 0; i < bars.length; i++) {
      var b = bars[i];
      if (!b || !b.time) continue;
      var t = String(b.time);
      if (t.length >= 16 && t.slice(11, 16) >= '13:30') {
        t = t.slice(0, 11) + '13:15';
      }
      var cur = map[t];
      if (!cur) {
        map[t] = { time: t, open: b.open, high: b.high, low: b.low, close: b.close, volume: b.volume || 0 };
        order.push(t);
      } else {
        cur.high = Math.max(cur.high, b.high);
        cur.low = Math.min(cur.low, b.low);
        cur.close = b.close;
        cur.volume = (cur.volume || 0) + (b.volume || 0);
      }
    }
    order.sort();
    return order.map(function (k) { return map[k]; });
  }

  function _weekMondayIso(dateStr) {
    var d = new Date(String(dateStr).slice(0, 10) + 'T00:00:00Z');
    var wd = d.getUTCDay(); // 0=Sun..6=Sat
    var delta = wd === 0 ? -6 : (1 - wd);
    d.setUTCDate(d.getUTCDate() + delta);
    return d.toISOString().slice(0, 10);
  }

  function _normalizeStockWeekly(bars) {
    // 合併 Yahoo 1wk 同週分裂的兩根週 K（例如本週一與當日分開）為單一週 K
    var map = {}, order = [];
    for (var i = 0; i < bars.length; i++) {
      var b = bars[i];
      if (!b || !b.time) continue;
      var wk = _weekMondayIso(b.time);
      var cur = map[wk];
      if (!cur) {
        map[wk] = { time: String(b.time).slice(0, 10), open: b.open, high: b.high, low: b.low, close: b.close, volume: b.volume || 0 };
        order.push(wk);
      } else {
        cur.time = String(b.time).slice(0, 10);
        cur.high = Math.max(cur.high, b.high);
        cur.low = Math.min(cur.low, b.low);
        cur.close = b.close;
        cur.volume = (cur.volume || 0) + (b.volume || 0);
      }
    }
    order.sort();
    return order.map(function (k) { return map[k]; });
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
    var barsRaw = [];
    if (yh && Array.isArray(yh.bars)) {
      for (var yi = 0; yi < yh.bars.length; yi++) {
        var x = yh.bars[yi];
        if (!Array.isArray(x) || x.length < 5 || !x[0]) continue;
        var sb = _sanitizeRawBar({ time: x[0], open: x[1], high: x[2], low: x[3], close: x[4], volume: x[5] || 0 });
        if (sb) barsRaw.push(sb);
      }
    }
    if (tf === '15m' && barsRaw.length) barsRaw = _normalizeStock15m(barsRaw);
    if (tf === '1w' && barsRaw.length) barsRaw = _normalizeStockWeekly(barsRaw);

    // 合併瀏覽器 14 天跨日快取，避免 Yahoo 偶發漏檔或逾時造成斷層／空白
    var cachedStk = _loadStockLocalCache(sym, tf);
    if (barsRaw.length) {
      barsRaw = _mergeLayers(tf === '1d' || tf === '1w' ? '1d' : tf, [cachedStk, barsRaw]).slice(-360);
      if (tf === '1w') barsRaw = _normalizeStockWeekly(barsRaw);
      _saveStockLocalCache(sym, tf, barsRaw);
    } else if (cachedStk.length) {
      barsRaw = cachedStk.slice(-360);
    }

    var name = (yh && yh.name) ? yh.name : sym;
    var changePct = null;
    var src = (yh && Array.isArray(yh.bars) && yh.bars.length) ? 'Yahoo' : (barsRaw.length ? '快取底圖' : 'Yahoo');
    var live = (cn && cn.live) ? cn.live : null;
    if (live) {
      if (live.name) name = String(live.name);
      if (live.close > 0 && live.prev > 0) changePct = (live.close - live.prev) / live.prev * 100.0;
      if (live.close > 0 && barsRaw.length) {
        var today = _todayTwIso();
        var isHolidayOrWeekend = !_isTwTradingDate(new Date(today + 'T00:00:00Z'));
        var nowHm = _nowTwStr().slice(0, 5);
        var hi = live.high || live.close, lo = live.low || live.close, op = live.open || live.close;
        var lastB = barsRaw[barsRaw.length - 1];
        var liveVolShares = (live.vol > 0) ? Math.round(Number(live.vol) * 1000) : 0;
        if (tf === '1d') {
          if (lastB.time.indexOf(today) === 0) {
            lastB.close = live.close;
            lastB.high = Math.max(lastB.high, hi, live.close);
            lastB.low = Math.min(lastB.low, lo, live.close);
            if (liveVolShares > 0) lastB.volume = Math.max(lastB.volume || 0, liveVolShares);
          } else if (!isHolidayOrWeekend && nowHm >= '09:00') {
            barsRaw.push({ time: today, open: op, high: hi, low: lo, close: live.close, volume: liveVolShares });
          }
        } else if (tf === '1w') {
          if (_weekMondayIso(lastB.time) === _weekMondayIso(today)) {
            lastB.close = live.close;
            lastB.high = Math.max(lastB.high, hi, live.close);
            lastB.low = Math.min(lastB.low, lo, live.close);
          } else if (!isHolidayOrWeekend && nowHm >= '09:00') {
            barsRaw.push({ time: today, open: op, high: hi, low: lo, close: live.close, volume: liveVolShares });
          }
        } else if (!isHolidayOrWeekend && nowHm >= '09:00') {
          var hNum = parseInt(nowHm.slice(0, 2), 10);
          var mNum = parseInt(nowHm.slice(3, 5), 10);
          var bHm = (hNum * 60 + mNum >= 13 * 60 + 30)
            ? '13:15'
            : ((hNum < 10 ? '0' + hNum : '' + hNum) + ':' + (Math.floor(mNum / 15) * 15 < 10 ? '0' + (Math.floor(mNum / 15) * 15) : '' + (Math.floor(mNum / 15) * 15)));
          var bKey = today + ' ' + bHm;
          if (lastB.time === bKey || (lastB.time.indexOf(today) === 0 && bHm === '13:15' && lastB.time.slice(11, 16) >= '13:15')) {
            lastB.close = live.close;
            lastB.high = Math.max(lastB.high, live.close);
            lastB.low = Math.min(lastB.low, live.close);
          } else if (bKey > lastB.time) {
            barsRaw.push({ time: bKey, open: live.close, high: live.close, low: live.close, close: live.close, volume: 0 });
          } else if (lastB.time.indexOf(today) === 0) {
            lastB.close = live.close;
            lastB.high = Math.max(lastB.high, live.close);
            lastB.low = Math.min(lastB.low, live.close);
          }
          if (liveVolShares > 0) {
            var todaySum = 0, todayCnt = 0;
            for (var ti = barsRaw.length - 1; ti >= 0; ti--) {
              if (String(barsRaw[ti].time || '').indexOf(today) !== 0) break;
              todaySum += Number(barsRaw[ti].volume || 0);
              todayCnt++;
            }
            if (todayCnt > 0 && (todaySum > 0 || bHm === '09:00') && liveVolShares > todaySum) {
              barsRaw[barsRaw.length - 1].volume = Number(barsRaw[barsRaw.length - 1].volume || 0) + (liveVolShares - todaySum);
            }
          }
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
    var liveVolLots = (live && live.vol > 0) ? Math.round(Number(live.vol)) : null;
    return {
      symbol: sym,
      name: name,
      change_pct: changePct !== null ? _round2(changePct) : null,
      live_vol: liveVolLots,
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
        var rawItems = Array.isArray(bObj.items) ? bObj.items : [];
        var safeItems = rawItems.filter(function (it) { return it && typeof it === 'object' && it.code; }).map(function (it) {
          var p = Number(it.pct);
          return Object.assign({}, it, { pct: Number.isFinite(p) ? p : 0 });
        });
        return {
          board: board,
          col_label: bObj.col_label || '指標',
          updated_at: livePkg.updated_at || _nowTwStr(),
          stale: !!bObj.stale,
          error: bObj.error || '',
          items: safeItems
        };
      }
    } catch (e) {}

    if (board === 'gmma_touch') {
      return {
        board: board,
        col_label: '觸發週期',
        updated_at: _nowTwStr(),
        stale: true,
        error: '無法連線至排行資料源',
        items: []
      };
    }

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
  global.DMIIEngine = {
    computeIndicators: computeIndicators,
    fetchFutures: fetchFutures,
    fetchStock: fetchStock,
    fetchRankings: fetchRankings
  };
})(typeof window !== 'undefined' ? window : globalThis);
