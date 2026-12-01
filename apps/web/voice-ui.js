/* 把麦克风按钮接到 voice.js。按钮默认 disabled —— 只有在「安全上下文 + 有麦克风接口 + 拿到了网关配置」
 * 三件事都成立时才点亮，点不亮时把原因写在按钮 title 和状态行里，不做静默失败。 */
(function () {
  'use strict';

  function boot() {
    const button = document.getElementById('voice');
    const status = document.getElementById('voice-status');
    if (!button) return;

    function say(text) {
      if (status) status.textContent = text || '';
    }

    const voice = window.JarvisVoice;
    if (!voice) {
      button.disabled = true;
      button.title = '语音模块没加载';
      say('语音模块没加载');
      return;
    }

    function applySupport() {
      if (voice.supported()) {
        button.disabled = false;
        button.title = '按住说话';
        say('');
        return false;
      }
      const reason = voice.reason() || '语音不可用';
      button.disabled = true;
      button.title = reason;
      say(reason);
      return false;
    }

    applySupport();
    if (voice.ready && voice.ready.then) {
      // 配置要从同源端点取一次；取回来再决定按钮亮不亮
      voice.ready.then(applySupport).catch(applySupport);
    }

    let starting = false;

    async function startRecording(event) {
      if (event) event.preventDefault();
      if (starting || voice.isRecording()) return;
      starting = true;
      button.setAttribute('aria-pressed', 'true');
      say('正在听…');
      try {
        await voice.start({
          onText: function (text, final) {
            say(text ? (final ? text : text + '…') : '');
          },
          onNotice: function (text) {
            say(text);
          },
        });
      } catch (error) {
        button.setAttribute('aria-pressed', 'false');
        // 诊断串：把「为什么」一次说全，省得来回猜
        const detail = {
          err: (error && error.message) || String(error),
          secure: window.isSecureContext,
          media: !!(navigator.mediaDevices && navigator.mediaDevices.getUserMedia),
          cfg: !!(window.JARVIS_VOICE_CONFIG && window.JARVIS_VOICE_CONFIG.url),
          url: (window.JARVIS_VOICE_CONFIG || {}).url || '',
        };
        const message = detail.err + ' · secure=' + detail.secure + ' media=' + detail.media
          + ' cfg=' + detail.cfg + (detail.url ? ' (' + detail.url + ')' : '');
        if (window.console && console.error) console.error('[voice]', detail, error);
        say(message);
        button.title = message;
      } finally {
        starting = false;
      }
    }

    function stopRecording(event) {
      if (event) event.preventDefault();
      if (!voice.isRecording()) return;
      button.setAttribute('aria-pressed', 'false');
      voice.stop();
      say('已提交，等 JARVIS 回话…');
    }

    // 按住说话：鼠标 / 触摸 / 键盘空格都走同一对 handler
    button.addEventListener('pointerdown', startRecording);
    button.addEventListener('pointerup', stopRecording);
    button.addEventListener('pointercancel', stopRecording);
    button.addEventListener('pointerleave', stopRecording);
    button.addEventListener('keydown', function (event) {
      if (event.key === ' ' || event.key === 'Enter') startRecording(event);
    });
    button.addEventListener('keyup', function (event) {
      if (event.key === ' ' || event.key === 'Enter') stopRecording(event);
    });

    // 用户一按打断：停掉正在播的语音，换新一代
    button.addEventListener('dblclick', function () {
      voice.interrupt();
      say('已打断');
    });
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', boot);
  } else {
    boot();
  }
})();
