// Adds a "Stop app" item to the top menu (next to "Log out") that shuts the
// whole restreamer down: web server, MediaMTX, recordings in progress, tray icon.
(function () {
    function addButton() {
        const logout = document.getElementById('logout-link');
        if (!logout || document.getElementById('stop-app-link')) return;
        const link = document.createElement('a');
        link.href = '#';
        link.id = 'stop-app-link';
        link.className = 'nav-link';
        link.textContent = 'Stop app';
        link.title = 'Shut down TAK Video Restreamer on this computer';
        link.style.color = 'var(--accent-danger)';
        link.addEventListener('click', (e) => { e.preventDefault(); stopApp(); });
        logout.parentNode.insertBefore(link, logout);
    }

    // Raspberry Pi / Linux install: a "VPN" page for pasting a VPN configuration
    function addVpnLink() {
        const nav = document.querySelector('.header-nav');
        if (!nav || nav.querySelector('a[href="/vpn"]')) return;
        const link = document.createElement('a');
        link.href = '/vpn';
        link.className = 'nav-link' + (location.pathname === '/vpn' ? ' active' : '');
        link.textContent = 'VPN';
        const settings = nav.querySelector('a[href="/settings"]');
        const before = settings ? settings.nextSibling : document.getElementById('logout-link');
        nav.insertBefore(link, before);
    }

    function showStopped(message) {
        document.body.innerHTML = '';
        const box = document.createElement('div');
        box.style.cssText = 'max-width:520px;margin:15vh auto;padding:32px;text-align:center;' +
            'background:var(--surface,#111820);border:1px solid var(--border-color,#333);border-radius:12px;' +
            'color:var(--text-primary,#eee);font-family:inherit;line-height:1.5';
        box.innerHTML = '<h2 style="margin:0 0 12px">TAK Video Restreamer</h2><p id="stop-msg"></p>' +
            '<p style="color:var(--text-secondary,#999);font-size:.9rem;margin-top:16px">' +
            'To start it again, double-click <b>Start TAK Video Restreamer</b> in the TAK Video Restreamer folder.</p>';
        document.body.appendChild(box);
        document.getElementById('stop-msg').textContent = message;
    }

    async function stopApp() {
        if (!confirm('Stop TAK Video Restreamer?\n\nAll video feeds stop for everyone watching, ' +
                     'and any recording in progress is ended.')) return;
        let resp;
        try {
            resp = await fetch('/api/system/stop', { method: 'POST' });
        } catch (e) {
            showStopped('The restreamer is not responding. It may already be stopped.');
            return;
        }
        if (!resp.ok) {
            const err = await resp.json().catch(() => ({}));
            alert(err.error || 'Could not stop the restreamer.');
            return;
        }
        showStopped('Stopping…');
        // Confirm it really went away
        for (let i = 0; i < 30; i++) {
            await new Promise(r => setTimeout(r, 1000));
            try {
                await fetch('/api/health', { cache: 'no-store' });
            } catch (e) {
                showStopped('The restreamer has stopped. You can close this window.');
                return;
            }
        }
        showStopped('The restreamer is taking a while to stop. If it is still running, ' +
                    'use "Stop TAK Video Restreamer" in the TAK Video Restreamer folder.');
    }

    // Only the Windows desktop install can stop itself from the page; the Docker
    // install is stopped with "tak-restreamer stop" on the server.
    async function init() {
        try {
            const info = await fetch('/api/system/info', { cache: 'no-store' }).then(r => r.ok ? r.json() : null);
            if (info && info.can_stop) addButton();
            if (info && info.vpn) addVpnLink();
        } catch (e) { /* not signed in or offline: no button */ }
    }

    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
    else init();
})();
