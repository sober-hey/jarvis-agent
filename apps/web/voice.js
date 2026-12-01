/* 网页语音：直接走 voice_gateway 的流式双工协议（不再用 voice_web 的一次性上传）。
 *
 * 协议（见 docs/voice/voice_gateway.md）：
 *   客户端 → 网关：{"type":"hello",device_id,device_type,sample_rate:16000,channels:1,encoding:"pcm_s16le",state:{…}}
 *                  {"type":"audio","data":"<base64 PCM>","format":"pcm_s16le","sample_rate":16000}
 *                  {"type":"audio_end"}
 *                  {"type":"playback_done","generation":N}
 *   网关 → 客户端：{"type":"selected"|"suppressed"}
 *                  {"type":"text",role,text,final,generation}
 *                  {"type":"audio",format:"mp3",data:"<base64>"}
 *
 * 采集端职责（网关契约要求）：唤醒/VAD/回声消除都在这里做。网页版先做「按住说话」，
 * getUserMedia 必须开 echoCancellation，否则外放会自问自答。
 */
(function () {
  'use strict';

  const TARGET_RATE = 16000;
  const CHUNK_MS = 150; // 每 150ms 推一帧，接近原生客户端的手感

  // ---------- 配置 ----------
  function readConfig() {
    const injected = window.JARVIS_VOICE_CONFIG;
    if (injected && injected.url && injected.token) return injected;
    try {
      const stored = window.localStorage.getItem('jarvis.voice.config');
      if (stored) return JSON.parse(stored);
    } catch (_) {
      /* 忽略：坏数据当作没配 */
    }
    return null;
  }

  // ---------- 工具 ----------
  function b64(bytes) {
    let out = '';
    const step = 0x8000;
    for (let i = 0; i < bytes.length; i += step) {
      out += String.fromCharCode.apply(null, bytes.subarray(i, i + step));
    }
    return window.btoa(out);
  }

  function makeDeviceId() {
    let id = null;
    try {
      id = window.localStorage.getItem('jarvis.voice.device_id');
    } catch (_) {
      id = null;
    }
    if (!id) {
      const rand = window.crypto && window.crypto.randomUUID
        ? window.crypto.randomUUID()
        : 'web-' + Math.random().toString(36).slice(2) + Date.now().toString(36);
      id = 'web-' + rand;
      try {
        window.localStorage.setItem('jarvis.voice.device_id', id);
      } catch (_) {
        /* 隐私模式下写不进去，用内存里的即可 */
      }
    }
    return id;
  }

  // 线性插值降采样（48k→16k 之类），够用且不需要额外库。
  function downsample(float32, fromRate, toRate) {
    if (toRate >= fromRate) return float32;
    const ratio = fromRate / toRate;
    const length = Math.floor(float32.length / ratio);
    const out = new Float32Array(length);
    for (let i = 0; i < length; i += 1) {
      const pos = i * ratio;
      const left = Math.floor(pos);
      const right = Math.min(left + 1, float32.length - 1);
      const weight = pos - left;
      out[i] = float32[left] * (1 - weight) + float32[right] * weight;
    }
    return out;
  }

  function toPcm16(float32) {
    const out = new Int16Array(float32.length);
    for (let i = 0; i < float32.length; i += 1) {
      const sample = Math.max(-1, Math.min(1, float32[i]));
      out[i] = sample < 0 ? sample * 0x8000 : sample * 0x7fff;
    }
    return new Uint8Array(out.buffer);
  }

  // ---------- 状态 ----------
  const state = {
    supported: false,
    reason: '',
    recording: false,
    socket: null,
    context: null,
    stream: null,
    node: null,
    generation: 0,
    replyText: '',
    audioQueue: [],
    playing: false,
  };

  function detectSupport() {
    if (!window.isSecureContext) {
      state.reason = '需要 https 或 localhost 才能用麦克风';
      return false;
    }
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      state.reason = '这个浏览器没有麦克风接口';
      return false;
    }
    if (!(window.AudioContext || window.webkitAudioContext)) {
      state.reason = '这个浏览器没有 WebAudio';
      return false;
    }
    if (!window.WebSocket) {
      state.reason = '这个浏览器没有 WebSocket';
      return false;
    }
    if (!readConfig()) {
      state.reason = '未配置语音网关地址与令牌';
      return false;
    }
    state.reason = '';
    return true;
  }

  // ---------- 播放（mp3 分片按到达顺序排队）----------
  function enqueueAudio(b64data, generation) {
    state.audioQueue.push({ data: b64data, generation: generation });
    if (!state.playing) playNext();
  }

  function playNext() {
    const item = state.audioQueue.shift();
    if (!item) {
      state.playing = false;
      return;
    }
    if (item.generation < state.generation) {
      // 过期语音直接丢：用户已经打断或换了一轮
      playNext();
      return;
    }
    state.playing = true;
    const audio = new Audio('data:audio/mpeg;base64,' + item.data);
    audio.onended = playNext;
    audio.onerror = playNext;
    state.currentAudio = audio;
    const started = audio.play();
    if (started && started.catch) started.catch(() => playNext());
  }

  function stopPlayback() {
    state.audioQueue.length = 0;
    if (state.currentAudio) {
      try {
        state.currentAudio.pause();
      } catch (_) {
        /* 已经结束 */
      }
      state.currentAudio = null;
    }
    state.playing = false;
  }

  // ---------- 采集 ----------
  async function openMicrophone() {
    const Ctx = window.AudioContext || window.webkitAudioContext;
    state.context = new Ctx();
    await state.context.resume();
    state.stream = await navigator.mediaDevices.getUserMedia({
      audio: {
        echoCancellation: true,
        noiseSuppression: true,
        autoGainControl: true,
        channelCount: 1,
      },
    });
    const source = state.context.createMediaStreamSource(state.stream);
    const fromRate = state.context.sampleRate;

    // 用 ScriptProcessor 而不是 AudioWorklet：不需要额外加载 worklet 文件，
    // 兼容性最好；网页版先求能用。
    const bufferSize = 4096;
    const node = state.context.createScriptProcessor(bufferSize, 1, 1);
    let pending = new Float32Array(0);
    const chunkSamples = Math.round((TARGET_RATE * CHUNK_MS) / 1000);

    node.onaudioprocess = function (event) {
      if (!state.recording) return;
      const input = event.inputBuffer.getChannelData(0);
      const merged = new Float32Array(pending.length + input.length);
      merged.set(pending, 0);
      merged.set(input, pending.length);
      let offset = 0;
      while (merged.length - offset >= (chunkSamples * fromRate) / TARGET_RATE) {
        const take = Math.floor((chunkSamples * fromRate) / TARGET_RATE);
        const slice = merged.subarray(offset, offset + take);
        offset += take;
        sendAudio(toPcm16(downsample(slice, fromRate, TARGET_RATE)));
      }
      pending = merged.slice(offset);
    };

    source.connect(node);
    node.connect(state.context.destination); // 需要接到输出，否则某些浏览器不触发回调
    state.node = node;
  }

  function closeMicrophone() {
    if (state.node) {
      try {
        state.node.disconnect();
      } catch (_) {
        /* 忽略 */
      }
      state.node.onaudioprocess = null;
      state.node = null;
    }
    if (state.stream) {
      state.stream.getTracks().forEach((track) => track.stop());
      state.stream = null;
    }
    if (state.context) {
      state.context.close().catch(() => {});
      state.context = null;
    }
  }

  // ---------- 传输 ----------
  function send(payload) {
    if (state.socket && state.socket.readyState === WebSocket.OPEN) {
      state.socket.send(JSON.stringify(payload));
    }
  }

  function sendAudio(pcmBytes) {
    send({
      type: 'audio',
      data: b64(pcmBytes),
      format: 'pcm_s16le',
      sample_rate: TARGET_RATE,
    });
  }

  function connect() {
    const config = readConfig();
    const url = new URL(config.url);
    if (config.token) url.searchParams.set('token', config.token);
    return new Promise((resolve, reject) => {
      const socket = new WebSocket(url.toString());
      socket.onopen = function () {
        state.socket = socket;
        send({
          type: 'hello',
          device_id: config.deviceId || makeDeviceId(),
          device_type: 'web',
          sample_rate: TARGET_RATE,
          channels: 1,
          encoding: 'pcm_s16le',
          state: { headphones_connected: null, gated_locally: true },
        });
        resolve();
      };
      socket.onmessage = function (event) {
        let message = null;
        try {
          message = JSON.parse(event.data);
        } catch (_) {
          return;
        }
        handleMessage(message);
      };
      socket.onerror = function () {
        reject(new Error('连不上语音网关'));
      };
      socket.onclose = function () {
        state.socket = null;
        if (state.recording) stop('连接断开');
      };
    });
  }

  function handleMessage(message) {
    if (message.type === 'text') {
      state.replyText = message.final ? message.text : message.text;
      if (typeof state.onText === 'function') {
        state.onText(message.text || '', !!message.final, message.role || 'assistant');
      }
      return;
    }
    if (message.type === 'audio' && message.data) {
      const generation = typeof message.generation === 'number' ? message.generation : state.generation;
      enqueueAudio(message.data, generation);
      return;
    }
    if (message.type === 'suppressed') {
      if (typeof state.onNotice === 'function') state.onNotice('这个设备当前不是主控，语音未启用');
    }
  }

  // ---------- 对外 API ----------
  async function start(handlers) {
    if (!state.supported) {
      state.supported = detectSupport(); // 再判一次，确保 reason 是最新的
      if (!state.supported) throw new Error(state.reason || '语音不可用');
    }
    if (state.recording) return;
    state.onText = handlers && handlers.onText;
    state.onNotice = handlers && handlers.onNotice;
    state.generation += 1;
    state.replyText = '';
    stopPlayback();
    if (!state.socket) await connect();
    await openMicrophone();
    state.recording = true;
  }

  function stop(reason) {
    if (!state.recording) return;
    state.recording = false;
    closeMicrophone();
    send({ type: 'audio_end' });
    if (reason && typeof state.onNotice === 'function') state.onNotice(reason);
  }

  function interrupt() {
    state.generation += 1;
    stopPlayback();
    if (state.recording) {
      send({ type: 'audio_end' });
    }
  }

  function done() {
    // 播完这一代语音后回执，让网关知道可以继续排队下一句
    send({ type: 'playback_done', generation: state.generation });
  }

  // 配置优先从同源端点取（web_server 的 /api/voice/config），其次注入、再次 localStorage。
  async function loadConfig() {
    try {
      const response = await fetch('api/voice/config', {
        credentials: 'same-origin',
        cache: 'no-store',
      });
      if (response.ok) {
        const payload = await response.json();
        if (payload && payload.url && payload.token) {
          window.JARVIS_VOICE_CONFIG = payload;
        }
      }
    } catch (_) {
      /* 拿不到就按没配处理，按钮留灰 */
    }
    state.supported = detectSupport();
    return state.supported;
  }

  state.supported = detectSupport();
  state.ready = loadConfig();

  window.JarvisVoice = {
    ready: state.ready,
    supported: function () {
      return state.supported;
    },
    reason: function () {
      return state.reason;
    },
    start: start,
    stop: stop,
    interrupt: interrupt,
    done: done,
    isRecording: function () {
      return state.recording;
    },
  };
})();
