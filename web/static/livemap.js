/* ================================================================
   3D Globe for Live Load-Test Telemetry
   ================================================================ */
(() => {
  const DEG = Math.PI / 180;

  // 每台節點一個固定顏色，讓不同伺服器的流量在球面上可區分
  const NODE_PALETTE = [
    [56, 189, 248], [168, 85, 247], [34, 197, 94], [251, 146, 60],
    [236, 72, 153], [250, 204, 21], [45, 212, 191], [129, 140, 248],
  ];

  function nodeColor(key) {
    if (!key) return null;
    let h = 0;
    for (let i = 0; i < key.length; i += 1) h = (h * 31 + key.charCodeAt(i)) >>> 0;
    return NODE_PALETTE[h % NODE_PALETTE.length];
  }

  function lighten(c, amt) {
    const d = amt == null ? 70 : amt;
    return c.map((v) => Math.min(255, v + d));
  }

  const DEMO_DIRECT_NODES = [
    { key: 'hk-01', host: '43.154.12.88', region: 'HK', geo: { lat: 22.319, lon: 114.169, city: 'Hong Kong', country: 'HK' } },
    { key: 'sg-01', host: '129.226.44.19', region: 'SG', geo: { lat: 1.352, lon: 103.82, city: 'Singapore', country: 'SG' } },
    { key: 'jp-01', host: '149.28.21.74', region: 'JP', geo: { lat: 35.676, lon: 139.65, city: 'Tokyo', country: 'JP' } },
    { key: 'de-01', host: '49.12.88.103', region: 'DE', geo: { lat: 50.11, lon: 8.68, city: 'Frankfurt', country: 'DE' } },
  ];

  const DEMO_PROXIES = [
    { ip: '103.42.91.15', region: 'SG', geo: { lat: 1.35, lon: 103.82, city: 'Singapore', country: 'SG' } },
    { ip: '198.51.100.7', region: 'US', geo: { lat: 37.38, lon: -122.08, city: 'San Jose', country: 'US' } },
    { ip: '45.77.129.41', region: 'JP', geo: { lat: 35.68, lon: 139.65, city: 'Tokyo', country: 'JP' } },
    { ip: '185.199.108.153', region: 'DE', geo: { lat: 50.11, lon: 8.68, city: 'Frankfurt', country: 'DE' } },
    { ip: '51.15.43.210', region: 'FR', geo: { lat: 48.85, lon: 2.35, city: 'Paris', country: 'FR' } },
    { ip: '177.71.12.88', region: 'BR', geo: { lat: -23.55, lon: -46.63, city: 'Sao Paulo', country: 'BR' } },
    { ip: '139.180.174.55', region: 'AU', geo: { lat: -33.86, lon: 151.2, city: 'Sydney', country: 'AU' } },
    { ip: '142.93.62.19', region: 'NL', geo: { lat: 52.37, lon: 4.89, city: 'Amsterdam', country: 'NL' } },
    { ip: '43.132.191.60', region: 'HK', geo: { lat: 22.32, lon: 114.17, city: 'Hong Kong', country: 'HK' } },
    { ip: '178.128.18.92', region: 'GB', geo: { lat: 51.5, lon: -0.12, city: 'London', country: 'GB' } },
  ];

  const DEMO_TARGET = {
    domain: 'target-edge.example.com',
    ip: '104.21.48.190',
    geo: { lat: 37.774, lon: -122.419, city: 'San Francisco', country: 'US' },
  };

  function escHtml(v) {
    return String(v == null ? '' : v)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;');
  }

  function latLonToVec(lat, lon) {
    const phi = lat * DEG;
    const lam = lon * DEG;
    const c = Math.cos(phi);
    return [c * Math.sin(lam), Math.sin(phi), c * Math.cos(lam)];
  }

  const VIEW = { yaw: -1.88, pitch: 0.32, zoom: 1 };
  const TAU = 2 * Math.PI;
  const DIRECT = [88, 218, 252];
  const PROXY = [185, 151, 255];
  const ERROR = [255, 124, 153];
  const TARGET = [255, 201, 120];
  const IDLE = [120, 149, 173];

  const clamp = (value, min, max) => Math.max(min, Math.min(max, value));
  const wrap = (angle) => Math.atan2(Math.sin(angle), Math.cos(angle));
  const rgba = (rgb, alpha) => `rgba(${rgb.join(',')},${clamp(alpha, 0, 1)})`;

  function drawCircle(ctx, x, y, radius) {
    ctx.beginPath();
    ctx.arc(x, y, radius, 0, TAU);
  }

  function routeGeometry(a, b) {
    const cos = clamp(a[0] * b[0] + a[1] * b[1] + a[2] * b[2], -1, 1);
    const angle = Math.acos(cos);
    let tangent = b.map((value, i) => value - a[i] * cos);
    let length = Math.hypot(...tangent);
    if (length < 0.00001) {
      tangent = Math.abs(a[1]) < 0.9 ? [-a[2], 0, a[0]] : [0, a[2], -a[1]];
      length = Math.hypot(...tangent);
    }
    return { a, b, tangent: tangent.map((value) => value / length), angle };
  }

  function routePoint(route, fraction) {
    if (fraction >= 1) return route.b;
    const cos = Math.cos(route.angle * fraction);
    const sin = Math.sin(route.angle * fraction);
    return route.a.map((value, i) => value * cos + route.tangent[i] * sin);
  }

  class LiveGlobe {
    constructor() {
      this.active = false;
      this.rafId = null;
      this.es = null;
      this.demoTimer = null;
      this.replayTimer = null;
      this.replayIdx = 0;
      this.replayItems = [];

      this.yaw = VIEW.yaw;
      this.pitch = VIEW.pitch;
      this.zoom = VIEW.zoom;
      this.goalZoom = VIEW.zoom;
      this.motionPreference = window.matchMedia('(prefers-reduced-motion: reduce)');
      this.autoRotate = !this.motionPreference.matches;
      this.showLabels = true;
      this.focusTween = null;
      this.pointer = null;
      this.velocity = [0, 0];
      this.interactiveUntil = 0;

      this.arcs = [];
      this.ripples = [];
      this.callouts = [];
      this.stacks = new Map(); // Configured nodes and recent traffic sources
      this.ipStats = new Map(); // ip -> {ip, region, mode, total, ok, sumMs, lat, lon, lastTs}
      this.feedRows = [];
      this.targetMarker = null;

      this.mapMeta = { nodes: [], targets: [], proxies: [], master: null };
      this.liveStats = { rps: 0, total: 0, errors: 0, avgMs: 0, mode: 'idle', plan: '—', domain: '' };
      this.localPulseCount = 0;
      this.pulseBucketTs = Date.now();
      this.localRps = 0;

      this.bound = false;
    }

    initDOM() {
      if (this.bound) return;
      this.stage = document.getElementById('globe-stage');
      this.canvas = document.getElementById('globe-canvas');
      if (!this.canvas || !this.stage) return;
      this.ctx = this.canvas.getContext('2d');
      this.bound = true;

      this.earth = new window.LiveMapEarth(document.getElementById('globe-earth'));
      this.rotBtn = document.getElementById('lm-toggle-rotate');
      this.lblBtn = document.getElementById('lm-toggle-labels');
      this.syncToggles();
      this.motionPreference.addEventListener('change', ({ matches }) => {
        if (matches) {
          this.autoRotate = false;
          this.velocity = [0, 0];
          this.syncToggles();
        }
      });

      this.canvas.addEventListener('pointerdown', (e) => {
        if (!e.isPrimary || e.button !== 0) return;
        this.pointer = { id: e.pointerId, x: e.clientX, y: e.clientY, time: e.timeStamp };
        this.focusTween = null;
        this.velocity = [0, 0];
        this.canvas.setPointerCapture(e.pointerId);
      });
      this.canvas.addEventListener('pointermove', (e) => {
        const pointer = this.pointer;
        if (!pointer || pointer.id !== e.pointerId) return;
        const dx = (e.clientX - pointer.x) * 0.0055;
        const dy = (e.clientY - pointer.y) * 0.0055;
        const dt = Math.max(16, e.timeStamp - pointer.time) / 1000;
        this.yaw = wrap(this.yaw + dx);
        this.pitch = clamp(this.pitch + dy, -1.35, 1.35);
        this.velocity = [clamp(dx / dt, -3, 3), clamp(dy / dt, -3, 3)];
        this.pointer = { id: e.pointerId, x: e.clientX, y: e.clientY, time: e.timeStamp };
      });
      this.canvas.addEventListener('lostpointercapture', (e) => {
        if (this.pointer?.id !== e.pointerId) return;
        if (e.timeStamp - this.pointer.time > 90 || this.motionPreference.matches) this.velocity = [0, 0];
        this.pointer = null;
        this.interactiveUntil = performance.now() / 1000 + 2.2;
      });

      this.canvas.addEventListener('wheel', (e) => {
        if (e.ctrlKey || e.metaKey) return;
        e.preventDefault();
        const delta = e.deltaMode === 1 ? e.deltaY * 16 : e.deltaY;
        this.adjustZoom(Math.exp(clamp(-delta * 0.0015, -0.22, 0.22)));
      }, { passive: false });
      this.canvas.addEventListener('dblclick', () => this.resetView());
      this.canvas.addEventListener('keydown', (e) => {
        const direction = { ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1] }[e.key];
        if (direction) {
          const view = this.focusTween || this;
          this.moveCamera(view.yaw + direction[0] * 0.18, view.pitch + direction[1] * 0.18, this.goalZoom, 0.27);
        } else if (e.key === '+' || e.key === '=') {
          this.adjustZoom(1.16);
        } else if (e.key === '-') {
          this.adjustZoom(1 / 1.16);
        } else if (e.key === 'Home' || e.key === '0') {
          this.resetView();
        } else {
          return;
        }
        e.preventDefault();
      });

      document.getElementById('lm-zoom-in').addEventListener('click', () => this.adjustZoom(1.18));
      document.getElementById('lm-zoom-out').addEventListener('click', () => this.adjustZoom(1 / 1.18));
      document.getElementById('lm-reset-view').addEventListener('click', () => this.resetView());
      this.rotBtn.addEventListener('click', () => {
        this.autoRotate = !this.autoRotate;
        this.interactiveUntil = 0;
        this.syncToggles();
      });
      this.lblBtn.addEventListener('click', () => {
        this.showLabels = !this.showLabels;
        this.syncToggles();
      });

      const fsBtn = document.getElementById('lm-btn-fullscreen');
      if (fsBtn) {
        fsBtn.addEventListener('click', () => {
          if (!document.fullscreenElement) {
            this.stage.requestFullscreen?.().catch(() => {});
          } else {
            document.exitFullscreen?.().catch(() => {});
          }
        });
      }
      const demoBtn = document.getElementById('lm-btn-demo');
      if (demoBtn) {
        demoBtn.addEventListener('click', () => this.toggleDemo());
      }
      const replayBtn = document.getElementById('lm-btn-replay');
      if (replayBtn) {
        replayBtn.addEventListener('click', () => this.startReplay());
      }
      const clearBtn = document.getElementById('lm-btn-clear');
      if (clearBtn) {
        clearBtn.addEventListener('click', () => this.clearVisuals());
      }

      document.querySelectorAll('.lm-tab').forEach((tab) => {
        tab.addEventListener('click', () => {
          const target = tab.dataset.lmtab;
          document.querySelectorAll('.lm-tab').forEach((t) => {
            t.classList.toggle('active', t === tab);
            t.setAttribute('aria-pressed', String(t === tab));
          });
          document.getElementById('lm-feed-columns').classList.toggle('hidden', target !== 'feed');
          document.getElementById('lm-feed-list').classList.toggle('hidden', target !== 'feed');
          document.getElementById('lm-ip-list').classList.toggle('hidden', target !== 'ips');
        });
      });

      const ipList = document.getElementById('lm-ip-list');
      if (ipList) {
        ipList.addEventListener('click', (e) => {
          const row = e.target.closest('[data-lat][data-lon]');
          if (!row) return;
          const lat = parseFloat(row.dataset.lat);
          const lon = parseFloat(row.dataset.lon);
          if (!Number.isNaN(lat) && !Number.isNaN(lon)) {
            this.focusOn(lat, lon);
          }
        });
      }
    }

    syncToggles() {
      this.rotBtn.classList.toggle('active', this.autoRotate);
      this.rotBtn.setAttribute('aria-pressed', String(this.autoRotate));
      this.lblBtn.classList.toggle('active', this.showLabels);
      this.lblBtn.setAttribute('aria-pressed', String(this.showLabels));
    }

    adjustZoom(multiplier) {
      this.goalZoom = clamp(this.goalZoom * multiplier, 0.72, 1.70);
      if (this.focusTween) this.focusTween.zoom = this.goalZoom;
    }

    moveCamera(yaw, pitch, zoom, duration = 0.85) {
      const now = performance.now() / 1000;
      this.velocity = [0, 0];
      this.goalZoom = zoom;
      const endPitch = clamp(pitch, -1.43, 1.43);
      if (this.motionPreference.matches) {
        this.yaw = wrap(yaw);
        this.pitch = endPitch;
        this.zoom = zoom;
        this.focusTween = null;
        return;
      }
      this.interactiveUntil = now + duration + 2.2;
      this.focusTween = {
        yaw: this.yaw + wrap(yaw - this.yaw),
        pitch: endPitch,
        zoom,
        fromYaw: this.yaw,
        fromPitch: this.pitch,
        fromZoom: this.zoom,
        started: now,
        duration,
      };
    }

    resetView() {
      this.moveCamera(VIEW.yaw, VIEW.pitch, VIEW.zoom);
    }

    focusOn(lat, lon) {
      this.autoRotate = false;
      this.syncToggles();
      this.moveCamera(-lon * DEG, lat * DEG, this.goalZoom);
    }

    async activate() {
      this.initDOM();
      if (this.active || !this.bound) return;
      this.active = true;
      const activation = this.activation = new AbortController();
      this.startLoop();
      await this.fetchMapInit(activation.signal);
      if (!activation.signal.aborted) this.connectStream();
    }

    deactivate() {
      this.active = false;
      this.activation?.abort();
      if (this.rafId) {
        cancelAnimationFrame(this.rafId);
        this.rafId = null;
      }
      this.disconnectStream();
      this.stopDemo();
      this.stopReplay();
    }

    async fetchMapInit(signal) {
      try {
        const res = await fetch('/api/loadtest/map-init', { credentials: 'same-origin', signal });
        if (!res.ok) return;
        const data = await res.json();
        if (signal.aborted) return;
        this.mapMeta = data;
        // Draw configured nodes even while the map is idle.
        (data.nodes || []).forEach((n) => {
          if (n.geo) {
            this.stacks.set(`node:${n.key}`, {
              lat: n.geo.lat,
              lon: n.geo.lon,
              fixed: true,
              rgb: n.online ? nodeColor(n.key) : null,
            });
          }
        });
        if (data.loadtest) this.onLoadtestStatus(data.loadtest);
        const replayBtn = document.getElementById('lm-btn-replay');
        if (replayBtn) {
          replayBtn.disabled = !data.latest_stem;
          replayBtn.title = data.latest_stem ? `回放 ${data.latest_stem}` : '尚無歷史紀錄可回放';
        }
        this.renderNodeLegend();
      } catch (err) {
        if (!signal.aborted) console.warn('[livemap init]', err);
      }
    }

    renderNodeLegend() {
      const el = document.getElementById('lm-node-legend');
      if (!el) return;
      const nodes = (this.mapMeta.nodes || []).slice(0, 8);
      if (!nodes.length) {
        el.innerHTML = '';
        return;
      }
      el.innerHTML = nodes.map((node) => {
        const c = (node.online && nodeColor(node.key)) || IDLE;
        const rgb = c.join(', ');
        const name = String(node.key || '').replace(/^bot-/, '');
        return `<span class="lm-leg" title="${escHtml(node.key)}"><i style="background:rgb(${rgb})"></i> ${escHtml(name)}</span>`;
      }).join('');
    }

    connectStream() {
      this.disconnectStream();
      const es = new EventSource('/api/loadtest/stream');
      this.es = es;
      es.addEventListener('tick', (ev) => {
        if (this.demoTimer || this.replayTimer) return;
        try {
          const data = JSON.parse(ev.data);
          this.onTick(data);
        } catch (_) { /* ignore */ }
      });
      es.addEventListener('req', (ev) => {
        if (this.demoTimer || this.replayTimer) return;
        try {
          const evt = JSON.parse(ev.data);
          this.ingestEvent(evt);
        } catch (_) { /* ignore */ }
      });
      es.onerror = () => {
        // EventSource auto-reconnects; update pill subtly if needed
      };
    }

    disconnectStream() {
      if (this.es) {
        this.es.close();
        this.es = null;
      }
    }

    onLoadtestStatus(lt) {
      if (!lt || this.demoTimer || this.replayTimer) return;
      this.liveStats.mode = lt.state || 'idle';
      this.liveStats.plan = lt.plan || '—';
      this.liveStats.domain = lt.domain || '';
      if (lt.state === 'running' && lt.requests != null) {
        this.liveStats.total = Math.max(this.liveStats.total, lt.requests);
      }
      this.updateHud();
    }

    onTick(tick) {
      const lt = tick.loadtest || {};
      this.liveStats.mode = lt.state || 'idle';
      this.liveStats.plan = lt.plan || '—';
      this.liveStats.domain = lt.domain || '';
      if (tick.total != null) this.liveStats.total = tick.total;
      if (tick.errors != null) this.liveStats.errors = tick.errors;
      if (tick.rps != null) this.liveStats.rps = tick.rps;
      if (tick.avg_ms != null) this.liveStats.avgMs = tick.avg_ms;
      if (tick.dst && tick.dst.geo) {
        this.targetMarker = {
          domain: tick.dst.domain,
          ip: tick.dst.ip,
          lat: tick.dst.geo.lat,
          lon: tick.dst.geo.lon,
        };
      }
      this.updateHud();
    }

    clearVisuals() {
      this.arcs = [];
      this.ripples = [];
      this.callouts = [];
      this.feedRows = [];
      this.ipStats.clear();
      for (const [key, stack] of this.stacks) {
        if (!stack.fixed) this.stacks.delete(key);
      }
      this.targetMarker = null;
      this.localRps = 0;
      this.localPulseCount = 0;
      this.pulseBucketTs = Date.now();
      this.liveStats.total = 0;
      this.liveStats.errors = 0;
      this.liveStats.rps = 0;
      this.liveStats.avgMs = 0;
      this.renderFeed();
      this.renderIpList();
      this.updateHud();
    }

    toggleDemo() {
      const btn = document.getElementById('lm-btn-demo');
      if (this.demoTimer) {
        this.stopDemo();
        return;
      }
      this.stopReplay();
      this.clearVisuals();
      const modeSel = document.getElementById('lm-demo-mode');
      const mode = modeSel ? modeSel.value : 'proxy';
      if (btn) {
        btn.textContent = '停止模擬';
        btn.classList.add('active');
      }

      const realNodes = (this.mapMeta.nodes || []).filter((n) => n.geo);
      const nodePool = realNodes.length ? realNodes : DEMO_DIRECT_NODES;
      const realProxies = (this.mapMeta.proxies || []).filter((p) => p.geo);
      const proxyPool = realProxies.length ? realProxies : DEMO_PROXIES;
      const realTarget = (this.mapMeta.targets || []).find((t) => t.geo);
      const dst = realTarget
        ? { domain: realTarget.domain, ip: realTarget.ip, geo: realTarget.geo }
        : DEMO_TARGET;

      this.targetMarker = { domain: dst.domain, ip: dst.ip, lat: dst.geo.lat, lon: dst.geo.lon };
      this.liveStats.mode = 'demo';
      this.liveStats.plan = mode === 'proxy' ? 'oneshot-proxy.jmx' : 'oneshot.jmx';
      this.liveStats.domain = dst.domain;
      const yaw = -dst.geo.lon * DEG;
      const offset = clamp(wrap(this.yaw - yaw), -0.67, 0.67);
      this.moveCamera(yaw + offset, dst.geo.lat * DEG * 0.76, VIEW.zoom, 1.1);

      let seq = 0;
      this.demoTimer = setInterval(() => {
        seq += 1;
        const burst = mode === 'proxy' ? 2 : 1;
        for (let b = 0; b < burst; b += 1) {
          const isProxy = mode === 'proxy';
          const src = isProxy
            ? proxyPool[(seq + b) % proxyPool.length]
            : nodePool[(seq + b) % nodePool.length];
          const ok = Math.random() > 0.06;
          const ms = ok ? Math.round(28 + Math.random() * 145) : Math.round(600 + Math.random() * 1100);
          const nowStr = new Date().toLocaleTimeString('zh-TW', { hour12: false });
          this.ingestEvent({
            seq: seq * 10 + b,
            ts: nowStr,
            src_ip: isProxy ? src.ip : src.host,
            src_label: isProxy ? 'proxy' : (src.key || src.host),
            src_region: src.region || src.geo?.country || '—',
            src_geo: src.geo,
            dst_domain: dst.domain,
            dst_ip: dst.ip,
            dst_geo: dst.geo,
            code: ok ? '200' : (Math.random() > 0.5 ? '502' : '429'),
            ok,
            ms,
            mode: isProxy ? 'proxy' : 'direct',
            plan: isProxy ? 'oneshot-proxy.jmx' : 'oneshot.jmx',
          });
        }
      }, 220);
      this.updateHud();
    }

    stopDemo() {
      if (this.demoTimer) {
        clearInterval(this.demoTimer);
        this.demoTimer = null;
      }
      const btn = document.getElementById('lm-btn-demo');
      if (btn) {
        btn.textContent = '預覽模擬';
        btn.classList.remove('active');
      }
      if (this.liveStats.mode === 'demo') {
        this.liveStats.mode = 'idle';
        this.updateHud();
      }
    }

    async startReplay() {
      this.stopDemo();
      this.stopReplay();
      const btn = document.getElementById('lm-btn-replay');
      const replay = this.replayRequest = new AbortController();
      if (btn) btn.disabled = true;
      try {
        const res = await fetch('/api/loadtest/replay?limit=120', { credentials: 'same-origin', signal: replay.signal });
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const data = await res.json();
        if (replay.signal.aborted) return;
        if (!data.items || !data.items.length) {
          this.liveStats.mode = 'idle';
          this.updateHud();
          return;
        }
        this.clearVisuals();
        this.replayItems = data.items;
        this.replayIdx = 0;
        this.liveStats.mode = 'replay';
        this.liveStats.plan = (data.meta && data.meta.plan) || data.items[0].plan || 'oneshot.jmx';
        this.liveStats.domain = (data.meta && data.meta.domain) || data.items[0].dst_domain || '';
        this.replayTimer = setInterval(() => {
          if (this.replayIdx >= this.replayItems.length) {
            this.stopReplay();
            return;
          }
          const item = this.replayItems[this.replayIdx];
          this.replayIdx += 1;
          this.ingestEvent(item);
        }, 120);
      } catch (err) {
        if (!replay.signal.aborted) console.warn('[replay]', err);
      } finally {
        if (this.replayRequest === replay) {
          this.replayRequest = null;
          if (btn) btn.disabled = !this.mapMeta.latest_stem;
        }
      }
    }

    stopReplay() {
      this.replayRequest?.abort();
      if (this.replayTimer) {
        clearInterval(this.replayTimer);
        this.replayTimer = null;
      }
      if (this.liveStats.mode === 'replay') {
        this.liveStats.mode = 'idle';
        this.updateHud();
      }
    }

    ingestEvent(evt) {
      if (!evt || !evt.src_geo || !evt.dst_geo) return;

      const weight = evt.weight || 1;
      const isLive = !this.demoTimer && !this.replayTimer;
      if (!isLive) {
        this.liveStats.total += weight;
        if (!evt.ok) this.liveStats.errors += weight;
        const prevN = Math.max(1, this.liveStats.total - weight);
        this.liveStats.avgMs = Math.round(
          (this.liveStats.avgMs * prevN + (evt.ms || 0) * weight) / Math.max(1, this.liveStats.total)
        );
      }

      // Local visual RPS counter
      const now = Date.now();
      this.localPulseCount += weight;
      if (now - this.pulseBucketTs >= 1000) {
        this.localRps = Math.round((this.localPulseCount * 1000) / (now - this.pulseBucketTs));
        this.localPulseCount = 0;
        this.pulseBucketTs = now;
      }

      this.targetMarker = {
        domain: evt.dst_domain,
        ip: evt.dst_ip,
        lat: evt.dst_geo.lat,
        lon: evt.dst_geo.lon,
      };

      const mode = evt.mode === 'proxy' ? 'proxy' : 'direct';
      const sourceColor = mode === 'proxy' ? PROXY : nodeColor(evt.node) || DIRECT;
      const color = evt.ok ? sourceColor : ERROR;
      const started = performance.now() / 1000;
      const from = latLonToVec(evt.src_geo.lat, evt.src_geo.lon);
      const to = latLonToVec(evt.dst_geo.lat, evt.dst_geo.lon);
      const route = routeGeometry(from, to);
      if (this.arcs.length >= 90) this.arcs.shift();
      this.arcs.push({
        ...route, color, started,
        duration: 0.62 + route.angle * 0.34,
        height: Math.min(0.34, route.angle * 0.15),
      });

      // A repeat packet refreshes the existing source, including its recency.
      this.stacks.delete(evt.src_ip);
      this.stacks.set(evt.src_ip, {
        lat: evt.src_geo.lat, lon: evt.src_geo.lon, rgb: color, started,
      });
      if (this.stacks.size > 160) {
        const oldest = [...this.stacks].find(([, stack]) => !stack.fixed);
        if (oldest) this.stacks.delete(oldest[0]);
      }

      if (this.showLabels) {
        const recent = this.callouts.find((label) => label.ip === evt.src_ip);
        if (recent) {
          recent.refreshed = started;
          recent.color = color;
        } else {
          if (this.callouts.length >= 10) this.callouts.shift();
          this.callouts.push({
            ip: evt.src_ip, region: evt.src_region || '', color, started, refreshed: started,
            v: from,
          });
        }
      }

      // Aggregate per sending IP
      const stat = this.ipStats.get(evt.src_ip) || {
        ip: evt.src_ip,
        region: evt.src_region || '—',
        mode,
        total: 0,
        ok: 0,
        sumMs: 0,
        lat: evt.src_geo.lat,
        lon: evt.src_geo.lon,
        lastTs: now,
      };
      stat.total += weight;
      if (evt.ok) stat.ok += weight;
      stat.sumMs += (evt.ms || 0) * weight;
      stat.lastTs = now;
      this.ipStats.set(evt.src_ip, stat);

      // Append to live feed
      this.feedRows.unshift(evt);
      if (this.feedRows.length > 70) this.feedRows.length = 70;

      this.feedDirty = true;
    }

    updateHud() {
      const pill = document.getElementById('lm-status-pill');
      const targetEl = document.getElementById('lm-target-line');
      const modeEl = document.getElementById('lm-plan-pill');
      const rpsEl = document.getElementById('lm-kpi-rps');
      const totalEl = document.getElementById('lm-kpi-total');
      const ipEl = document.getElementById('lm-kpi-ips');
      const msEl = document.getElementById('lm-kpi-ms');

      const m = this.liveStats.mode;
      if (pill) {
        const map = {
          running: ['即時壓測中', 'run'],
          demo: ['模擬預覽中', 'run'],
          replay: ['歷史回放中', 'ok'],
          done: ['壓測已完成', 'ok'],
          failed: ['壓測失敗', 'err'],
          aborted: ['已中止', 'warn'],
          idle: ['待機監聽中', ''],
        };
        const [label, cls] = map[m] || ['待機監聽中', ''];
        if (pill.textContent !== label) pill.textContent = label;
        pill.className = 'chip ' + cls;
      }
      if (modeEl) {
        const isProxy = (this.liveStats.plan || '').includes('proxy');
        modeEl.textContent = isProxy ? '單一請求 + 代理多 IP' : '單一請求直連';
        modeEl.className = 'chip ' + (isProxy ? 'proxy-pill' : 'direct-pill');
      }
      if (targetEl) {
        const tm = this.targetMarker;
        const target = tm
          ? `目標：${tm.domain}${tm.ip ? ' (' + tm.ip + ')' : ''}`
          : (this.liveStats.domain ? `目標：${this.liveStats.domain}` : '等待壓測目標連線…');
        if (targetEl.textContent !== target) targetEl.textContent = target;
        targetEl.title = target;
      }
      if (rpsEl) {
        const shownRps = this.demoTimer || this.replayTimer ? this.localRps : Math.round(this.liveStats.rps);
        rpsEl.textContent = shownRps.toLocaleString('zh-TW');
      }
      if (totalEl) totalEl.textContent = this.liveStats.total.toLocaleString('zh-TW');
      if (ipEl) ipEl.textContent = String(this.ipStats.size);
      if (msEl) msEl.textContent = this.liveStats.avgMs ? `${Math.round(this.liveStats.avgMs)} ms` : '—';
    }

    renderFeed() {
      const box = document.getElementById('lm-feed-list');
      if (!box) return;
      if (!this.feedRows.length) {
        box.innerHTML = '<div class="lm-empty">尚無請求軌跡。開始壓測或點擊「預覽模擬」後，即可在這裡查看。</div>';
        return;
      }
      box.innerHTML = this.feedRows.map((r) => {
        const isProxy = r.mode === 'proxy';
        const modeTag = isProxy
          ? '<span class="lm-mode proxy">代理</span>'
          : '<span class="lm-mode direct">直連</span>';
        const statusCls = r.ok ? 'ok' : 'err';
        return `
          <div class="lm-feed-row">
            <span class="lm-time mono">${escHtml(r.ts || '')}</span>
            ${modeTag}
            <span class="lm-ip mono" title="${escHtml(r.src_ip)}">${escHtml(r.src_ip)}</span>
            <span class="lm-reg">${escHtml(r.src_region || '—')}</span>
            <span class="lm-code mono ${statusCls}">${escHtml(r.code || '200')}</span>
            <span class="lm-ms mono">${r.ms != null ? escHtml(r.ms) + 'ms' : '—'}</span>
          </div>`;
      }).join('');
    }

    renderIpList() {
      const box = document.getElementById('lm-ip-list');
      if (!box) return;
      const items = Array.from(this.ipStats.values())
        .sort((a, b) => b.total - a.total)
        .slice(0, 40);
      if (!items.length) {
        box.innerHTML = '<div class="lm-empty">尚未記錄發送來源 IP。</div>';
        return;
      }
      box.innerHTML = items.map((item) => {
        const avg = item.total ? Math.round(item.sumMs / item.total) : 0;
        const okPct = item.total ? Math.round((item.ok / item.total) * 100) : 100;
        const isProxy = item.mode === 'proxy';
        return `
          <button type="button" class="lm-ip-row" data-lat="${item.lat}" data-lon="${item.lon}" title="點擊定位地球到 ${escHtml(item.ip)}">
            <span class="lm-mode ${isProxy ? 'proxy' : 'direct'}">${isProxy ? '代理' : '節點'}</span>
            <span class="lm-ip-main">
              <span class="mono">${escHtml(item.ip)}</span>
              <span class="lm-ip-sub">${escHtml(item.region)} · 成功率 ${okPct}% · 平均 ${avg}ms</span>
            </span>
            <span class="lm-ip-count mono">${item.total.toLocaleString('zh-TW')}</span>
          </button>`;
      }).join('');
    }

    project(vec, frame, altitude = 1) {
      const { cx, cy, radius, rotation: [cyaw, syaw, spitch, cpitch] } = frame;
      const x = vec[0] * cyaw + vec[2] * syaw;
      const z = -vec[0] * syaw + vec[2] * cyaw;
      const scale = radius * altitude;
      const px = x * scale;
      const py = (z * spitch - vec[1] * cpitch) * scale;
      const depth = vec[1] * spitch + z * cpitch;
      return { x: cx + px, y: cy + py, z: depth, visible: depth >= 0 || px * px + py * py > radius * radius };
    }

    startLoop() {
      this.lastFrame = null;
      const step = (timestamp) => {
        if (!this.active) return;
        const now = timestamp / 1000;
        const dt = Math.min(0.05, Math.max(0, now - (this.lastFrame ?? now)));
        this.lastFrame = now;
        if (this.feedDirty) {
          this.feedDirty = false;
          this.renderFeed();
          this.renderIpList();
          this.updateHud();
        }
        this.draw(now, dt);
        this.rafId = requestAnimationFrame(step);
      };
      this.rafId = requestAnimationFrame(step);
    }

    updateCamera(now, dt) {
      if (this.focusTween) {
        const t = this.focusTween;
        const progress = clamp((now - t.started) / t.duration, 0, 1);
        const ease = progress * progress * (3 - 2 * progress);
        this.yaw = wrap(t.fromYaw + (t.yaw - t.fromYaw) * ease);
        this.pitch = t.fromPitch + (t.pitch - t.fromPitch) * ease;
        this.zoom = t.fromZoom + (t.zoom - t.fromZoom) * ease;
        if (progress === 1) this.focusTween = null;
        return;
      }

      this.zoom = this.motionPreference.matches
        ? this.goalZoom
        : this.zoom + (this.goalZoom - this.zoom) * (1 - Math.exp(-dt * 14));
      if (Math.abs(this.goalZoom - this.zoom) < 0.0005) this.zoom = this.goalZoom;
      if (this.pointer) return;
      const [dx, dy] = this.velocity;
      if (Math.abs(dx) + Math.abs(dy) > 0.005) {
        this.yaw = wrap(this.yaw + dx * dt);
        this.pitch = clamp(this.pitch + dy * dt, -1.43, 1.43);
        this.velocity = this.velocity.map((v) => v * Math.exp(-dt * 8.5));
      } else if (this.autoRotate && now >= this.interactiveUntil) {
        const ease = clamp((now - this.interactiveUntil) * 1.8, 0, 1);
        this.yaw = wrap(this.yaw + dt * 0.074 * ease);
      }
    }

    draw(now, dt) {
      const { canvas, ctx } = this;
      if (!ctx) return;
      const w = canvas.clientWidth;
      const h = canvas.clientHeight;
      if (!w || !h) return;
      const dpr = Math.min(window.devicePixelRatio || 1, 2);
      const pixelW = Math.round(w * dpr);
      const pixelH = Math.round(h * dpr);
      if (canvas.width !== pixelW || canvas.height !== pixelH) {
        canvas.width = pixelW;
        canvas.height = pixelH;
      }
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      ctx.clearRect(0, 0, w, h);

      this.updateCamera(now, dt);
      const frame = {
        cx: w / 2,
        cy: h / 2,
        radius: Math.min(w * 0.414, h * 0.407) * this.zoom,
        rotation: [Math.cos(this.yaw), Math.sin(this.yaw), Math.sin(this.pitch), Math.cos(this.pitch)],
      };
      this.earth.draw(ctx, w, h, dpr, frame.cx, frame.cy, frame.radius, frame.rotation, now);
      this.drawOrbitScale(ctx, frame);
      this.drawRoutes(ctx, frame, now);
      this.drawMarkers(ctx, frame, now);
      this.drawLabels(ctx, frame, w, h, now);
    }

    drawOrbitScale(ctx, { cx, cy, radius }) {
      const outer = radius * 1.17;
      ctx.save();
      ctx.lineWidth = 1;
      ctx.strokeStyle = 'rgba(112, 166, 222, 0.14)';
      ctx.setLineDash([2, 7]);
      drawCircle(ctx, cx, cy, outer);
      ctx.stroke();
      ctx.setLineDash([]);
      ctx.strokeStyle = 'rgba(112, 166, 222, 0.19)';
      ctx.beginPath();
      const inner = outer - 3;
      for (let i = 0; i < 8; i += 1) {
        const angle = i * TAU / 8;
        const x = Math.cos(angle);
        const y = Math.sin(angle);
        ctx.moveTo(cx + x * inner, cy + y * inner);
        ctx.lineTo(cx + x * (outer + 4), cy + y * (outer + 4));
      }
      ctx.stroke();
      ctx.restore();
    }

    traceRoute(ctx, route, frame, from, to, steps) {
      ctx.beginPath();
      let last = null;
      for (let step = 0; step <= steps; step += 1) {
        const t = from + (to - from) * step / steps;
        const point = this.project(routePoint(route, t), frame, 1 + route.height * Math.sin(Math.PI * t));
        if (point.visible) {
          if (last?.visible) ctx.lineTo(point.x, point.y);
          else ctx.moveTo(point.x, point.y);
        }
        last = point;
      }
      return last;
    }

    drawRoutes(ctx, frame, now) {
      const reduced = this.motionPreference.matches;
      this.arcs = this.arcs.filter((route) => now < route.started + route.duration + 0.40);
      ctx.save();
      ctx.lineCap = 'round';
      for (const route of this.arcs) {
        const elapsed = Math.max(0, now - route.started);
        const t = elapsed / route.duration;
        const fade = 1 - clamp((elapsed - route.duration) / 0.40, 0, 1);
        ctx.strokeStyle = rgba(route.color, (reduced ? 0.47 : 0.16) * fade);
        ctx.lineWidth = reduced ? 1.4 : 0.9;
        this.traceRoute(ctx, route, frame, 0, 1, 22);
        ctx.stroke();

        if (reduced) continue;
        if (t < 1.18) {
          const head = Math.min(t, 1);
          const tail = Math.max(0, head - 0.24);
          let last;
          for (let band = 0; band < 4; band += 1) {
            const from = tail + (head - tail) * band / 4;
            const to = tail + (head - tail) * (band + 1) / 4;
            last = this.traceRoute(ctx, route, frame, from, to, 4);
            ctx.strokeStyle = rgba(route.color, (0.10 + band * 0.25) * fade);
            ctx.lineWidth = 0.75 + band * 0.42;
            ctx.stroke();
          }
          if (last?.visible && t < 1) {
            drawCircle(ctx, last.x, last.y, 4.7);
            ctx.fillStyle = rgba(route.color, 0.22);
            ctx.fill();
            drawCircle(ctx, last.x, last.y, 2.25);
            ctx.fillStyle = rgba(lighten(route.color), 0.97);
            ctx.fill();
          }
        }
        if (t >= 1 && !route.arrived) {
          route.arrived = true;
          const latest = this.ripples.at(-1);
          if (!latest || now - latest.started > 0.12) {
            this.ripples.push({ v: route.b, color: route.color, started: now });
          }
        }
      }

      this.ripples = this.ripples.filter((ripple) => now - ripple.started < 0.70);
      if (!reduced) {
        for (const ripple of this.ripples) {
          const p = this.project(ripple.v, frame);
          if (p.z <= 0) continue;
          const t = (now - ripple.started) / 0.70;
          drawCircle(ctx, p.x, p.y, 5 + 24 * (1 - (1 - t) ** 2));
          ctx.strokeStyle = rgba(ripple.color, 0.46 * (1 - t) ** 2);
          ctx.lineWidth = 1.15;
          ctx.stroke();
        }
      }
      ctx.restore();
    }

    drawMarkers(ctx, frame, now) {
      for (const [key, stack] of this.stacks) {
        const age = now - (stack.started ?? now);
        if (!stack.fixed && age > 8) {
          this.stacks.delete(key);
          continue;
        }
        const p = this.project(latLonToVec(stack.lat, stack.lon), frame);
        if (p.z <= 0) continue;
        const light = Math.min(1, p.z * 4);
        const fresh = stack.fixed ? 0.15 : Math.max(0.20, Math.exp(-age * 0.95));
        const color = stack.rgb || IDLE;
        drawCircle(ctx, p.x, p.y, 5 + fresh * 3);
        ctx.fillStyle = rgba(color, 0.16 * fresh * light);
        ctx.fill();
        ctx.strokeStyle = rgba(color, (0.29 + fresh * 0.19) * light);
        ctx.lineWidth = 1;
        ctx.stroke();
        drawCircle(ctx, p.x, p.y, stack.fixed ? 2 : 2.7);
        ctx.fillStyle = rgba(lighten(color, 28), 0.93 * light);
        ctx.fill();
      }

      const marker = this.targetMarker;
      if (!marker) return;
      const p = this.project(latLonToVec(marker.lat, marker.lon), frame);
      if (p.z <= 0) return;
      drawCircle(ctx, p.x, p.y, 11);
      ctx.fillStyle = rgba(TARGET, 0.14);
      ctx.fill();
      ctx.strokeStyle = rgba(TARGET, 0.63);
      ctx.lineWidth = 1;
      ctx.stroke();
      ctx.beginPath();
      ctx.moveTo(p.x, p.y - 5);
      ctx.lineTo(p.x + 5, p.y);
      ctx.lineTo(p.x, p.y + 5);
      ctx.lineTo(p.x - 5, p.y);
      ctx.closePath();
      ctx.fillStyle = rgba(TARGET, 1);
      ctx.fill();
    }

    drawLabels(ctx, frame, width, height, now) {
      this.callouts = this.callouts.filter((label) => now - label.refreshed < 2.65);
      if (!this.showLabels) return;
      const labels = this.callouts.map((label) => ({
        ...label, point: this.project(label.v, frame),
      })).filter((label) => label.point.z > 0.13).sort((a, b) => b.refreshed - a.refreshed);

      const target = this.targetMarker;
      if (target) {
        const point = this.project(latLonToVec(target.lat, target.lon), frame);
        if (point.z > 0.13) labels.unshift({ point, text: target.domain || target.ip, color: TARGET, started: now - 0.3, refreshed: now });
      }

      ctx.save();
      ctx.font = '600 11px "JetBrains Mono", ui-monospace, monospace';
      ctx.textBaseline = 'middle';
      const boxes = [];
      for (const label of labels) {
        const p = label.point;
        const text = label.text || `${label.ip}${label.region && label.region !== '—' ? ' · ' + label.region : ''}`;
        const boxW = Math.min(ctx.measureText(text).width + 26, width * 0.52);
        const boxH = 24;
        const x = p.x + boxW + 18 < width - 8 ? p.x + 16 : p.x - 16 - boxW;
        if (x < 8 || x + boxW > width - 8) continue;
        const options = [p.y - 31, p.y + 8, p.y - 61];
        const y = options.find((top) => top >= 8 && top + boxH < height - 8 &&
          !boxes.some((b) => x < b.x + b.w + 5 && x + boxW + 5 > b.x && top < b.y + boxH + 5 && top + boxH + 5 > b.y));
        if (y === undefined) continue;
        boxes.push({ x, y, w: boxW });
        const age = now - label.started;
        ctx.globalAlpha = this.motionPreference.matches ? 1 : clamp(Math.min(age * 7, (2.65 - (now - label.refreshed)) * 2), 0, 1);
        ctx.strokeStyle = rgba(label.color, 0.45);
        ctx.lineWidth = 1;
        ctx.beginPath();
        ctx.moveTo(p.x, p.y);
        ctx.lineTo(x > p.x ? x : x + boxW, y + boxH / 2);
        ctx.stroke();
        ctx.beginPath();
        ctx.roundRect(x, y, boxW, boxH, 6);
        ctx.fillStyle = '#09192b';
        ctx.fill();
        ctx.stroke();
        drawCircle(ctx, x + 8, y + boxH / 2, 2.25);
        ctx.fillStyle = rgba(label.color, 1);
        ctx.fill();
        ctx.fillStyle = '#e5f1ff';
        ctx.fillText(text, x + 15, y + boxH / 2, boxW - 20);
        if (boxes.length >= 5) break;
      }
      ctx.restore();
    }
  }

  window.LiveMap = new LiveGlobe();
})();
