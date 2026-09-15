(function () {
  var s = document.currentScript;
  // `data-receptio-key` is the documented name, and the one the dashboard hands
  // out; it is namespaced because this tag lands on someone else's page next to
  // scripts we have never seen. `data-key` is accepted too — it is what the
  // first version read, and a client who already pasted that should not break.
  var key = s && (s.getAttribute('data-receptio-key') || s.getAttribute('data-recepta-key') || s.getAttribute('data-key'));
  if (!key) return console.error('[Receptio] lipseste data-receptio-key');
  var BASE = '__BASE__';
  var sid = localStorage.getItem('recepta_sid');
  if (!sid) { sid = 'w' + Math.random().toString(36).slice(2) + Date.now().toString(36); localStorage.setItem('recepta_sid', sid); }

  var css = document.createElement('style');
  css.textContent = '.rcp-b{position:fixed;right:20px;bottom:20px;width:56px;height:56px;border-radius:50%;background:#7C3AED;border:0;cursor:pointer;z-index:2147483000;box-shadow:0 8px 30px rgba(124,58,237,.45)}'
   + '.rcp-p{position:fixed;right:20px;bottom:88px;width:360px;max-width:calc(100vw - 40px);height:520px;max-height:calc(100vh - 120px);background:#1B1440;border:1px solid rgba(167,139,250,.18);border-radius:18px;display:none;flex-direction:column;overflow:hidden;z-index:2147483000;font:14px/1.45 system-ui,sans-serif;color:#F6F3FF}'
   + '.rcp-p.on{display:flex}.rcp-h{padding:14px 16px;border-bottom:1px solid rgba(167,139,250,.14);font-weight:600}'
   + '.rcp-m{flex:1;overflow-y:auto;padding:14px;display:flex;flex-direction:column;gap:9px}'
   + '.rcp-i{border-top:1px solid rgba(167,139,250,.14);padding:10px;display:flex;gap:8px}'
   + '.rcp-i input{flex:1;background:rgba(255,255,255,.05);border:1px solid rgba(167,139,250,.16);border-radius:999px;padding:10px 14px;color:#fff;outline:none;font:inherit}'
   + '.rcp-i button{background:#7C3AED;border:0;color:#fff;border-radius:999px;padding:0 16px;cursor:pointer;font:inherit}'
   + '.rcp-x{max-width:82%;padding:9px 13px;border-radius:14px;white-space:pre-wrap}'
   + '.rcp-ai{align-self:flex-start;background:#271c53}.rcp-me{align-self:flex-end;background:#3a2f66}';
  document.head.appendChild(css);

  var btn = document.createElement('button'); btn.className = 'rcp-b'; btn.setAttribute('aria-label','Deschide chat');
  btn.innerHTML = '<svg width="24" height="24" viewBox="0 0 24 24" fill="none" style="margin:auto"><path d="M21 12a8 8 0 0 1-8 8H7l-4 3V12a8 8 0 0 1 8-8h2a8 8 0 0 1 8 8Z" stroke="#fff" stroke-width="1.7" stroke-linejoin="round"/></svg>';
  var panel = document.createElement('div'); panel.className = 'rcp-p';
  panel.innerHTML = '<div class="rcp-h">Asistent</div><div class="rcp-m"></div>'
    + '<form class="rcp-i"><input placeholder="Scrie un mesaj" aria-label="Mesaj"><button type="submit">Trimite</button></form>';
  document.body.appendChild(btn); document.body.appendChild(panel);

  var box = panel.querySelector('.rcp-m');
  function add(text, mine) {
    var d = document.createElement('div');
    d.className = 'rcp-x ' + (mine ? 'rcp-me' : 'rcp-ai');
    d.textContent = text; box.appendChild(d); box.scrollTop = box.scrollHeight; return d;
  }

  var opened = false;
  btn.onclick = function () {
    panel.classList.toggle('on');
    if (!opened && panel.classList.contains('on')) {
      opened = true;
      fetch(BASE + '/widget/' + key + '/config').then(function (r) { return r.json(); })
        .then(function (c) { panel.querySelector('.rcp-h').textContent = c.name; add(c.greeting, false); })
        .catch(function () { add('Bună ziua! Cu ce vă pot ajuta?', false); });
    }
  };

  panel.querySelector('form').onsubmit = function (e) {
    e.preventDefault();
    var input = panel.querySelector('input');
    var text = input.value.trim(); if (!text) return;
    input.value = ''; add(text, true);
    var target = add('…', false);

    fetch(BASE + '/widget/chat', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ key: key, session: sid, message: text })
    }).then(function (res) {
      if (!res.ok || !res.body) throw new Error('http ' + res.status);
      var reader = res.body.getReader(), dec = new TextDecoder(), out = '', buf = '';
      var TOOL = { find_available_slots: 'verific agenda…', book_appointment: 'notez programarea…',
                   cancel_appointment: 'anulez programarea…', search_knowledge: 'caut în documente…' };
      target.textContent = '';
      function handle(p) {
        if (typeof p.delta === 'string') { out += p.delta; target.textContent = out; }
        else if (p.tool && !out) { target.textContent = TOOL[p.tool] || 'o clipă…'; }
        box.scrollTop = box.scrollHeight;
      }
      (function pump() {
        return reader.read().then(function (r) {
          // An SSE frame can arrive split across two reads. Buffer, and only
          // parse what ends in a blank line; the tail waits for the next read.
          buf += r.done ? '' : dec.decode(r.value, { stream: true });
          var frames = buf.split('\n\n'); buf = r.done ? '' : frames.pop();
          frames.forEach(function (frame) {
            var line = frame.split('\n').filter(function (l) { return l.indexOf('data:') === 0; })[0];
            if (!line) return;
            try { handle(JSON.parse(line.slice(5))); } catch (err) {}
          });
          if (r.done) { if (!out) target.textContent = 'Momentan nu pot răspunde. Încercați din nou.'; return; }
          return pump();
        });
      })();
    }).catch(function () { target.textContent = 'Momentan nu pot răspunde. Încercați din nou.'; });
  };
})();
