// "Send feeds to other servers" card on the Live Feeds page (talks to /api/outputs).
(function () {
    const list = document.getElementById('outputs-list');
    if (!list) return;

    let outputs = [];
    let feeds = [];
    let editing = null;        // output id being edited, or 'new'
    let draft = null;          // {stream, url} for the row being edited
    let pollTimer = null;

    const esc = s => String(s == null ? '' : s).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

    function vpnHint() {
        const h = location.hostname;
        return /^\d+\.\d+\.\d+\.\d+$/.test(h) ? h.split('.').slice(0, 2).join('.') + '.x.x' : '100.96.x.x';
    }

    function duration(s) {
        if (s == null) return '';
        if (s < 60) return `${s} s`;
        if (s < 3600) return `${Math.floor(s / 60)} min`;
        return `${Math.floor(s / 3600)} h ${Math.floor((s % 3600) / 60)} min`;
    }

    function statusHtml(o) {
        if (!o.enabled) return '<span class="out-status off">● Off</span>';
        if (o.state === 'sending') return `<span class="out-status ok">● Sending${o.sending_for_s != null ? ' · ' + duration(o.sending_for_s) : ''}</span>`;
        if (o.state === 'retrying') return `<span class="out-status warn" title="${esc(o.last_error)}">● Retrying</span>`;
        return '<span class="out-status warn">● Starting…</span>';
    }

    function editorHtml(o) {
        const d = draft;
        const opts = feeds.map(f => `<option value="${esc(f)}" ${f === d.stream ? 'selected' : ''}>${esc(f)}</option>`).join('');
        const missing = d.stream && !feeds.includes(d.stream) ? `<option value="${esc(d.stream)}" selected>${esc(d.stream)} (offline)</option>` : '';
        return `
            <div class="out-row editing">
                <div class="out-edit-fields">
                    <label>Feed
                        <select class="form-control" id="out-stream">${feeds.length || missing ? '' : '<option value="">No feeds yet</option>'}${opts}${missing}</select>
                    </label>
                    <label class="out-url-label">Send to
                        <input class="form-control" id="out-url" type="text" spellcheck="false" autocomplete="off"
                               placeholder="udp://${vpnHint()}:5000" value="${esc(d.url)}">
                    </label>
                </div>
                <div class="out-packaging" id="out-packaging" ${/^rtsp:/i.test(d.url) ? '' : 'hidden'}>
                    <label>How to send over RTSP
                        <select class="form-control" id="out-pack">
                            <option value="ts" ${d.packaging !== 'plain' ? 'selected' : ''}>Video + KLV, as one MPEG-TS track (recommended; works with MediaMTX-based servers)</option>
                            <option value="plain" ${d.packaging === 'plain' ? 'selected' : ''}>Standard video track only, no KLV (for servers that can't unpack MPEG-TS)</option>
                        </select>
                    </label>
                </div>
                <div class="out-help">
                    <b>udp://</b><i>address</i>:<i>port</i> plain UDP unicast (keeps KLV) ·
                    <b>srt://</b><i>address</i>:<i>port</i>?streamid=publish:<i>name</i> SRT (keeps KLV) ·
                    <b>rtsp://</b><i>server</i>/<i>path</i> RTSP publish (keeps KLV) ·
                    <b>rtmp://</b>… publish (video only)
                </div>
                <div class="out-error" id="out-error" hidden></div>
                <div class="out-actions">
                    <button type="button" class="btn btn-primary" data-act="save">${o ? 'Save' : 'Start sending'}</button>
                    <button type="button" class="btn btn-secondary" data-act="cancel">Cancel</button>
                </div>
            </div>`;
    }

    function rowHtml(o) {
        if (editing === o.id) return editorHtml(o);
        const err = o.enabled && o.state === 'retrying' && o.last_error ? `<div class="out-error">${esc(o.last_error)}</div>` : '';
        return `
            <div class="out-row" data-id="${esc(o.id)}">
                <div class="out-main">
                    <div class="out-line">
                        ${statusHtml(o)}
                        <span class="out-feed">${esc(o.stream)}</span>
                        <span class="out-arrow">→</span>
                        <code class="out-url">${esc(o.url)}</code>
                        <span class="out-tag ${o.keeps_klv ? 'klv' : ''}">${o.keeps_klv ? 'video + KLV' : 'video only'}${/^rtsp:/i.test(o.url) && o.packaging !== 'plain' ? ' · MPEG-TS' : ''}</span>
                        ${o.auto ? '<span class="out-tag auto" title="Pushed automatically to the upstream server">auto</span>' : ''}
                    </div>
                    ${err}
                </div>
                <div class="out-actions">
                    <label class="out-switch" title="${o.enabled ? 'Stop sending' : 'Start sending'}">
                        <input type="checkbox" data-act="toggle" ${o.enabled ? 'checked' : ''}><span></span>
                    </label>
                    ${o.auto ? '' : `<button type="button" class="btn btn-secondary btn-sm" data-act="edit">Edit</button>
                    <button type="button" class="btn btn-secondary btn-sm out-remove" data-act="remove">Remove</button>`}
                </div>
            </div>`;
    }

    function showUpstream(u) {
        const el = document.getElementById('upstream-summary');
        if (!el) return;
        el.hidden = false;
        el.innerHTML = !u.configured
            ? 'No upstream server set. Click <b>Upstream server</b> to push every feed to it automatically.'
            : !u.enabled
                ? `Automatic push to <code>${esc(u.server)}</code> (group <code>${esc(u.group)}</code>) is switched off.`
                : `Every feed is pushed automatically to <code>${esc(u.example)}</code> — ${u.feeds_sending} of ${u.feeds_total} sending.`;
        el.innerHTML += cotLine(u);
    }

    // CoT relay: CoT received on port 8087 is forwarded to the upstream server
    function cotLine(u) {
        const c = u.cot;
        if (!c) return '';
        if (!c.listening) return '<div class="cot-line">CoT relay is switched off on this restreamer.</div>';
        if (c.listen_error) return `<div class="cot-line cot-bad">CoT: ${esc(c.listen_error)}</div>`;
        const n = c.senders, up = c.upstream || {};
        let s = `CoT: listening on port <code>${c.listen_port}</code> (TCP and UDP) — ` +
                `${n} sender${n === 1 ? '' : 's'}, ${c.received.toLocaleString()} message${c.received === 1 ? '' : 's'} received`;
        if (c.last) {
            const ago = Math.max(0, Math.round(Date.now() / 1000 - c.last.time));
            s += `, last from <b>${esc(c.last.callsign || c.last.uid || c.last.from)}</b> ${ago < 60 ? ago + ' s' : Math.round(ago / 60) + ' min'} ago`;
        }
        s += '. ';
        if (up.state === 'connected') s += `Forwarding to <code>${esc(up.target)}</code> — ${c.forwarded.toLocaleString()} sent.`;
        else if (up.state === 'off') s += u.configured && !u.cot_enabled ? 'Not forwarded (switched off under Upstream server).' : 'Not forwarded: no upstream server set.';
        else s += `<span class="${up.state === 'error' ? 'cot-bad' : ''}">${esc(up.message)}</span>`;
        if (c.dropped) s += ` ${c.dropped.toLocaleString()} dropped.`;
        return `<div class="cot-line">${s}</div>`;
    }

    function render() {
        let html = outputs.map(rowHtml).join('');
        if (editing === 'new') html += editorHtml(null);
        if (!html) {
            html = '<div class="out-empty">Nothing is being sent anywhere yet. Use <b>+ Send a feed</b> to push a feed to another server.</div>';
        }
        list.innerHTML = html;
        if (editing) {
            const sel = document.getElementById('out-stream');
            const url = document.getElementById('out-url');
            if (sel) sel.addEventListener('change', () => { draft.stream = sel.value; });
            const pack = document.getElementById('out-pack');
            if (pack) pack.addEventListener('change', () => { draft.packaging = pack.value; });
            if (url) {
                url.addEventListener('input', () => {
                    draft.url = url.value;
                    const box = document.getElementById('out-packaging');
                    if (box) box.hidden = !/^rtsp:/i.test(url.value.trim());
                });
                url.addEventListener('keydown', e => { if (e.key === 'Enter') save(); if (e.key === 'Escape') cancel(); });
            }
        }
    }

    // Background refresh: while a row is being edited, leave the page alone so the
    // form doesn't reset under the user (dropdowns closing, cursor jumping).
    async function refresh(fromPoll) {
        try {
            const [o, s, up] = await Promise.all([
                fetch('/api/outputs').then(r => r.ok ? r.json() : outputs),
                fetch('/api/streams').then(r => r.ok ? r.json() : null).catch(() => null),
                fetch('/api/upstream').then(r => r.ok ? r.json() : null).catch(() => null),
            ]);
            if (up) showUpstream(up);
            outputs = Array.isArray(o) ? o : outputs;
            if (Array.isArray(s)) feeds = s.map(x => x.name).sort();
        } catch (e) { /* offline: keep showing the last state */ }
        if (!(fromPoll && editing)) render();
    }

    function schedule() {
        clearTimeout(pollTimer);
        pollTimer = setTimeout(async () => { if (!document.hidden) await refresh(true); schedule(); }, 3000);
    }

    function showError(msg) {
        const el = document.getElementById('out-error');
        if (el) { el.textContent = msg; el.hidden = false; }
    }

    async function save() {
        if (!draft) return;
        draft.stream = (document.getElementById('out-stream') || {}).value || draft.stream;
        draft.url = ((document.getElementById('out-url') || {}).value || '').trim();
        draft.packaging = (document.getElementById('out-pack') || {}).value || draft.packaging || 'ts';
        const isNew = editing === 'new';
        const resp = await fetch(isNew ? '/api/outputs' : `/api/outputs/${encodeURIComponent(editing)}`, {
            method: isNew ? 'POST' : 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(Object.assign({ stream: draft.stream, url: draft.url, packaging: draft.packaging || 'ts' }, isNew ? { enabled: true } : {})),
        }).catch(() => null);
        if (!resp) return showError('Could not reach the restreamer.');
        if (!resp.ok) {
            const e = await resp.json().catch(() => ({}));
            return showError(e.error || 'Could not save.');
        }
        editing = null; draft = null;
        await refresh();
    }

    function cancel() { editing = null; draft = null; render(); }

    function add(streamName) {
        editing = 'new';
        draft = { stream: streamName || feeds[0] || '', url: '', packaging: 'ts' };
        render();
        const card = document.getElementById('outputs-card');
        if (card) card.scrollIntoView({ behavior: 'smooth', block: 'center' });
        setTimeout(() => { const u = document.getElementById('out-url'); if (u) u.focus(); }, 300);
    }

    list.addEventListener('click', async e => {
        const act = e.target.dataset && e.target.dataset.act;
        if (!act || act === 'toggle') return;
        if (act === 'save') return save();
        if (act === 'cancel') return cancel();
        const row = e.target.closest('.out-row');
        const o = row && outputs.find(x => x.id === row.dataset.id);
        if (!o) return;
        if (act === 'edit') {
            editing = o.id; draft = { stream: o.stream, url: o.url, packaging: o.packaging || 'ts' };
            render();
            const u = document.getElementById('out-url'); if (u) u.focus();
        } else if (act === 'remove') {
            if (!confirm(`Stop sending "${o.stream}" to ${o.url} and remove it?`)) return;
            await fetch(`/api/outputs/${encodeURIComponent(o.id)}`, { method: 'DELETE' });
            await refresh();
        }
    });

    list.addEventListener('change', async e => {
        if (!(e.target.dataset && e.target.dataset.act === 'toggle')) return;
        const row = e.target.closest('.out-row');
        await fetch(`/api/outputs/${encodeURIComponent(row.dataset.id)}`, {
            method: 'PUT', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ enabled: e.target.checked }),
        });
        await refresh();
    });

    document.getElementById('add-output').addEventListener('click', () => add());

    window.takOutputs = { add, refresh };
    refresh().then(schedule);
})();
