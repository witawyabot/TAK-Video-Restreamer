// CoT page: live list of received CoT, a window with one message's XML and its
// marker on the map, and the settings for forwarding to a TAK Server.
(function () {
    const $ = id => document.getElementById(id);
    const MAX_ROWS = 500;

    async function api(method, url, body) {
        const form = body instanceof FormData;
        const r = await fetch(url, { method, cache: 'no-store',
            headers: body && !form ? { 'Content-Type': 'application/json' } : {},
            body: body ? (form ? body : JSON.stringify(body)) : undefined });
        if (r.status === 401) { location.href = '/login'; throw new Error('Signed out'); }
        const j = await r.json().catch(() => ({}));
        if (!r.ok) throw new Error(j.error || 'Error ' + r.status);
        return j;
    }

    // ---- what a CoT type means ---------------------------------------------
    const AFFIL = { f: 'Friendly', a: 'Friendly', h: 'Hostile', s: 'Suspect', j: 'Suspect', k: 'Hostile', n: 'Neutral', u: 'Unknown', p: 'Unknown', o: 'Unknown' };
    const DIM = { A: 'air', G: 'ground', S: 'sea surface', U: 'subsurface', P: 'space', F: 'special operations' };
    const KNOWN = [['t-x-c-t', 'Ping'], ['t-x-d-d', 'Delete marker'], ['t-', 'System message'], ['b-t-f', 'Chat'],
                   ['b-m-p-s-p-i', 'Sensor point (SPI)'], ['b-m-p-s-p-loc', 'Sensor location'], ['b-m-p-w', 'Waypoint'],
                   ['b-m-p', 'Map point'], ['b-m-r', 'Route'], ['b-a-', 'Alert'], ['b-r-f-h-c', 'Casevac'],
                   ['b-i-v', 'Video link'], ['b-f-t', 'File transfer'], ['u-d-', 'Drawing'], ['u-rb-', 'Range and bearing']];
    function describe(type) {
        const p = (type || '').split('-');
        if (p[0] === 'a' && AFFIL[p[1]]) return AFFIL[p[1]] + (DIM[p[2]] ? ' ' + DIM[p[2]] : '');
        const k = KNOWN.find(([pre]) => (type || '').startsWith(pre));
        return k ? k[1] : 'Other';
    }

    // ---- live list -----------------------------------------------------------
    let rows = [], latest = null, paused = false, clearedAt = 0;
    const tbody = $('cot-rows');
    const clock = t => new Date(t * 1000).toLocaleTimeString([], { hour12: false });

    function matches(m) {
        const q = $('cot-filter').value.trim().toLowerCase();
        return !q || [m.callsign, m.type, describe(m.type), m.uid, m.from].some(v => (v || '').toLowerCase().includes(q));
    }
    function cell(cls, text, sub) {
        const td = document.createElement('td');
        if (cls) td.className = cls;
        td.textContent = text;
        if (sub) { const s = document.createElement('small'); s.textContent = sub; td.append(s); }
        return td;
    }
    function row(m) {
        const tr = document.createElement('tr');
        const uid = cell('mono uid opt', m.uid || '—');
        uid.title = m.uid || '';
        tr.append(cell('mono', clock(m.time)), cell('', m.callsign || '—'), cell('', describe(m.type), m.type), uid,
                  cell('mono opt', m.position ? toMGRS(m.position[0], m.position[1]) : 'No position'), cell('mono opt', m.from));
        const td = document.createElement('td'), b = document.createElement('button');
        b.type = 'button'; b.className = 'btn btn-secondary'; b.textContent = 'View';
        b.setAttribute('aria-label', 'View message from ' + (m.callsign || m.uid || m.from));
        b.addEventListener('click', () => view(m.id));
        td.append(b); tr.append(td);
        return tr;
    }
    function emptyText() {
        $('cot-empty').hidden = !!tbody.children.length;
        $('cot-empty').textContent = rows.length ? 'No message matches the filter.' : paused ? 'Paused.' : 'Waiting for CoT…';
    }
    function redraw() { tbody.replaceChildren(...rows.filter(matches).map(row)); emptyText(); }

    async function poll() {
        try {
            const d = await api('GET', `/api/cot/messages?limit=${MAX_ROWS}` + (latest !== null ? '&after=' + latest : ''));
            showStatus(d.status);
            if (!paused) {
                latest = d.latest;
                const fresh = d.messages.filter(m => m.id > clearedAt);
                if (fresh.length) {
                    rows = fresh.concat(rows).slice(0, MAX_ROWS);
                    tbody.prepend(...fresh.filter(matches).map(row));
                    while (tbody.children.length > MAX_ROWS) tbody.lastChild.remove();
                }
                emptyText();
            } else {
                const n = d.messages.length;
                $('cot-pause').textContent = n ? `Resume (${n}${n >= MAX_ROWS ? '+' : ''} new)` : 'Resume';
            }
        } catch (e) {
            $('cot-in').textContent = 'Can’t reach the restreamer. Trying again…';
            $('cot-in').className = 'cot-note bad';
        }
        setTimeout(poll, 1000);
    }
    $('cot-filter').addEventListener('input', redraw);
    $('cot-pause').addEventListener('click', () => {
        paused = !paused;
        $('cot-pause').textContent = paused ? 'Resume' : 'Pause';
        emptyText();
    });
    $('cot-clear').addEventListener('click', () => { clearedAt = latest || 0; rows = []; redraw(); });

    function showStatus(s) {
        if (!s) return;
        const inEl = $('cot-in'), up = s.upstream || {}, upEl = $('cot-up');
        inEl.className = 'cot-note' + (s.listen_error ? ' bad' : '');
        inEl.textContent = !s.listening ? 'Receiving CoT is switched off on this restreamer.' : s.listen_error ||
            `Listening on port ${s.listen_port} (TCP and UDP). ${s.senders} sender${s.senders === 1 ? '' : 's'}, ` +
            `${s.received.toLocaleString()} message${s.received === 1 ? '' : 's'} received.`;
        showRefused(s.refused || []);
        upEl.className = 'cot-note' + (up.state === 'error' ? ' bad' : up.state === 'connected' ? ' ok' : '');
        upEl.textContent = (up.message || '') + (up.state === 'connected' ? ` ${s.forwarded.toLocaleString()} forwarded.` : '') +
            (s.queued ? ` ${s.queued.toLocaleString()} waiting to be sent.` : '');
    }

    // ---- who may send -----------------------------------------------------------
    let refusedShown = '';
    function showRefused(list) {
        const key = JSON.stringify(list.map(r => [r.address, r.count]));
        if (key === refusedShown) return;
        refusedShown = key;
        $('cl-refused').hidden = !list.length;
        $('cl-refused-list').replaceChildren(...list.slice(0, 10).map(r => {
            const div = document.createElement('div'), b = document.createElement('button');
            div.className = 'cot-tools'; div.style.marginBottom = '.3rem';
            b.type = 'button'; b.className = 'btn btn-secondary'; b.textContent = 'Add to the list';
            b.setAttribute('aria-label', `Add ${r.address} to the list`);
            b.addEventListener('click', () => {
                const lines = $('cl-list').value.split('\n').map(x => x.trim()).filter(Boolean);
                if (!lines.includes(r.address)) lines.push(r.address);
                $('cl-list').value = lines.join('\n');
                $('cl-saved').textContent = 'Press Save to accept it.';
            });
            const who = document.createElement('span');
            who.textContent = `${r.address} (${r.count.toLocaleString()} time${r.count === 1 ? '' : 's'})`;
            div.append(who, b);
            return div;
        }));
    }
    $('cl-on').addEventListener('change', () => { $('cl-box').hidden = !$('cl-on').checked; });
    $('cl-save').addEventListener('click', async () => {
        $('cl-err').textContent = ''; $('cl-saved').textContent = '';
        try {
            showLimit(await api('PUT', '/api/cot/settings', { limit: $('cl-on').checked, allow: $('cl-list').value.split(/[\n,;]/) }));
            $('cl-saved').textContent = 'Saved.';
            setTimeout(() => { $('cl-saved').textContent = ''; }, 4000);
        } catch (e) { $('cl-err').textContent = e.message; }
    });
    function showLimit(s) {
        $('cl-on').checked = s.limit;
        $('cl-box').hidden = !s.limit;
        $('cl-list').value = s.allow.join('\n');
    }

    // ---- one message: XML + marker on the map -------------------------------
    const TEAM = { white: '#ffffff', yellow: '#ffff00', orange: '#ff7700', magenta: '#ff00ff', red: '#ff0000', maroon: '#7f0000', purple: '#7f007f',
                   'dark blue': '#00007f', blue: '#0000ff', cyan: '#00ffff', teal: '#007f7f', green: '#00ff00', 'dark green': '#007f00', brown: '#a0714f' };
    const AFF_COLOR = { Friendly: '#80e0ff', Hostile: '#ff8080', Suspect: '#ff8080', Neutral: '#aaffaa', Unknown: '#ffff80' };

    class CotMap extends KlvMap {
        constructor(box) {
            super(box, null, { zoom: 15 });
            this.followBtn.title = 'Centre on the marker';
        }
        show(marker) {
            this.marker = marker;
            this.center = marker.position;
            this.z = 15;
            this.setFollow(true);
            this.statusEl.hidden = !!marker.position;
            this.statusEl.textContent = 'This message has no position, so there is nothing to show on the map.';
            this.infoEl.hidden = !marker.position;
            this.infoEl.textContent = marker.position ? marker.info : '';
            this.render();
        }
        update() {                       // the "centre" button
            if (this.marker) this.center = this.marker.position;
            this.setFollow(true);
            this.render();
        }
        render() {
            super.render();              // background imagery
            const m = this.marker, w = this.root.clientWidth, h = this.root.clientHeight;
            if (!m || !m.position || !this.center || !w || !h) return;
            const ctx = this.canvas.getContext('2d');
            const c = KlvMap.project(this.center[0], this.center[1], this.z), p = KlvMap.project(m.position[0], m.position[1], this.z);
            const x = p[0] - c[0] + w / 2, y = p[1] - c[1] + h / 2;
            ctx.save();
            ctx.translate(x, y);
            if (m.course != null) {      // direction of travel
                ctx.save(); ctx.rotate(m.course * Math.PI / 180);
                ctx.beginPath(); ctx.moveTo(0, -27); ctx.lineTo(7, -15); ctx.lineTo(-7, -15); ctx.closePath();
                ctx.fillStyle = '#fff'; ctx.fill(); ctx.strokeStyle = '#000'; ctx.lineWidth = 1.5; ctx.stroke();
                ctx.restore();
            }
            ctx.beginPath();             // frame shape by affiliation; team members are round
            if (m.team || !m.affiliation) ctx.arc(0, 0, 10, 0, 2 * Math.PI);
            else if (m.affiliation === 'Hostile' || m.affiliation === 'Suspect') { ctx.moveTo(0, -14); ctx.lineTo(14, 0); ctx.lineTo(0, 14); ctx.lineTo(-14, 0); ctx.closePath(); }
            else if (m.affiliation === 'Neutral') ctx.rect(-11, -11, 22, 22);
            else if (m.affiliation === 'Friendly') ctx.rect(-15, -10, 30, 20);
            else ctx.arc(0, 0, 12, 0, 2 * Math.PI);
            ctx.fillStyle = m.color; ctx.fill();
            ctx.strokeStyle = '#fff'; ctx.lineWidth = 4; ctx.stroke();
            ctx.strokeStyle = '#000'; ctx.lineWidth = 2; ctx.stroke();
            ctx.beginPath(); ctx.arc(0, 0, 2.5, 0, 2 * Math.PI); ctx.fillStyle = '#000'; ctx.fill();
            ctx.font = '600 13px system-ui, sans-serif'; ctx.textAlign = 'center'; ctx.textBaseline = 'top';
            ctx.lineWidth = 3.5; ctx.lineJoin = 'round'; ctx.strokeStyle = '#000'; ctx.strokeText(m.label, 0, 18);
            ctx.fillStyle = '#fff'; ctx.fillText(m.label, 0, 18);
            ctx.restore();
        }
    }

    function parse(xml) {
        const doc = new DOMParser().parseFromString(xml, 'application/xml');
        return doc.querySelector('parsererror') ? null : doc.documentElement;
    }
    const escText = s => s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
    const escAttr = s => escText(s).replace(/"/g, '&quot;').replace(/\n/g, '&#10;');
    function pretty(node, pad = '') {
        if (node.nodeType === Node.COMMENT_NODE) return `${pad}<!--${node.data}-->`;
        if (node.nodeType !== Node.ELEMENT_NODE) return node.textContent.trim() ? pad + escText(node.textContent.trim()) : '';
        const open = `${pad}<${node.nodeName}` + [...node.attributes].map(a => ` ${a.name}="${escAttr(a.value)}"`).join('');
        const kids = [...node.childNodes];
        if (!kids.some(k => k.nodeType === Node.ELEMENT_NODE || k.nodeType === Node.COMMENT_NODE)) {
            const text = node.textContent;       // text is kept exactly as sent
            return text ? `${open}>${escText(text)}</${node.nodeName}>` : open + '/>';
        }
        return `${open}>\n${kids.map(k => pretty(k, pad + '  ')).filter(Boolean).join('\n')}\n${pad}</${node.nodeName}>`;
    }

    let map = null, current = null, backTo = null;
    async function view(id) {
        let m;
        try { m = await api('GET', '/api/cot/messages/' + id); } catch (e) { alert(e.message); return; }
        current = m;
        const ev = parse(m.xml);
        const get = (sel, attr) => { const e = ev && ev.querySelector(sel); return e ? e.getAttribute(attr) : null; };
        const num = (sel, attr) => { const v = parseFloat(get(sel, attr)); return isFinite(v) ? v : null; };
        const name = m.callsign || m.uid || 'CoT message';
        $('cv-title').textContent = name;
        $('cv-sub').textContent = `${describe(m.type)} (${m.type || 'no type'}) · received ${clock(m.time)} from ${m.from}`;
        $('cv-xml').textContent = ev ? pretty(ev) : m.xml;
        $('cv-copy').textContent = 'Copy XML';
        if ($('cot-view').hidden) backTo = document.activeElement;
        $('cot-view').hidden = false;
        $('cv-xml').scrollTop = 0;
        $('cv-close').focus();

        const affiliation = (m.type || '').startsWith('a-') ? AFFIL[m.type.split('-')[1]] || 'Unknown' : null;
        const team = (get('__group', 'name') || '').toLowerCase();
        const alt = num('point', 'hae'), speed = num('track', 'speed'), course = num('track', 'course');
        const info = [];
        if (m.position) {
            info.push(toMGRS(m.position[0], m.position[1]));
            if (alt !== null && Math.abs(alt) < 999999) info.push(`${Math.round(alt).toLocaleString()} m HAE`);
            if (speed !== null && speed >= 0) info.push(`${speed.toFixed(1)} m/s`);
            if (course !== null) info.push(`${Math.round(course)}°`);
        }
        if (!map) map = new CotMap($('cv-map'));
        map.show({ position: m.position, label: name, affiliation, team: TEAM[team] ? team : null,
                   color: TEAM[team] || AFF_COLOR[affiliation] || '#ffffff', course, info: info.join(' · ') });
    }
    function closeView() {
        $('cot-view').hidden = true;
        if (backTo && backTo.isConnected) backTo.focus();
    }
    $('cv-close').addEventListener('click', closeView);
    $('cot-view').addEventListener('click', e => { if (e.target === $('cot-view')) closeView(); });
    document.addEventListener('keydown', e => { if (e.key === 'Escape' && !$('cot-view').hidden) closeView(); });
    $('cv-copy').addEventListener('click', async () => {
        let ok = false;
        try { await navigator.clipboard.writeText(current.xml); ok = true; }
        catch (e) {                      // plain http pages have no clipboard access
            const t = document.createElement('textarea');
            t.value = current.xml; $('cot-view').append(t); t.select();
            ok = document.execCommand('copy'); t.remove();
        }
        $('cv-copy').textContent = ok ? 'Copied' : 'Copy failed';
    });

    // ---- forwarding settings --------------------------------------------------
    function showCerts(certs) {
        for (const box of document.querySelectorAll('.cot-cert')) {
            const c = certs[box.dataset.kind], info = box.querySelector('[data-role=info]');
            box.querySelector('[data-role=rm]').hidden = !c;
            const old = c && c.expires && c.expires * 1000 < Date.now();
            info.className = 'cot-note ' + (!c ? '' : old ? 'bad' : 'ok');
            info.textContent = !c ? 'Not uploaded yet.' : `${c.name}` + (c.issuer && c.issuer !== c.name ? `, issued by ${c.issuer}` : '') +
                (c.expires ? `. ${old ? 'Expired' : 'Valid until'} ${new Date(c.expires * 1000).toLocaleDateString()}.` : '.');
        }
    }
    function showSettings(s) {
        $('cs-on').checked = s.enabled;
        $('cs-server').value = s.server;
        $('cs-server').placeholder = s.upstream_server ? `Same as upstream server (${s.upstream_server})` : 'e.g. tak.example.com';
        $('cs-port').value = s.port;
        $('cs-tls').checked = s.tls;
        $('cs-name').checked = s.check_name;
        $('cs-certs').hidden = !s.tls;
        showCerts(s.certs);
    }
    $('cs-tls').addEventListener('change', () => {
        const on = $('cs-tls').checked, port = $('cs-port');
        $('cs-certs').hidden = !on;
        if (on && port.value === '8087') port.value = '8089';          // TAK Server's usual ports
        else if (!on && port.value === '8089') port.value = '8087';
    });
    $('cs-save').addEventListener('click', async () => {
        $('cs-err').textContent = ''; $('cs-saved').textContent = '';
        try {
            showSettings(await api('PUT', '/api/cot/settings', { enabled: $('cs-on').checked, server: $('cs-server').value,
                                                                 port: $('cs-port').value, tls: $('cs-tls').checked,
                                                                 check_name: $('cs-name').checked }));
            $('cs-saved').textContent = 'Saved.';
            setTimeout(() => { $('cs-saved').textContent = ''; }, 4000);
        } catch (e) { $('cs-err').textContent = e.message; }
    });
    for (const box of document.querySelectorAll('.cot-cert')) {
        const part = r => box.querySelector(`[data-role=${r}]`), url = '/api/cot/cert/' + box.dataset.kind;
        const run = async fn => {
            part('err').textContent = ''; part('up').disabled = true;
            // only the certificate boxes are refreshed: other settings may not be saved yet
            try { showCerts((await fn()).certs); } catch (e) { part('err').textContent = e.message; } finally { part('up').disabled = false; }
        };
        part('up').addEventListener('click', () => run(async () => {
            if (!part('file').files[0]) throw new Error('Choose a certificate file first.');
            const f = new FormData();
            f.append('file', part('file').files[0]);
            f.append('password', part('pass').value);
            if (part('key') && part('key').files[0]) f.append('key', part('key').files[0]);
            const r = await api('POST', url, f);
            part('file').value = ''; part('pass').value = ''; if (part('key')) part('key').value = '';
            return r;
        }));
        part('rm').addEventListener('click', () => { if (confirm('Remove this certificate from the restreamer?')) run(() => api('DELETE', url)); });
    }

    $('logout-link').addEventListener('click', e => {
        e.preventDefault();
        fetch('/api/auth/logout', { method: 'POST' }).finally(() => { location.href = '/login'; });
    });
    api('GET', '/api/cot/settings').then(s => { showSettings(s); showLimit(s); }).catch(e => { $('cs-err').textContent = e.message; });
    poll();
})();
