'use strict';

// Input event viewer for chasing software keyboard problems on devices with no
// developer tools. Does nothing unless the page is opened with ?keylog=1.
// What is typed shows on screen and goes nowhere else: not stored, not sent.
(() => {
  if (new URLSearchParams(location.search).get('keylog') !== '1') return;

  const MAX_LINES = 400;
  const lines = [];
  const startedAt = performance.now();
  let view = null;

  const quote = (text) => (text == null ? String(text) : JSON.stringify(text));

  function add(text) {
    const seconds = ((performance.now() - startedAt) / 1000).toFixed(2);
    lines.push(`${seconds} ${text}`);
    if (lines.length > MAX_LINES) lines.shift();
    if (!view) return;
    view.textContent = lines.join('\n');
    view.scrollTop = view.scrollHeight;
  }

  const name = (el) => {
    if (!el || !el.tagName) return 'window';
    if (el.classList.contains('xterm-helper-textarea')) return 'term';
    return el.id ? `#${el.id}` : el.tagName.toLowerCase();
  };

  // xterm drops inserted text while it believes a key is still down.
  function xtermFlags() {
    try {
      const core = panes[activePaneId].term._core;
      return ` [down=${+core._keyDownSeen} press=${+core._keyPressHandled}]`;
    } catch (_) {
      return '';
    }
  }

  function textareaState(el) {
    if (!el || el.tagName !== 'TEXTAREA') return '';
    return ` val(${el.value.length})=${quote(el.value.slice(-12))} sel=${el.selectionStart},${el.selectionEnd}`;
  }

  // Capture on window: these run before xterm cancels or stops the event.
  const listen = (type, describe) => window.addEventListener(type, (ev) => {
    if (view && view.parentNode.contains(ev.target)) return;
    add(`${type} ${describe(ev)}`);
  }, true);

  ['keydown', 'keypress', 'keyup'].forEach((type) => listen(type, (ev) =>
    `key=${quote(ev.key)} code=${ev.keyCode} char=${ev.charCode}`
    + `${ev.isComposing ? ' composing' : ''}${xtermFlags()}`));
  ['beforeinput', 'input'].forEach((type) => listen(type, (ev) =>
    `${ev.inputType} data=${quote(ev.data)}${ev.isComposing ? ' composing' : ''}`
    + `${ev.composed ? '' : ' uncomposed'}${textareaState(ev.target)}${xtermFlags()}`));
  ['compositionstart', 'compositionupdate', 'compositionend'].forEach((type) =>
    listen(type, (ev) => `data=${quote(ev.data)}${textareaState(ev.target)}`));
  ['focusin', 'focusout'].forEach((type) => listen(type, (ev) => name(ev.target)));

  if (window.visualViewport) {
    window.visualViewport.addEventListener('resize', () => {
      const vv = window.visualViewport;
      add(`viewport ${Math.round(vv.width)}x${Math.round(vv.height)}`);
    });
  }

  // What actually leaves for the pane, seen at the socket.
  const send = WebSocket.prototype.send;
  WebSocket.prototype.send = function (payload) {
    let message = null;
    try { message = JSON.parse(payload); } catch (_) {}
    const open = this.readyState === WebSocket.OPEN;
    if (message && message.type === 'input') add(`SEND ${quote(message.data)}${open ? '' : ' (closed)'}`);
    return send.call(this, payload);
  };

  window.addEventListener('DOMContentLoaded', () => {
    const panel = document.createElement('div');
    panel.style.cssText = 'position:fixed;left:0;right:0;top:0;z-index:1000;'
      + 'background:rgba(0,0,0,.85);color:#7f7;font:10px/1.3 monospace;';

    const bar = document.createElement('div');
    bar.style.cssText = 'display:flex;gap:8px;padding:4px;'
      + 'padding-top:max(4px, env(safe-area-inset-top));';
    const button = (label, action) => {
      const el = document.createElement('button');
      el.type = 'button';
      el.textContent = label;
      el.style.cssText = 'font:13px monospace;padding:4px 12px;';
      // Keep the focus, and with it the keyboard, on the terminal.
      el.addEventListener('pointerdown', (ev) => ev.preventDefault());
      el.addEventListener('click', () => action(el));
      bar.appendChild(el);
    };
    button('Copy', (el) => {
      const text = [navigator.userAgent, ...lines].join('\n');
      Promise.resolve()
        .then(() => navigator.clipboard.writeText(text))
        .then(() => { el.textContent = 'Copied'; }, () => { el.textContent = 'Copy failed'; })
        .then(() => setTimeout(() => { el.textContent = 'Copy'; }, 1500));
    });
    button('Clear', () => { lines.length = 0; view.textContent = ''; });
    button('Hide', (el) => {
      view.hidden = !view.hidden;
      el.textContent = view.hidden ? 'Show' : 'Hide';
    });

    view = document.createElement('pre');
    view.style.cssText = 'margin:0;padding:0 4px;height:28vh;overflow:auto;'
      + 'white-space:pre-wrap;word-break:break-all;';
    panel.append(bar, view);
    document.body.appendChild(panel);
    add('keylog ready');
  });
})();
