/*!
 * AALTS TTS Bridge —— speechSynthesis 垫片（shim） v1.0.0
 * 让 AALTS 等纯前端页面在**不改源码**的情况下，用上本地桥服务的高音质神经语音：
 *   音色 = Edge 在线神经语音（Yunyang / Xiaoxiao / Ryan…）或 Windows SAPI 自然语音
 *   参数 = 语速 / 音调（半音）/ 音量，全部在合成阶段生效，不是播放变速
 *   额外 = 整篇导出 WAV（带精确停顿）、导出 ZIP（逐句音频 + SRT + 时间轴）
 *
 * 用法（任选其一）：
 *   1) 页面加一行： <script src="http://127.0.0.1:8765/bridge.js"></script>
 *   2) 控制台粘贴 bookmarklet（见 README），或点控制台的「复制注入代码」
 *   3) 打开 http://127.0.0.1:8765/aalts  由本地代理注入（如已启用）
 */
(function () {
  "use strict";
  if (window.__AALTS_TTS_BRIDGE__) return;
  window.__AALTS_TTS_BRIDGE__ = true;

  // ---------------------------------------------------------------- 桥地址
  var _self = document.currentScript || (function () {
    var ss = document.getElementsByTagName("script");
    for (var i = ss.length - 1; i >= 0; i--) if (/bridge\.js/.test(ss[i].src || "")) return ss[i];
    return null;
  })();
  var BASE = (function () {
    if (window.AALTS_TTS_BASE) return String(window.AALTS_TTS_BASE).replace(/\/+$/, "");
    if (_self && _self.src) {
      try { return new URL(_self.src).origin; } catch (e) {}
    }
    return "http://127.0.0.1:8765";
  })();

  // 平台分享链接要求每次请求带 sharecode；跨域时浏览器不会自动带 cookie，
  // 所以从 bridge.js 自己的 src 上取，拼到每个 API 请求后面。
  var SHARE = (function () {
    if (window.AALTS_TTS_SHARECODE) return String(window.AALTS_TTS_SHARECODE);
    try {
      if (_self && _self.src) return new URL(_self.src).searchParams.get("sharecode") || "";
    } catch (e) {}
    try { return new URLSearchParams(location.search).get("sharecode") || ""; } catch (e) {}
    return "";
  })();

  function api(path) {
    if (!SHARE) return BASE + path;
    return BASE + path + (path.indexOf("?") >= 0 ? "&" : "?") + "sharecode=" + encodeURIComponent(SHARE);
  }

  var S = {
    base: BASE,
    voices: [],          // 归一化后的语音对象
    native: window.speechSynthesis || null,
    ok: null,            // null=未探测 true=可用 false=不可用
    cur: null,           // { src, utterance, cancelled }
    speaking: false,
    paused: false,
    q: [],
    lastParams: { voice: null, rate: 1.0, pitch: 0.0 },
    cache: new Map(),    // key -> ArrayBuffer
    warm: new Set(),
    ctx: null,
    gain: null,
    preferEngine: "edge",
    settings: {
      rate: 1.0,
      pitch: 0.0,
      volume: 1.0,
      gapMs: 400,
      voice: ""
    }
  };

  try {
    var saved = JSON.parse(localStorage.getItem("aalts.tts") || "{}");
    Object.keys(saved).forEach(function (k) { if (k in S.settings) S.settings[k] = saved[k]; });
  } catch (e) {}
  function saveSettings() {
    try { localStorage.setItem("aalts.tts", JSON.stringify(S.settings)); } catch (e) {}
  }

  // ---------------------------------------------------------------- 音色筛选
  var KEEP_LANG = /^(zh|en)(-|$)/i;
  var RECOMMEND = /yunyang|yunxi|xiaoxiao|xiaoyi|yunjian|ryan|sonia|ava|jenny|aria|guy|emma|brian|andrew|christopher|multilingual/i;

  function normalize(list) {
    return list
      .filter(function (v) { return KEEP_LANG.test(v.lang || ""); })
      .map(function (v) {
        return {
          name: v.name,
          lang: v.lang,
          voiceURI: v.id,
          gender: v.gender || "",
          engine: v.engine,
          online: !!v.online,
          pitchOk: !!v.pitch,
          // 与浏览器 SpeechSynthesisVoice 对齐，AALTS 的 voiceFor() 直接可用
          localService: false,
          "default": false
        };
      });
  }

  function pickDefaultVoice() {
    // 优先 edge 的中文男声（AALTS 的角色朗读习惯），否则第一个
    var v = S.voices.find(function (x) { return /yunyang/i.test(x.name); });
    if (v) return v.voiceURI;
    v = S.voices.find(function (x) { return x.engine === S.preferEngine; });
    return v ? v.voiceURI : (S.voices[0] || {}).voiceURI || "";
  }

  /* 只保留 中文 / 英文 / multilingual 语音（与 AALTS 的可用语言范围一致）。
     不筛的话下拉框有 300+ 项，西语 45、阿语 32、法语 10……全是本项目用不到的。
     zh 已含 zh-HK 粤语（HiuGaai/HiuMaan/WanLung）。 */
  function isSupportedVoice(v) {
    if (/multilingual/i.test(v.name || "")) return true;
    var lang = String(v.lang || "").toLowerCase();
    return /^(zh|en|yue|cmn)([-_]|$)/.test(lang);
  }

  function loadVoices() {
    return fetch(api("/voices"), { cache: "no-store" })
      .then(function (r) { return r.json(); })
      .then(function (j) {
        var all = (j.voices || []).filter(isSupportedVoice);
        // 优先 edge，其次 sapi；同族内保持服务端顺序
        all.sort(function (a, b) {
          var w = function (x) { return x.engine === "edge" ? 0 : 1; };
          return w(a) - w(b);
        });
        S.voices = normalize(all);
        S.ok = S.voices.length > 0;
        if (!S.settings.voice) S.settings.voice = pickDefaultVoice();
        S.lastParams.voice = S.settings.voice;
        if (S.engineInfo) S.engineInfo(j.engines || []);
        if (typeof synth.onvoiceschanged === "function") {
          try { synth.onvoiceschanged(); } catch (e) {}
        }
        renderPanelVoices();
        setStatus(true, "已连接 · " + S.voices.length + " 个语音");
        return S.voices;
      })
      .catch(function (e) {
        S.ok = false;
        setStatus(false, "桥未启动：先运行 server.py");
        return [];
      });
  }

  // ---------------------------------------------------------------- 合成
  function semitoneToHz(st) { return st; } // 服务端约定：pitch 单位=半音，内部换算 Hz

  function keyOf(text, voice, rate, pitch) {
    return [stripTags(text), voice, rate.toFixed(3), pitch.toFixed(2)].join("\u001f");
  }

  /* 录音稿标记（[停顿3秒]、[男]/[女]/[男1]…[女3]）绝不能送进合成，否则会被念出来。
     桥只负责「不读标记」，停顿由 AALTS 自己的流程控制；要按标记生成成片请用控制台。 */
  function stripTags(text) {
    return String(text || "")
      .replace(/[\[【]\s*停\s*顿\s*[0-9.]+\s*(毫秒|ms|秒钟|秒|s|分钟|min)\s*[\]】]/gi, " ")
      .replace(/[\[【]\s*(男|女|male|female)\s*(?:声)?\s*[1-3]?\s*[\]】]/gi, " ")
      .replace(/\s{2,}/g, " ")
      .trim();
  }

  function fetchAudio(text, voice, rate, pitch, volume) {
    text = stripTags(text);
    if (!text) return Promise.reject(new Error("空文本"));
    var k = keyOf(text, voice, rate, pitch);
    if (S.cache.has(k)) return Promise.resolve(S.cache.get(k));
    var body = { text: text, voice: voice, rate: rate, pitch: pitch, volume: volume };
    return fetch(api("/tts"), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body)
    }).then(function (r) {
      if (!r.ok) return r.json().then(function (j) { throw new Error(j.error || ("HTTP " + r.status)); });
      return r.arrayBuffer();
    }).then(function (buf) {
      if (S.cache.size > 300) S.cache.delete(S.cache.keys().next().value);
      S.cache.set(k, buf);
      return buf;
    });
  }

  function ensureCtx() {
    if (!S.ctx) {
      var AC = window.AudioContext || window.webkitAudioContext;
      if (!AC) throw new Error("浏览器不支持 Web Audio");
      S.ctx = new AC();
      S.gain = S.ctx.createGain();
      S.gain.connect(S.ctx.destination);
    }
    if (S.ctx.state === "suspended" && !S.paused) S.ctx.resume();
    return S.ctx;
  }

  /* 导出专用解码上下文：音源只有 24kHz，用 48kHz 解码写盘只会白胖一倍体积 */
  function exportCtx() {
    if (!S.exctx) {
      var AC = window.AudioContext || window.webkitAudioContext;
      try { S.exctx = new AC({ sampleRate: 24000 }); }
      catch (e) { S.exctx = ensureCtx(); }
    }
    return S.exctx;
  }

  // ---------------------------------------------------------------- 播放
  function playBuffer(buf, utterance, cb) {
    var ctx = ensureCtx();
    return ctx.decodeAudioData(buf.slice(0)).then(function (audio) {
      if (utterance && utterance.__cancelled) return;
      var src = ctx.createBufferSource();
      src.buffer = audio;
      S.gain.gain.value = typeof utterance.volume === "number" ? utterance.volume : S.settings.volume;
      src.connect(S.gain);
      var rec = { src: src, utterance: utterance, cancelled: false };
      S.cur = rec;
      src.onended = function () {
        if (rec.cancelled) return;
        S.cur = null;
        S.speaking = false;
        S.paused = false;
        if (cb) cb(null);
      };
      src.start(0);
      S.speaking = true;
      S.paused = false;
      if (cb) cb("start");
      return rec;
    });
  }

  function resolveVoice(u) {
    var v = u.voice;
    if (v && v.voiceURI && /:/.test(v.voiceURI)) return v.voiceURI;
    if (v && v.name) {
      var hit = S.voices.find(function (x) { return x.name === v.name; });
      if (hit) return hit.voiceURI;
    }
    var lang = (u.lang || "").slice(0, 2).toLowerCase();
    var cand = S.voices.filter(function (x) { return (x.lang || "").slice(0, 2).toLowerCase() === lang; });
    if (cand.length) {
      var rec = cand.find(function (x) { return RECOMMEND.test(x.name || ""); });
      return (rec || cand[0]).voiceURI;
    }
    return S.settings.voice || pickDefaultVoice();
  }

  function speakShim(u) {
    if (!u || typeof u.text !== "string") return;
    if (S.ok === false) return nativeSpeak(u);
    u.__cancelled = false;
    var text = u.text.trim();
    if (!text) { fire(u, "end"); return; }

    var voice = resolveVoice(u);
    var rate = typeof u.rate === "number" && u.rate > 0 ? u.rate : 1;
    var pitchSt = 0;
    if (typeof u.pitch === "number" && u.pitch > 0) pitchSt = Math.max(-6, Math.min(6, 12 * Math.log2(u.pitch)));
    S.lastParams = { voice: voice, rate: rate, pitch: pitchSt };
    S.speaking = true;
    S.paused = false;

    fetchAudio(text, voice, rate, pitchSt, typeof u.volume === "number" ? u.volume : S.settings.volume)
      .then(function (buf) {
        if (u.__cancelled) return;
        warmAhead(text, voice, rate, pitchSt); // 边播边铺后文，压掉句间等待
        maybeAutoWarm(voice, rate, pitchSt);   // 首次播放时后台预热全篇
        return playBuffer(buf, u, function (ev) {
          if (ev === "start") fire(u, "start");
          else fire(u, "end");
        });
      })
      .then(function () {})
      .catch(function (err) {
        console.warn("[AALTS-TTS] 合成失败，回退浏览器原生语音:", err && err.message);
        if (u.__cancelled) return;
        S.speaking = false;
        // 一次性提示
        if (!S._warned) {
          S._warned = true;
          setStatus(false, "桥不可用：" + (err.message || err));
        }
        nativeSpeak(u);
      });
  }

  function maybeAutoWarm(voice, rate, pitch) {
    var text = getArticleText();
    if (!text) return;
    var list = splitSentences(text);
    if (list.length < 3) return;
    var k = text.slice(0, 140) + "|" + voice + "|" + rate.toFixed(2) + "|" + pitch;
    if (S.autoWarmKey === k) return;
    S.autoWarmKey = k;
    setTimeout(function () {
      prewarmAll(text, { voice: voice, rate: rate, pitch: pitch, conc: 2 }).catch(function () {});
    }, 500);
  }

  function fire(u, type) {
    try {
      var fn = u["on" + type];
      if (typeof fn === "function") fn.call(u, { type: type, utterance: u });
    } catch (e) { console.error(e); }
  }

  function nativeSpeak(u) {
    if (!S.native) return;
    // 交给浏览器原生（AALTS 的兜底路径仍能出声）
    try { S.native.speak(u); } catch (e) {}
  }

  // 预取后文，压缩“句间等待”
  function warmAhead(curText, voice, rate, pitch) {
    var script = getArticleText();
    if (!script) return;
    var list = splitSentences(script);
    var i = list.findIndex(function (s) { return s === curText || s.indexOf(curText.slice(0, 24)) === 0; });
    if (i < 0) return;
    for (var k = 1; k <= 3; k++) {
      var t = list[i + k];
      if (!t) break;
      var key = keyOf(t, voice, rate, pitch);
      if (S.cache.has(key) || S.warm.has(key)) continue;
      S.warm.add(key);
      fetchAudio(t, voice, rate, pitch, S.settings.volume).catch(function () {});
    }
  }

  /**
   * 预渲染整篇：并发 3 路把全篇合成好，之后播放/导出基本零等待。
   * Edge 单句合成约 1.5–2.5s（网络），不预热的话句间会有明显停顿。
   */
  function prewarmAll(text, opts) {
    opts = opts || {};
    var list = splitSentences(text || getArticleText());
    if (!list.length) return Promise.resolve(0);
    var voice = opts.voice || S.settings.voice;
    var rate = opts.rate || S.settings.rate;
    var pitch = typeof opts.pitch === "number" ? opts.pitch : S.settings.pitch;
    var idx = 0, done = 0, CONC = opts.conc || 3;
    return new Promise(function (resolve) {
      function next() {
        if (idx >= list.length) {
          if (done >= list.length) return resolve(done);
          return;
        }
        var i = idx++;
        fetchAudio(list[i], voice, rate, pitch, S.settings.volume)
          .catch(function () {})
          .then(function () {
            done++;
            if (opts.onProgress) opts.onProgress(done, list.length);
            next();
          });
      }
      for (var c = 0; c < CONC; c++) next();
    });
  }

  // ---------------------------------------------------------------- speechSynthesis 替身
  var synth = {
    speaking: false,
    paused: false,
    pending: false,
    onvoiceschanged: null,
    getVoices: function () { return S.voices; },
    speak: function (u) { speakShim(u); },
    cancel: function () {
      if (S.cur) { S.cur.cancelled = true; try { S.cur.src.stop(); } catch (e) {} S.cur = null; }
      Object.defineProperty(synth, "speaking", { value: false, writable: true });
      Object.defineProperty(synth, "paused", { value: false, writable: true });
      S.speaking = false; S.paused = false;
      if (S.ctx && S.ctx.state === "suspended") S.ctx.resume().catch(function () {});
      if (S.native) { try { S.native.cancel(); } catch (e) {} }
      // 让排队中的 utterance 全部失效
      S.q.forEach(function (u) { u.__cancelled = true; });
      S.q = [];
    },
    pause: function () {
      if (!S.ctx || !S.cur) return;
      S.ctx.suspend().then(function () { S.paused = true; synth.paused = true; });
    },
    resume: function () {
      if (!S.ctx) return;
      S.ctx.resume().then(function () { S.paused = false; synth.paused = false; });
    },
    addEventListener: function () {},
    removeEventListener: function () {}
  };

  try {
    Object.defineProperty(window, "speechSynthesis", {
      configurable: true,
      get: function () { return synth; }
    });
    if (window.SpeechSynthesisUtterance) {
      // AALTS 用 new SpeechSynthesisUtterance(text) —— 原生构造器继续可用
    }
  } catch (e) {
    console.warn("[AALTS-TTS] 覆盖 speechSynthesis 失败:", e);
  }

  // ---------------------------------------------------------------- 分句 / 取文本
  var ABBR = /(\b(?:mr|mrs|ms|dr|prof|st|vs|etc|e\.g|i\.e|fig|no|jan|feb|mar|apr|jun|jul|aug|sep|oct|nov|dec)\.)$/i;

  function splitSentences(text) {
    text = String(text || "").replace(/\r\n?/g, "\n").replace(/[ \t]+/g, " ");
    var paras = text.split(/\n+/).map(function (s) { return s.trim(); }).filter(Boolean);
    var out = [];
    paras.forEach(function (p) {
      // 中文/英文句末标点切分，保留右引号右括号
      var re = /[^。！？；!?…\.]*(?:[。！？；!?…]+|\.(?=\s|$|["'”’）)]))[。！？；!?…\.]*["'”’）)]*/g;
      var m = p.match(re);
      if (!m) { out.push(p); return; }
      var buf = "";
      m.forEach(function (seg) {
        buf += seg;
        var s = buf.trim();
        if (!s) return;
        // 缩写、小数、序号不切
        if (ABBR.test(s) || /\b\d+\.$/.test(s) || /^\d+\.$/.test(s)) return;
        if (/[。！？；!?…]$/.test(s) || /\.["'”’）)]?$/.test(s)) { out.push(s); buf = ""; }
      });
      if (buf.trim()) out.push(buf.trim());
    });
    return out.filter(function (s) { return s.replace(/\s/g, "").length > 0; });
  }

  function getArticleText() {
    var el = document.getElementById("article");
    if (el && el.value && el.value.trim()) return el.value.trim();
    var sel = String(window.getSelection ? window.getSelection() : "").trim();
    if (sel.length > 30) return sel;
    var sels = ["#transcript", "#script", ".transcript", "#passage", "[data-transcript]"];
    for (var i = 0; i < sels.length; i++) {
      var n = document.querySelector(sels[i]);
      if (n && (n.innerText || "").trim().length > 60) return n.innerText.trim();
    }
    return "";
  }

  // ---------------------------------------------------------------- WAV 导出
  function encodeWav(channels, sampleRate) {
    var len = channels[0].length;
    var buf = new ArrayBuffer(44 + len * 2 * channels.length);
    var v = new DataView(buf);
    function str(o, s) { for (var i = 0; i < s.length; i++) v.setUint8(o + i, s.charCodeAt(i)); }
    str(0, "RIFF"); v.setUint32(4, 36 + len * 2 * channels.length, true); str(8, "WAVE");
    str(12, "fmt "); v.setUint32(16, 16, true); v.setUint16(20, 1, true);
    v.setUint16(22, channels.length, true); v.setUint32(24, sampleRate, true);
    v.setUint32(28, sampleRate * 2 * channels.length, true);
    v.setUint16(32, 2 * channels.length, true); v.setUint16(34, 16, true);
    str(36, "data"); v.setUint32(40, len * 2 * channels.length, true);
    var off = 44, ch = channels.length;
    for (var i = 0; i < len; i++) {
      for (var c = 0; c < ch; c++) {
        var s = Math.max(-1, Math.min(1, channels[c][i]));
        v.setInt16(off, s < 0 ? s * 0x8000 : s * 0x7fff, true);
        off += 2;
      }
    }
    return buf;
  }

  function download(blob, name) {
    var a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = name;
    document.body.appendChild(a);
    a.click();
    setTimeout(function () { URL.revokeObjectURL(a.href); a.remove(); }, 4000);
  }

  /* 早期版本用 showSaveFilePicker「先建文件、渲染完再写盘」，
     但 Edge 在确认对话框那一刻就建出 0 字节文件，渲染还要几十秒，
     用户此时打开必然「无法播放」。实测 a.click() 延迟几十秒后仍有效，
     所以统一改成「渲染完再下载」，磁盘上不留中间态文件。 */

  /**
   * 整篇渲染：逐句合成 → 解码 → 离线混音（保留句间停顿）→ WAV
   * opts: {text, voice, rate, pitch, gapMs, name, onProgress}
   */
  function renderWav(opts) {
    var list = splitSentences(opts.text);
    if (!list.length) return Promise.reject(new Error("没有可朗读的文本"));
    var voice = opts.voice || S.settings.voice;
    var rate = opts.rate || S.settings.rate;
    var pitch = typeof opts.pitch === "number" ? opts.pitch : S.settings.pitch;
    var gap = typeof opts.gapMs === "number" ? opts.gapMs : S.settings.gapMs;
    var name = (opts.name || "AALTS听力材料") + "_" + rate.toFixed(2) + "x.wav";

    return Promise.resolve()
      .then(function () {
        return ensureCtx().decodeAudioData(new ArrayBuffer(8)).catch(function () { /* 激活 ctx */ })
          .then(function () {
            var parts = [];
            var chain = Promise.resolve();
            list.forEach(function (t, i) {
              chain = chain.then(function () {
                if (opts.onProgress) opts.onProgress(i, list.length, t);
                return fetchAudio(t, voice, rate, pitch, S.settings.volume).then(function (buf) {
                  return exportCtx().decodeAudioData(buf.slice(0)).then(function (ab) { parts.push(ab); });
                });
              });
            });
            return chain.then(function () { return parts; });
          })
          .then(function (parts) {
            var sr = parts[0].sampleRate;
            var chs = parts[0].numberOfChannels;
            var gapFrames = Math.round(sr * gap / 1000);
            var total = parts.reduce(function (a, b) { return a + b.length; }, 0) + gapFrames * (parts.length - 1);
            var off = new OfflineAudioContext(chs, total, sr);
            var cur = 0;
            parts.forEach(function (ab, i) {
              var src = off.createBufferSource();
              src.buffer = ab;
              src.connect(off.destination);
              src.start(cur / sr);
              cur += ab.length;
              if (i !== parts.length - 1) cur += gapFrames;
            });
            return off.startRendering();
          })
          .then(function (rendered) {
            var chsArr = [];
            for (var c = 0; c < rendered.numberOfChannels; c++) chsArr.push(rendered.getChannelData(c));
            var wav = encodeWav(chsArr, rendered.sampleRate);
            var blob = new Blob([wav], { type: "audio/wav" });
            if (opts.returnBlob) return blob;
            download(blob, name);
            return { ok: true, seconds: rendered.duration, bytes: blob.size };
          });
      });
  }

  // ZIP：服务端逐句打包（音频 + plan.json + SRT）
  function exportZip(opts) {
    var list = splitSentences(opts.text);
    var body = {
      name: opts.name || "AALTS听力材料",
      voice: opts.voice || S.settings.voice,
      rate: opts.rate || S.settings.rate,
      pitch: typeof opts.pitch === "number" ? opts.pitch : S.settings.pitch,
      gapMs: typeof opts.gapMs === "number" ? opts.gapMs : S.settings.gapMs,
      segments: list.map(function (t) { return { text: t }; })
    };
    var zipName = (opts.name || "AALTS听力材料") + "_TTS.zip";
    return Promise.resolve()
      .then(function () {
        return fetch(api("/export/zip"), {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body)
        }).then(function (r) {
          if (!r.ok) throw new Error("HTTP " + r.status);
          return r.blob();
        }).then(function (b) {
          download(b, zipName);
          return { ok: true };
        });
      });
  }

  // ---------------------------------------------------------------- 面板
  var panel, statusDot, voiceSel, rateIn, pitchIn, gapIn, progEl, infoEl, engineInfo;

  function el(tag, attrs, kids) {
    var n = document.createElement(tag);
    attrs = attrs || {};
    Object.keys(attrs).forEach(function (k) {
      if (k === "style") n.style.cssText = attrs[k];
      else if (k.slice(0, 2) === "on") n[k] = attrs[k];
      else n.setAttribute(k, attrs[k]);
    });
    (kids || []).forEach(function (c) { if (c) n.appendChild(typeof c === "string" ? document.createTextNode(c) : c); });
    return n;
  }

  function setStatus(ok, msg) {
    if (!statusDot) return;
    statusDot.style.background = ok === true ? "#12b76a" : ok === false ? "#f04438" : "#f79009";
    if (msg && infoEl) infoEl.textContent = msg;
  }

  function renderPanelVoices() {
    if (!voiceSel) return;
    voiceSel.innerHTML = "";
    var groups = [
      { label: "Edge 在线神经语音（推荐）", test: function (v) { return v.engine === "edge"; } },
      { label: "Windows SAPI / NaturalVoiceSAPIAdapter", test: function (v) { return v.engine === "sapi"; } }
    ];
    groups.forEach(function (g) {
      var list = S.voices.filter(g.test);
      if (!list.length) return;
      var og = el("optgroup", { label: g.label });
      list.forEach(function (v) {
        var o = el("option", { value: v.voiceURI }, [v.name.replace(/^Microsoft\s+/, "") + "  [" + v.lang + "]"]);
        if (v.voiceURI === S.settings.voice) o.selected = true;
        og.appendChild(o);
      });
      voiceSel.appendChild(og);
    });
  }

  function engineInfoCb(list) {
    if (!engineInfo) return;
    var bad = list.filter(function (e) { return !e.ok; });
    engineInfo.textContent = list.map(function (e) { return e.id + (e.ok ? "✓" : "✗"); }).join("  ");
    engineInfo.title = list.map(function (e) { return e.id + ": " + e.note; }).join("\n");
  }

  function buildPanel() {
    if (document.getElementById("aalts-tts-panel")) return;
    statusDot = el("span", { style: "display:inline-block;width:8px;height:8px;border-radius:50%;background:#f79009;margin-right:6px" });
    engineInfo = el("span", { style: "opacity:.55;font-size:11px;margin-left:6px" });

    voiceSel = el("select", {
      style: "width:100%;padding:5px 6px;border:1px solid #d0d5dd;border-radius:6px;font-size:12px;background:#fff;color:#101828",
      onchange: function (e) {
        S.settings.voice = e.target.value; S.lastParams.voice = e.target.value; saveSettings();
        if (window.__AALTS_TTS__ && window.__AALTS_TTS__.onVoiceChange) window.__AALTS_TTS__.onVoiceChange(e.target.value);
      }
    });
    rateIn = el("input", {
      type: "range", min: "0.5", max: "2", step: "0.05", value: String(S.settings.rate),
      style: "width:100%",
      oninput: function (e) { S.settings.rate = +e.target.value; rateLab.textContent = S.settings.rate.toFixed(2) + "×"; saveSettings(); }
    });
    var rateLab = el("span", { style: "font-variant-numeric:tabular-nums;font-size:11px;color:#475467" }, [S.settings.rate.toFixed(2) + "×"]);
    pitchIn = el("input", {
      type: "range", min: "-6", max: "6", step: "0.5", value: String(S.settings.pitch),
      style: "width:100%",
      oninput: function (e) { S.settings.pitch = +e.target.value; pitchLab.textContent = (S.settings.pitch > 0 ? "+" : "") + S.settings.pitch + "半音"; saveSettings(); }
    });
    var pitchLab = el("span", { style: "font-variant-numeric:tabular-nums;font-size:11px;color:#475467" }, [(S.settings.pitch > 0 ? "+" : "") + S.settings.pitch + "半音"]);
    gapIn = el("input", {
      type: "number", min: "0", max: "10000", step: "50", value: String(S.settings.gapMs),
      style: "width:70px;padding:3px 6px;border:1px solid #d0d5dd;border-radius:6px;font-size:12px",
      oninput: function (e) { S.settings.gapMs = Math.max(0, +e.target.value || 0); saveSettings(); }
    });
    progEl = el("div", { style: "font-size:11px;color:#475467;min-height:14px;line-height:1.4" });
    infoEl = el("div", { style: "font-size:11px;color:#475467;min-height:14px" });

    function row(label, control, tail) {
      return el("div", { style: "margin:8px 0" }, [
        el("div", { style: "display:flex;justify-content:space-between;align-items:center;font-size:11px;color:#344054;margin-bottom:3px" }, [
          el("span", {}, [label]), tail || null
        ]),
        control
      ]);
    }

    function btn(text, onClick, primary) {
      return el("button", {
        style:
          "flex:1;padding:6px 8px;border-radius:7px;font-size:12px;cursor:pointer;border:1px solid " +
          (primary ? "#155eef;background:#155eef;color:#fff" : "#d0d5dd;background:#fff;color:#344054"),
        onclick: onClick
      }, [text]);
    }

    var body = el("div", { style: "padding:10px 12px 12px" }, [
      el("div", { style: "display:flex;align-items:center;font-size:12px;font-weight:600;color:#101828" }, [statusDot, "AALTS TTS 桥", engineInfo]),
      row("音色（Edge / SAPI）", voiceSel),
      row("语速", rateIn, rateLab),
      row("音调", pitchIn, pitchLab),
      row("句间停顿（导出用）", el("div", { style: "display:flex;align-items:center;gap:6px" }, [gapIn, el("span", { style: "font-size:11px;color:#667085" }, ["毫秒"])])),
      el("div", { style: "display:flex;gap:6px;margin:10px 0 6px;flex-wrap:wrap" }, [
        btn("试听", function () { tryListen(); }, true),
        btn("预渲染全篇", function () { doPrewarm(); })
      ]),
      el("div", { style: "display:flex;gap:6px;margin-bottom:6px" }, [
        btn("导出 WAV", function () { doExport("wav"); }),
        btn("导出 ZIP", function () { doExport("zip"); })
      ]),
      el("div", { style: "display:flex;gap:6px" }, [
        btn("复制注入代码", copyInject),
        btn("收起", function () { panel.style.display = "none"; fab.style.display = "block"; })
      ]),
      progEl,
      infoEl,
      el("div", { style: "font-size:10px;color:#98a2b3;margin-top:8px;line-height:1.5" }, [
        "语速/音调在合成阶段生效（不是播放变速）。导出会抓取页面 #article 里的听力稿。"
      ])
    ]);

    panel = el("div", {
      id: "aalts-tts-panel",
      style:
        "position:fixed;right:16px;bottom:16px;width:300px;background:#fff;border:1px solid #e4e7ec;border-radius:12px;" +
        "box-shadow:0 10px 30px rgba(16,24,40,.16);z-index:2147483000;font:13px/1.4 system-ui,-apple-system,'Segoe UI',sans-serif;color:#101828"
    }, [body]);

    var fab = el("button", {
      id: "aalts-tts-fab",
      title: "AALTS TTS 桥",
      style:
        "position:fixed;right:16px;bottom:16px;display:none;z-index:2147483000;border:none;border-radius:50%;width:48px;height:48px;" +
        "background:#155eef;color:#fff;font-size:18px;cursor:pointer;box-shadow:0 8px 22px rgba(21,94,239,.4)",
      onclick: function () { panel.style.display = "block"; fab.style.display = "none"; }
    }, ["🔊"]);

    document.body.appendChild(panel);
    document.body.appendChild(fab);
    window.__aaltsFab = fab;
  }

  function tryListen() {
    var t = getArticleText();
    var list = splitSentences(t);
    if (!list.length) { progEl.textContent = "没抓到文本：先载入听力材料，或选中一段文字。"; return; }
    var u = new SpeechSynthesisUtterance(list[0]);
    synth.cancel();
    u.rate = S.settings.rate; u.pitch = Math.pow(2, S.settings.pitch / 12);
    speakShim(u);
    progEl.textContent = "试听：" + list[0].slice(0, 34) + (list[0].length > 34 ? "…" : "");
  }

  function doPrewarm() {
    var text = getArticleText();
    if (!text) { progEl.textContent = "没抓到文本：请先载入听力材料。"; return; }
    var t0 = Date.now();
    progEl.textContent = "预渲染中…";
    prewarmAll(text, {
      onProgress: function (d, n) { progEl.textContent = "预渲染 " + d + "/" + n; }
    }).then(function (n) {
      progEl.textContent = "预渲染完成 " + n + " 句，用时 " + ((Date.now() - t0) / 1000).toFixed(1) + "s，现在播放几乎无停顿";
    });
  }

  /* 文件名：优先用 document.title，去掉站点后缀与引号/圈号等非法字符 */
  function exportName() {
    var raw = (document.title || "").split(/[|｜—–]/)[0].trim();
    if (!raw) {
      var h = document.querySelector("h1,h2,.title");
      if (h && h.innerText) raw = h.innerText.trim();
    }
    raw = raw.replace(/^[①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮⑯⑰⑱⑲⑳\s\d.、)]+/, "")
             .replace(/[\\/:*?"<>|\r\n\t]/g, "_")
             .trim();
    if (!raw || raw.length > 40) raw = "AALTS听力材料";
    return raw;
  }

  function doExport(kind) {
    var text = getArticleText();
    if (!text) { progEl.textContent = "没抓到文本：请先载入听力材料。"; return; }
    var name = exportName();
    var t0 = Date.now();
    if (kind === "zip") {
      progEl.textContent = "打包中…";
      exportZip({ text: text, name: name })
        .then(function () {
          progEl.textContent = "ZIP 已下载（" + ((Date.now() - t0) / 1000).toFixed(1) + "s）";
        })
        .catch(function (e) { progEl.textContent = "导出失败：" + e.message; });
      return;
    }
    progEl.textContent = "开始合成…";
    renderWav({
      text: text, name: name,
      onProgress: function (i, n) { progEl.textContent = "合成 " + (i + 1) + "/" + n + " …"; }
    }).then(function (r) {
      progEl.textContent = "WAV 已下载：" + (r.seconds || 0).toFixed(1) + " 秒 / " +
        Math.round((r.bytes || 0) / 1024) + " KB（" + ((Date.now() - t0) / 1000).toFixed(1) + "s）";
    }).catch(function (e) { progEl.textContent = "导出失败：" + e.message; });
  }

  function copyInject() {
    var code = '<script src="' + api("/bridge.js") + '"><\/script>';
    navigator.clipboard && navigator.clipboard.writeText(code).then(function () {
      progEl.textContent = "已复制：粘到页面 <head> 或控制台回车即可";
    }).catch(function () { progEl.textContent = code; });
  }

  // ---------------------------------------------------------------- 对外 API
  window.AALTS_TTS = {
    get base() { return S.base; },
    get voices() { return S.voices; },
    get settings() { return S.settings; },
    setVoice: function (id, name) {
      var v = S.voices.find(function (x) { return x.voiceURI === id || x.name === name; });
      if (v) { S.settings.voice = v.voiceURI; if (voiceSel) voiceSel.value = v.voiceURI; saveSettings(); }
      return S.settings.voice;
    },
    setRate: function (r) { S.settings.rate = r; if (rateIn) rateIn.value = r; saveSettings(); },
    setPitch: function (p) { S.settings.pitch = p; if (pitchIn) pitchIn.value = p; saveSettings(); },
    setGap: function (ms) { S.settings.gapMs = ms; if (gapIn) gapIn.value = ms; saveSettings(); },
    speak: function (text, o) {
      o = o || {};
      var u = new SpeechSynthesisUtterance(text);
      u.rate = o.rate || S.settings.rate;
      u.pitch = Math.pow(2, (typeof o.pitch === "number" ? o.pitch : S.settings.pitch) / 12);
      if (o.voice) u.voice = { voiceURI: o.voice };
      speakShim(u);
      return u;
    },
    stop: function () { synth.cancel(); },
    exportWav: function (o) { return renderWav(Object.assign({ text: getArticleText() }, o || {})); },
    prewarm: function (o) { o = o || {}; return prewarmAll(o.text || getArticleText(), o); },
    exportZip: function (o) { return exportZip(Object.assign({ text: getArticleText() }, o || {})); },
    articleText: getArticleText,
    split: splitSentences,
    refresh: loadVoices
  };

  // ---------------------------------------------------------------- 启动
  function boot() {
    loadVoices();
    if (document.body) buildPanel();
    else document.addEventListener("DOMContentLoaded", buildPanel);
    setTimeout(function () {
      if (S.ok === null) setStatus(null, "连接中 " + S.base + " …");
    }, 300);
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", boot);
  else boot();

  console.log("%c[AALTS TTS Bridge] 已注入，桥地址 " + S.base, "color:#155eef;font-weight:600");
})();
