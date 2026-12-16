/*
 * KlvMap - a small live map of where a drone is and what its camera is looking at,
 * drawn from the feed's KLV metadata (served by /api/telemetry/<feed>).
 *
 *   const map = new KlvMap(containerElement, 'feed-name', { compact: false });
 *   map.setStream('other-feed');   map.destroy();
 *
 * Self-contained (no map library), so it works with the offline bundle. Only the
 * background imagery comes from the internet: Google "hybrid" (satellite + roads
 * and labels) tiles. Without internet the drone, track and footprint still draw
 * over a plain grid.
 */
(function () {
    const TILE_URL = (x, y, z) => `https://mt${(x + y) % 4}.google.com/vt/lyrs=y&x=${x}&y=${y}&z=${z}`;
    const TILE = 256;
    const MIN_Z = 2, MAX_Z = 21;
    const POLL_MS = 500;

    // ---- one shared poller per feed, however many maps show it -------------
    const feeds = new Map();
    class KlvFeed {
        static get(stream) {
            if (!feeds.has(stream)) feeds.set(stream, new KlvFeed(stream));
            return feeds.get(stream);
        }
        constructor(stream) { this.stream = stream; this.subs = new Set(); this.data = null; this.timer = null; }
        subscribe(fn) {
            this.subs.add(fn);
            if (this.data) fn(this.data);
            if (!this.timer) this.poll();
            return () => {
                this.subs.delete(fn);
                if (!this.subs.size) { clearTimeout(this.timer); this.timer = null; feeds.delete(this.stream); }
            };
        }
        async poll() {
            try {
                const r = await fetch(`/api/telemetry/${encodeURIComponent(this.stream)}`, { cache: 'no-store' });
                if (r.ok) this.data = await r.json();
                else this.data = { state: r.status === 401 ? 'signed_out' : 'offline' };
            } catch (e) {
                this.data = { state: 'unreachable' };
            }
            if (!this.subs.size) return;
            this.subs.forEach(fn => { try { fn(this.data); } catch (e) { console.error(e); } });
            this.timer = setTimeout(() => this.poll(), POLL_MS);
        }
    }

    // ---- Web Mercator ------------------------------------------------------
    const worldSize = z => TILE * Math.pow(2, z);
    function project(lat, lon, z) {
        const s = Math.sin(Math.max(-85.05112878, Math.min(85.05112878, lat)) * Math.PI / 180);
        const w = worldSize(z);
        return [(lon + 180) / 360 * w, (0.5 - Math.log((1 + s) / (1 - s)) / (4 * Math.PI)) * w];
    }
    function unproject(x, y, z) {
        const w = worldSize(z);
        const lon = x / w * 360 - 180;
        const n = Math.PI - 2 * Math.PI * y / w;
        return [180 / Math.PI * Math.atan(0.5 * (Math.exp(n) - Math.exp(-n))), lon];
    }

    const fmt = (n, d) => (n == null ? '—' : n.toFixed(d));

    // WGS84 lat/lon -> MGRS (1 m precision), e.g. "18S UJ 23487 06483".
    // Outside the UTM band (beyond 84°N / 80°S) falls back to lat/lon.
    function toMGRS(lat, lon) {
        if (lat == null || lon == null || !isFinite(lat) || !isFinite(lon)) return '—';
        if (lat < -80 || lat > 84) return `${lat.toFixed(5)}, ${lon.toFixed(5)}`;
        lon = ((lon + 180) % 360 + 360) % 360 - 180;
        let zone = Math.floor((lon + 180) / 6) + 1;
        if (zone > 60) zone = 60;
        if (lat >= 56 && lat < 64 && lon >= 3 && lon < 12) zone = 32;                // Norway
        if (lat >= 72 && lat < 84) {                                                 // Svalbard
            if (lon >= 0 && lon < 9) zone = 31; else if (lon >= 9 && lon < 21) zone = 33;
            else if (lon >= 21 && lon < 33) zone = 35; else if (lon >= 33 && lon < 42) zone = 37;
        }
        const a = 6378137, f = 1 / 298.257223563, k0 = 0.9996;
        const e2 = f * (2 - f), ep2 = e2 / (1 - e2);
        const rad = Math.PI / 180, phi = lat * rad;
        const lam0 = ((zone - 1) * 6 - 180 + 3) * rad;
        const N = a / Math.sqrt(1 - e2 * Math.sin(phi) ** 2);
        const T = Math.tan(phi) ** 2, C = ep2 * Math.cos(phi) ** 2;
        const A = Math.cos(phi) * (lon * rad - lam0);
        const M = a * ((1 - e2 / 4 - 3 * e2 ** 2 / 64 - 5 * e2 ** 3 / 256) * phi
            - (3 * e2 / 8 + 3 * e2 ** 2 / 32 + 45 * e2 ** 3 / 1024) * Math.sin(2 * phi)
            + (15 * e2 ** 2 / 256 + 45 * e2 ** 3 / 1024) * Math.sin(4 * phi)
            - (35 * e2 ** 3 / 3072) * Math.sin(6 * phi));
        const easting = k0 * N * (A + (1 - T + C) * A ** 3 / 6 + (5 - 18 * T + T * T + 72 * C - 58 * ep2) * A ** 5 / 120) + 500000;
        let northing = k0 * (M + N * Math.tan(phi) * (A * A / 2 + (5 - T + 9 * C + 4 * C * C) * A ** 4 / 24
            + (61 - 58 * T + T * T + 600 * C - 330 * ep2) * A ** 6 / 720));
        if (lat < 0) northing += 10000000;
        const band = 'CDEFGHJKLMNPQRSTUVWXX'[Math.floor((lat + 80) / 8)];
        const set = (zone - 1) % 6;   // 100 km square letters repeat every 6 zones
        const colLetters = ['ABCDEFGH', 'JKLMNPQR', 'STUVWXYZ'][set % 3];
        const rowLetters = 'ABCDEFGHJKLMNPQRSTUV';
        const col = colLetters[Math.floor(easting / 100000) - 1];
        const rowIdx = (Math.floor(northing / 100000) + (set % 2 ? 5 : 0)) % 20;
        const row = rowLetters[rowIdx];
        const e5 = String(Math.floor(easting % 100000)).padStart(5, '0');
        const n5 = String(Math.floor(northing % 100000)).padStart(5, '0');
        return `${zone}${band} ${col}${row} ${e5} ${n5}`;
    }
    window.toMGRS = toMGRS;
    const STATUS_TEXT = {
        starting: 'Looking for map data…',
        no_klv: 'This feed isn’t sending map data (KLV), so its position can’t be shown.',
        offline: 'Feed is offline.',
        unreachable: 'Can’t reach the restreamer.',
        signed_out: 'Signed out. Reload the page and sign in.',
    };

    class KlvMap {
        constructor(container, stream, opts = {}) {
            this.opts = opts;
            this.z = opts.zoom || 16;
            this.center = null;               // [lat, lon]
            this.follow = true;
            this.fitted = false;
            this.tiles = new Map();
            this.tileErrors = 0; this.tileLoads = 0;
            this.data = null;

            const root = document.createElement('div');
            root.className = 'klvmap' + (opts.compact ? ' klvmap-compact' : '');
            root.innerHTML = `
                <div class="klvmap-tiles"></div>
                <canvas class="klvmap-overlay"></canvas>
                <div class="klvmap-status"></div>
                <div class="klvmap-controls">
                    <button type="button" data-act="in" title="Zoom in">+</button>
                    <button type="button" data-act="out" title="Zoom out">−</button>
                    <button type="button" data-act="follow" title="Keep the drone in view">◎</button>
                </div>
                <div class="klvmap-badge" hidden></div>
                <div class="klvmap-info"></div>
                <div class="klvmap-attrib">Imagery © Google</div>`;
            container.appendChild(root);
            this.root = root;
            this.tileLayer = root.querySelector('.klvmap-tiles');
            this.canvas = root.querySelector('canvas');
            this.statusEl = root.querySelector('.klvmap-status');
            this.infoEl = root.querySelector('.klvmap-info');
            this.badgeEl = root.querySelector('.klvmap-badge');
            this.followBtn = root.querySelector('[data-act="follow"]');

            root.querySelector('.klvmap-controls').addEventListener('click', e => {
                const act = e.target.dataset && e.target.dataset.act;
                if (act === 'in') this.zoomBy(1);
                if (act === 'out') this.zoomBy(-1);
                if (act === 'follow') { this.follow = true; this.fitted = false; this.update(); }
            });
            this.bindPointer();
            this.resizeObs = new ResizeObserver(() => this.render());
            this.resizeObs.observe(root);
            this.setStream(stream);
        }

        setStream(stream) {
            if (this.unsub) this.unsub();
            this.stream = stream;
            this.data = null; this.fitted = false; this.follow = true; this.center = null;
            this.render();
            if (stream) this.unsub = KlvFeed.get(stream).subscribe(d => { this.data = d; this.update(); });
        }

        destroy() {
            if (this.unsub) this.unsub();
            this.unsub = null;
            this.resizeObs.disconnect();
            this.root.remove();
        }

        // ---- interaction ----------------------------------------------------
        bindPointer() {
            let drag = null;
            this.root.addEventListener('pointerdown', e => {
                if (e.target.closest('button') || !this.center) return;
                drag = { x: e.clientX, y: e.clientY, c: project(this.center[0], this.center[1], this.z) };
                this.root.setPointerCapture(e.pointerId);
                this.root.classList.add('dragging');
            });
            this.root.addEventListener('pointermove', e => {
                if (!drag) return;
                const dx = e.clientX - drag.x, dy = e.clientY - drag.y;
                if (Math.abs(dx) + Math.abs(dy) > 3) this.setFollow(false);
                this.center = unproject(drag.c[0] - dx, drag.c[1] - dy, this.z);
                this.render();
            });
            const end = () => { drag = null; this.root.classList.remove('dragging'); };
            this.root.addEventListener('pointerup', end);
            this.root.addEventListener('pointercancel', end);
            this.root.addEventListener('wheel', e => {
                if (!this.center) return;
                e.preventDefault();
                this.zoomBy(e.deltaY < 0 ? 1 : -1);
            }, { passive: false });
            this.root.addEventListener('dblclick', e => { if (!e.target.closest('button')) this.zoomBy(1); });
        }

        setFollow(on) { this.follow = on; this.followBtn.classList.toggle('active', on); }

        zoomBy(d) {
            const z = Math.max(MIN_Z, Math.min(MAX_Z, this.z + d));
            if (z === this.z) return;
            this.z = z;
            this.fitted = true;  // user picked a zoom; keep it
            this.render();
        }

        // ---- data -----------------------------------------------------------
        update() {
            const d = this.data || {};
            const t = d.telemetry;
            this.setFollow(this.follow);
            if (t) {
                const pts = [t.sensor, t.frame_center, ...(t.footprint || [])].filter(Boolean);
                if (this.follow || !this.center) {
                    if (!this.fitted) { this.fitTo(pts); this.fitted = true; }
                    const focus = t.sensor && t.frame_center
                        ? [(t.sensor[0] + t.frame_center[0]) / 2, (t.sensor[1] + t.frame_center[1]) / 2]
                        : (t.sensor || t.frame_center);
                    this.center = focus;
                }
            }
            // status / badge / info
            let status = '';
            if (!t) status = STATUS_TEXT[d.state] || (this.stream ? STATUS_TEXT.starting : 'No feed selected.');
            else if (d.state === 'no_klv' || d.state === 'offline') status = '';
            this.statusEl.textContent = status;
            this.statusEl.hidden = !status;
            const stale = t && (d.state === 'stale' || d.state === 'no_klv' || d.state === 'offline');
            this.badgeEl.hidden = !stale;
            if (stale) this.badgeEl.textContent = d.age_s != null ? `Last position ${Math.round(d.age_s)} s ago` : 'Map data paused';
            this.infoEl.innerHTML = t ? this.infoHtml(t) : '';
            this.infoEl.hidden = !t;
            this.render();
        }

        infoHtml(t) {
            const parts = [];
            if (t.name && !this.opts.compact) parts.push(`<b>${escapeHtml(t.name)}</b>`);
            if (t.sensor) parts.push(`<span title="Drone position (MGRS)">✈ ${toMGRS(t.sensor[0], t.sensor[1])}</span>`);
            if (t.altitude_m != null) parts.push(`<span title="Altitude">${Math.round(t.altitude_m).toLocaleString()} m</span>`);
            if (t.heading != null) parts.push(`<span title="Heading">${Math.round(t.heading)}°</span>`);
            if (t.frame_center && !this.opts.compact) parts.push(`<span title="Where the camera is pointing (MGRS)">⌖ ${toMGRS(t.frame_center[0], t.frame_center[1])}</span>`);
            if (t.slant_range_m != null && !this.opts.compact) parts.push(`<span title="Distance from camera to the point it looks at">${Math.round(t.slant_range_m).toLocaleString()} m to target</span>`);
            return parts.join('');
        }

        fitTo(pts) {
            if (!pts.length) return;
            const w = this.root.clientWidth || 300, h = this.root.clientHeight || 200;
            let z = Math.min(this.opts.maxFitZoom || 18, MAX_Z);
            for (; z > MIN_Z; z--) {
                const p = pts.map(q => project(q[0], q[1], z));
                const xs = p.map(a => a[0]), ys = p.map(a => a[1]);
                if (Math.max(...xs) - Math.min(...xs) < w * 0.7 && Math.max(...ys) - Math.min(...ys) < h * 0.7) break;
            }
            this.z = z;
        }

        // ---- drawing ----------------------------------------------------------
        render() {
            const w = this.root.clientWidth, h = this.root.clientHeight;
            if (!w || !h) return;
            const dpr = window.devicePixelRatio || 1;
            if (this.canvas.width !== Math.round(w * dpr) || this.canvas.height !== Math.round(h * dpr)) {
                this.canvas.width = Math.round(w * dpr); this.canvas.height = Math.round(h * dpr);
            }
            const ctx = this.canvas.getContext('2d');
            ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
            ctx.clearRect(0, 0, w, h);
            if (!this.center) { this.clearTiles(); return; }

            const z = this.z, n = Math.pow(2, z);
            const c = project(this.center[0], this.center[1], z);
            const ox = c[0] - w / 2, oy = c[1] - h / 2;
            this.drawTiles(ox, oy, w, h, z, n);

            const toScreen = ll => { const p = project(ll[0], ll[1], z); return [p[0] - ox, p[1] - oy]; };
            const d = this.data || {}, t = d.telemetry;

            // flown track
            const track = d.track || [];
            if (track.length > 1) {
                ctx.beginPath();
                track.forEach((ll, i) => { const p = toScreen(ll); i ? ctx.lineTo(p[0], p[1]) : ctx.moveTo(p[0], p[1]); });
                ctx.strokeStyle = 'rgba(0, 0, 0, 0.55)'; ctx.lineWidth = 4; ctx.stroke();
                ctx.strokeStyle = '#38bdf8'; ctx.lineWidth = 2; ctx.stroke();
            }
            if (!t) return;

            // camera footprint
            if (t.footprint) {
                ctx.beginPath();
                t.footprint.forEach((ll, i) => { const p = toScreen(ll); i ? ctx.lineTo(p[0], p[1]) : ctx.moveTo(p[0], p[1]); });
                ctx.closePath();
                ctx.fillStyle = 'rgba(250, 204, 21, 0.22)'; ctx.fill();
                ctx.strokeStyle = '#facc15'; ctx.lineWidth = 2; ctx.stroke();
            }
            // line of sight
            if (t.sensor && t.frame_center) {
                const a = toScreen(t.sensor), b = toScreen(t.frame_center);
                ctx.save(); ctx.setLineDash([6, 5]);
                ctx.beginPath(); ctx.moveTo(a[0], a[1]); ctx.lineTo(b[0], b[1]);
                ctx.strokeStyle = 'rgba(255, 255, 255, 0.85)'; ctx.lineWidth = 1.5; ctx.stroke();
                ctx.restore();
            }
            // where the camera points
            if (t.frame_center) {
                const p = toScreen(t.frame_center);
                ctx.strokeStyle = '#000'; ctx.lineWidth = 4; crosshair(ctx, p);
                ctx.strokeStyle = '#f43f5e'; ctx.lineWidth = 2; crosshair(ctx, p);
            }
            if (t.target) {
                const p = toScreen(t.target);
                ctx.beginPath(); ctx.moveTo(p[0], p[1] - 7); ctx.lineTo(p[0] + 7, p[1]); ctx.lineTo(p[0], p[1] + 7); ctx.lineTo(p[0] - 7, p[1]); ctx.closePath();
                ctx.fillStyle = '#a855f7'; ctx.fill(); ctx.strokeStyle = '#fff'; ctx.lineWidth = 1.5; ctx.stroke();
            }
            // the drone, pointing along its heading
            if (t.sensor) {
                const p = toScreen(t.sensor);
                ctx.save(); ctx.translate(p[0], p[1]); ctx.rotate(((t.heading || 0) * Math.PI) / 180);
                ctx.beginPath(); ctx.moveTo(0, -13); ctx.lineTo(9, 10); ctx.lineTo(0, 5); ctx.lineTo(-9, 10); ctx.closePath();
                ctx.fillStyle = '#3b82f6'; ctx.fill(); ctx.strokeStyle = '#fff'; ctx.lineWidth = 2; ctx.stroke();
                ctx.restore();
            }
        }

        drawTiles(ox, oy, w, h, z, n) {
            const keep = new Set();
            const x0 = Math.floor(ox / TILE), y0 = Math.max(0, Math.floor(oy / TILE));
            const x1 = Math.floor((ox + w) / TILE), y1 = Math.min(n - 1, Math.floor((oy + h) / TILE));
            for (let ty = y0; ty <= y1; ty++) {
                for (let tx = x0; tx <= x1; tx++) {
                    const wx = ((tx % n) + n) % n;
                    const key = `${z}/${tx}/${ty}`;
                    keep.add(key);
                    let img = this.tiles.get(key);
                    if (!img) {
                        img = new Image();
                        img.className = 'klvmap-tile';
                        img.draggable = false;
                        img.onload = () => { this.tileLoads++; img.classList.add('loaded'); };
                        img.onerror = () => { this.tileErrors++; img.style.visibility = 'hidden'; this.noteTiles(); };
                        img.src = TILE_URL(wx, ty, z);
                        this.tiles.set(key, img);
                        this.tileLayer.appendChild(img);
                    }
                    img.style.left = `${Math.round(tx * TILE - ox)}px`;
                    img.style.top = `${Math.round(ty * TILE - oy)}px`;
                }
            }
            for (const [key, img] of this.tiles) {
                if (!keep.has(key)) { img.remove(); this.tiles.delete(key); }
            }
        }

        clearTiles() { for (const img of this.tiles.values()) img.remove(); this.tiles.clear(); }

        noteTiles() {
            if (this.tileErrors >= 4 && this.tileLoads === 0) this.root.classList.add('klvmap-no-imagery');
        }
    }

    function crosshair(ctx, p) {
        ctx.beginPath();
        ctx.moveTo(p[0] - 10, p[1]); ctx.lineTo(p[0] - 3, p[1]); ctx.moveTo(p[0] + 3, p[1]); ctx.lineTo(p[0] + 10, p[1]);
        ctx.moveTo(p[0], p[1] - 10); ctx.lineTo(p[0], p[1] - 3); ctx.moveTo(p[0], p[1] + 3); ctx.lineTo(p[0], p[1] + 10);
        ctx.stroke();
    }

    function escapeHtml(s) {
        return String(s).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
    }

    KlvMap.project = project;   // used by the CoT page's map (cot.js)
    window.KlvMap = KlvMap;
})();
