// Start-up prompts: 1) replace the default admin password, 2) set the upstream
// ("parent") server that every feed is pushed to automatically.
(function () {
    const esc = s => String(s == null ? '' : s).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

    function modal(html) {
        const ov = document.createElement('div');
        ov.className = 'fr-overlay';
        ov.innerHTML = `<div class="fr-box" role="dialog" aria-modal="true">${html}</div>`;
        document.body.appendChild(ov);
        const first = ov.querySelector('input');
        if (first) setTimeout(() => first.focus(), 50);
        return ov;
    }

    function passwordPrompt() {
        return new Promise(() => {
            const ov = modal(`
                <h2>Set a new password</h2>
                <p>This restreamer still uses the default password. Choose a new one before continuing.
                   You'll use it to sign in from now on.</p>
                <label>New password<input type="password" id="fr-pw1" autocomplete="new-password" minlength="8"></label>
                <label>Type it again<input type="password" id="fr-pw2" autocomplete="new-password"></label>
                <div class="fr-hint">At least 8 characters.</div>
                <div class="fr-error" id="fr-pw-err" hidden></div>
                <div class="fr-actions"><button type="button" class="btn btn-primary" id="fr-pw-save">Save password</button></div>`);
            const err = ov.querySelector('#fr-pw-err');
            const show = m => { err.textContent = m; err.hidden = false; };
            async function save() {
                const a = ov.querySelector('#fr-pw1').value, b = ov.querySelector('#fr-pw2').value;
                if (a.length < 8) return show('The password must be at least 8 characters.');
                if (a !== b) return show('The two passwords don’t match.');
                const r = await fetch('/api/auth/password', {
                    method: 'POST', headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ current: 'changeme', new: a }),
                }).catch(() => null);
                if (!r) return show('Could not reach the restreamer.');
                const d = await r.json().catch(() => ({}));
                if (!r.ok) return show(d.error || 'Could not change the password.');
                location.reload();      // nothing else worked until now
            }
            ov.querySelector('#fr-pw-save').addEventListener('click', save);
            ov.addEventListener('keydown', e => { if (e.key === 'Enter') save(); });
        });
    }

    function upstreamPrompt(u, fromStartup) {
        return new Promise(resolve => {
            const ov = modal(`
                <h2>Upstream server</h2>
                <p>Every feed on this restreamer is pushed to the upstream server automatically, with video and KLV,
                   so nobody has to set the upstream up to pull it.</p>
                <label>Upstream server address<input type="text" id="fr-up-server" spellcheck="false" placeholder="10.1.2.3" value="${esc(u.server)}"></label>
                <label>Group name<input type="text" id="fr-up-group" spellcheck="false" placeholder="TEAM1" value="${esc(u.group)}"></label>
                <div class="fr-hint">Each feed is sent to <code id="fr-up-example"></code></div>
                ${u.configured ? `<label class="fr-check"><input type="checkbox" id="fr-up-on" ${u.enabled ? 'checked' : ''}> Push feeds to this server</label>` : ''}
                <label class="fr-check"><input type="checkbox" id="fr-up-cot" ${u.cot_enabled !== false ? 'checked' : ''}>
                    Also forward CoT (map markers) received on port ${esc((u.cot && u.cot.listen_port) || 8087)} to the upstream server. More CoT settings are on the CoT page.</label>
                <label id="fr-up-cot-port-row">Upstream server's CoT port (${u.cot_tls ? 'TLS' : 'TCP'})<input type="number" id="fr-up-cot-port" min="1" max="65535" value="${esc(u.cot_port || 8087)}"></label>
                <div class="fr-error" id="fr-up-err" hidden></div>
                <div class="fr-actions">
                    <button type="button" class="btn btn-primary" id="fr-up-save">${u.configured ? 'Save' : 'Start pushing'}</button>
                    <button type="button" class="btn btn-secondary" id="fr-up-later">${fromStartup ? 'Not now' : 'Cancel'}</button>
                </div>`);
            const $ = s => ov.querySelector(s);
            const err = $('#fr-up-err');
            const preview = () => {
                const s = ($('#fr-up-server').value.trim().replace(/^rtsp:\/\//i, '').replace(/\/+$/, '')) || 'SERVER';
                const g = $('#fr-up-group').value.trim() || 'GROUP';
                $('#fr-up-example').textContent = `rtsp://${s}/FEEDNAME/group/${g}`;
            };
            preview();
            const cotRow = () => { $('#fr-up-cot-port-row').style.display = $('#fr-up-cot').checked ? '' : 'none'; };
            cotRow();
            $('#fr-up-cot').addEventListener('change', cotRow);
            $('#fr-up-server').addEventListener('input', preview);
            $('#fr-up-group').addEventListener('input', preview);
            const close = () => { ov.remove(); if (window.takOutputs) window.takOutputs.refresh(); resolve(); };
            async function save() {
                const body = { server: $('#fr-up-server').value, group: $('#fr-up-group').value, enabled: $('#fr-up-on') ? $('#fr-up-on').checked : true,
                               cot_enabled: $('#fr-up-cot').checked, cot_port: parseInt($('#fr-up-cot-port').value, 10) || 8087 };
                const r = await fetch('/api/upstream', { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) }).catch(() => null);
                if (!r) { err.textContent = 'Could not reach the restreamer.'; err.hidden = false; return; }
                const d = await r.json().catch(() => ({}));
                if (!r.ok) { err.textContent = d.error || 'Could not save.'; err.hidden = false; return; }
                close();
            }
            $('#fr-up-save').addEventListener('click', save);
            $('#fr-up-later').addEventListener('click', async () => {
                if (fromStartup) await fetch('/api/upstream/dismiss', { method: 'POST' }).catch(() => null);
                close();
            });
            ov.addEventListener('keydown', e => { if (e.key === 'Enter') save(); });
        });
    }

    async function openUpstream() {
        const u = await fetch('/api/upstream').then(r => r.json()).catch(() => null);
        if (u) await upstreamPrompt(u, false);
    }

    async function run() {
        try {
            const me = await fetch('/api/auth/me').then(r => r.ok ? r.json() : null);
            if (!me) return;                       // not signed in
            if (me.default_password) await passwordPrompt();
            const u = await fetch('/api/upstream').then(r => r.ok ? r.json() : null);
            if (u && u.prompt) await upstreamPrompt(u, true);
        } catch (e) { /* never block the page */ }
    }

    window.takFirstRun = { openUpstream };
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', run); else run();
})();
