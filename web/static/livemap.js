/* ================================================================
   3D Cyber Globe Live Load-Test Visualizer (Zero Dependencies)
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

  function mixRgb(a, b, t) {
    return [0, 1, 2].map((i) => Math.round(a[i] * (1 - t) + b[i] * t));
  }

  function lighten(c, amt) {
    const d = amt == null ? 70 : amt;
    return c.map((v) => Math.min(255, v + d));
  }

  // 簡化世界陸塊多邊形 [lon, lat]
  const LANDMASSES = [
    // North America
    [[-168,66],[-162,71],[-140,70],[-125,71],[-110,73],[-95,70],[-82,66],[-78,52],[-64,60],[-55,52],[-60,46],[-70,42],[-76,35],[-81,25],[-83,30],[-90,29],[-97,26],[-96,19],[-87,21],[-84,11],[-78,8],[-80,9],[-85,11],[-92,15],[-105,20],[-110,24],[-117,32],[-124,41],[-124,49],[-135,57],[-152,60],[-165,61]],
    // Greenland
    [[-52,60],[-43,60],[-34,68],[-20,76],[-25,82],[-50,82],[-68,76],[-54,68]],
    // South America
    [[-78,9],[-72,12],[-62,10],[-50,1],[-35,-6],[-38,-14],[-41,-22],[-48,-28],[-54,-34],[-62,-40],[-67,-47],[-69,-55],[-74,-53],[-73,-42],[-71,-30],[-70,-18],[-77,-12],[-81,-5],[-79,2]],
    // UK & Ireland
    [[-6,50],[-5,54],[-6,58],[-2,58],[1,53],[1,51]],
    [[-10,52],[-9,55],[-6,55],[-6,52]],
    // Europe + Scandinavia
    [[-9,37],[-9,43],[-2,43],[-4,48],[2,51],[8,54],[8,58],[5,61],[14,68],[24,71],[31,70],[28,60],[22,60],[18,59],[13,56],[19,54],[24,55],[29,46],[28,41],[24,38],[22,40],[18,40],[16,38],[12,42],[14,45],[9,44],[4,43],[-1,38],[-5,36]],
    // Africa
    [[-6,36],[10,37],[12,33],[24,32],[32,31],[35,26],[43,12],[51,12],[48,4],[41,-2],[40,-11],[35,-20],[32,-27],[26,-34],[18,-35],[15,-26],[12,-15],[12,-6],[9,4],[3,6],[-7,5],[-17,15],[-16,23],[-10,31]],
    // Madagascar
    [[44,-25],[47,-25],[50,-15],[49,-12],[45,-16],[44,-21]],
    // Middle East + Eurasia + Russia + South/East Asia
    [[28,41],[41,42],[44,44],[52,47],[52,55],[60,62],[70,68],[85,73],[105,76],[130,72],[160,69],[178,66],[168,60],[160,55],[157,51],[142,54],[140,46],[135,43],[129,40],[126,35],[129,35],[126,38],[122,40],[118,39],[122,37],[120,34],[122,31],[120,25],[114,22],[108,21],[109,13],[104,10],[100,13],[103,2],[100,6],[97,16],[91,22],[85,19],[80,10],[77,8],[73,18],[68,23],[61,25],[56,26],[50,29],[48,25],[56,22],[54,17],[44,13],[40,21],[35,28],[35,34],[32,36],[27,38]],
    // Japan
    [[130,32],[132,34],[136,35],[140,36],[141,41],[145,44],[141,45],[139,39],[135,36],[131,34]],
    // Taiwan
    [[120.1,22.0],[121.0,21.9],[121.9,25.0],[121.4,25.2],[120.3,24.0]],
    // Philippines
    [[120,14],[122,18],[123,14],[126,8],[124,6],[122,10]],
    // Sumatra / Java / Borneo
    [[95,5],[99,3],[105,-5],[104,-6],[99,-1],[96,2]],
    [[105,-6],[114,-8],[114,-7],[106,-6]],
    [[109,1],[116,6],[118,4],[116,-3],[110,-3]],
    // New Guinea
    [[132,-2],[141,-3],[150,-10],[146,-9],[138,-8],[132,-4]],
    // Australia
    [[114,-22],[122,-17],[131,-12],[136,-12],[136,-15],[141,-16],[142,-11],[146,-18],[153,-26],[151,-34],[147,-38],[139,-36],[132,-32],[122,-34],[115,-34],[114,-27]],
    // New Zealand
    [[167,-46],[172,-44],[178,-38],[174,-35],[172,-41],[166,-45]],
  ];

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

  function slerpVec(a, b, t) {
    let dot = a[0] * b[0] + a[1] * b[1] + a[2] * b[2];
    dot = Math.max(-1, Math.min(1, dot));
    const omega = Math.acos(dot);
    if (omega < 0.0005) return a;
    const sinO = Math.sin(omega);
    const s0 = Math.sin((1 - t) * omega) / sinO;
    const s1 = Math.sin(t * omega) / sinO;
    return [
      a[0] * s0 + b[0] * s1,
      a[1] * s0 + b[1] * s1,
      a[2] * s0 + b[2] * s1,
    ];
  }

  class CyberGlobe {
    constructor() {
      this.active = false;
      this.rafId = null;
      this.es = null;
      this.demoTimer = null;
      this.replayTimer = null;
      this.replayIdx = 0;
      this.replayItems = [];

      this.yaw = -1.65;
      this.pitch = 0.34;
      this.zoom = 1.0;
      this.autoRotate = true;
      this.showLabels = true;
      this.focusTween = null;

      this.dragging = false;
      this.dragX = 0;
      this.dragY = 0;

      this.stars = [];
      for (let i = 0; i < 185; i += 1) {
        this.stars.push({
          x: Math.random(),
          y: Math.random(),
          r: 0.5 + Math.random() * 1.4,
          phase: Math.random() * Math.PI * 2,
          speed: 0.6 + Math.random() * 1.6,
        });
      }

      this.arcs = [];
      this.ripples = [];
      this.callouts = [];
      this.stacks = new Map(); // key -> {lat, lon, mode, energy, region, ip, lastTs}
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

      // Pointer drag
      this.canvas.addEventListener('pointerdown', (e) => {
        this.dragging = true;
        this.dragX = e.clientX;
        this.dragY = e.clientY;
        this.focusTween = null;
        this.canvas.setPointerCapture(e.pointerId);
      });
      this.canvas.addEventListener('pointermove', (e) => {
        if (!this.dragging) return;
        const dx = e.clientX - this.dragX;
        const dy = e.clientY - this.dragY;
        this.dragX = e.clientX;
        this.dragY = e.clientY;
        this.yaw += dx * 0.0055;
        this.pitch = Math.max(-1.15, Math.min(1.15, this.pitch + dy * 0.0055));
      });
      const stopDrag = () => { this.dragging = false; };
      this.canvas.addEventListener('pointerup', stopDrag);
      this.canvas.addEventListener('pointercancel', stopDrag);

      this.canvas.addEventListener('wheel', (e) => {
        e.preventDefault();
        const factor = e.deltaY > 0 ? 0.92 : 1.08;
        this.zoom = Math.max(0.72, Math.min(1.85, this.zoom * factor));
      }, { passive: false });

      this.canvas.addEventListener('dblclick', () => {
        this.focusTween = { yaw: -1.65, pitch: 0.34, zoom: 1.0, t: 0 };
      });

      // Controls
      const rotBtn = document.getElementById('lm-toggle-rotate');
      if (rotBtn) {
        rotBtn.addEventListener('click', () => {
          this.autoRotate = !this.autoRotate;
          rotBtn.classList.toggle('active', this.autoRotate);
        });
      }
      const lblBtn = document.getElementById('lm-toggle-labels');
      if (lblBtn) {
        lblBtn.addEventListener('click', () => {
          this.showLabels = !this.showLabels;
          lblBtn.classList.toggle('active', this.showLabels);
        });
      }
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
          document.querySelectorAll('.lm-tab').forEach((t) => t.classList.toggle('active', t === tab));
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

    focusOn(lat, lon) {
      this.autoRotate = false;
      const rotBtn = document.getElementById('lm-toggle-rotate');
      if (rotBtn) rotBtn.classList.remove('active');
      this.focusTween = {
        yaw: -lon * DEG,
        pitch: Math.max(-1.1, Math.min(1.1, lat * DEG)),
        zoom: this.zoom,
        t: 0,
      };
    }

    async activate() {
      this.initDOM();
      if (this.active) return;
      this.active = true;
      await this.fetchMapInit();
      this.connectStream();
      this.startLoop();
    }

    deactivate() {
      this.active = false;
      if (this.rafId) {
        cancelAnimationFrame(this.rafId);
        this.rafId = null;
      }
      this.disconnectStream();
      this.stopDemo();
      this.stopReplay();
    }

    async fetchMapInit() {
      try {
        const res = await fetch('/api/loadtest/map-init', { credentials: 'same-origin' });
        if (!res.ok) return;
        const data = await res.json();
        this.mapMeta = data;
        // Seed surface stacks for known nodes so the globe isn't barren when idle
        (data.nodes || []).forEach((n) => {
          if (n.geo) {
            this.stacks.set(`node:${n.key}`, {
              lat: n.geo.lat,
              lon: n.geo.lon,
              mode: n.online ? 'direct' : 'idle',
              energy: n.online ? 0.45 : 0.15,
              region: n.region || '—',
              ip: n.host,
              rgb: nodeColor(n.key),
              lastTs: Date.now(),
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
        console.warn('[livemap init]', err);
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
        const c = nodeColor(node.key) || [100, 116, 139];
        const rgb = c.join(', ');
        const name = String(node.key || '').replace(/^bot-/, '');
        return `<span class="lm-leg node" title="${node.key}"><i style="background:rgb(${rgb});box-shadow:0 0 8px rgb(${rgb})"></i> ${name}</span>`;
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
      if (tick.total) this.liveStats.total = tick.total;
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
      if (btn) btn.disabled = true;
      try {
        const res = await fetch('/api/loadtest/replay?limit=120', { credentials: 'same-origin' });
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const data = await res.json();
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
        console.warn('[replay]', err);
      } finally {
        if (btn) btn.disabled = false;
      }
    }

    stopReplay() {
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
      // 1 request = 1 arc (cap max active arcs for smooth 60fps)
      if (this.arcs.length > 140) this.arcs.shift();
      this.arcs.push({
        a: latLonToVec(evt.src_geo.lat, evt.src_geo.lon),
        b: latLonToVec(evt.dst_geo.lat, evt.dst_geo.lon),
        t: 0,
        speed: 0.015 + Math.random() * 0.008,
        mode,
        ok: Boolean(evt.ok),
        rgb: nodeColor(evt.node),
        alt: 0.22 + Math.random() * 0.22,
        rippled: false,
      });

      // Surface telemetry stack pulse
      const stackKey = evt.src_ip;
      this.stacks.set(stackKey, {
        lat: evt.src_geo.lat,
        lon: evt.src_geo.lon,
        mode: evt.ok ? mode : 'err',
        energy: 1.0,
        region: evt.src_region || '—',
        ip: evt.src_ip,
        rgb: nodeColor(evt.node),
        lastTs: now,
      });
      if (this.stacks.size > 160) {
        const oldest = this.stacks.keys().next().value;
        this.stacks.delete(oldest);
      }

      // Floating IP callout badge on globe
      if (this.showLabels) {
        const recentSame = this.callouts.find((c) => c.ip === evt.src_ip && c.life > 0.5);
        if (!recentSame) {
          if (this.callouts.length >= 8) this.callouts.shift();
          this.callouts.push({
            ip: evt.src_ip,
            region: evt.src_region || '',
            mode: evt.ok ? mode : 'err',
            lat: evt.src_geo.lat,
            lon: evt.src_geo.lon,
            life: 1.0,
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

      this.renderFeed();
      this.renderIpList();
      this.updateHud();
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
        pill.textContent = label;
        pill.className = 'chip ' + cls;
      }
      if (modeEl) {
        const isProxy = (this.liveStats.plan || '').includes('proxy');
        modeEl.textContent = isProxy ? '單一請求 + 代理多 IP' : '單一請求直連';
        modeEl.className = 'chip ' + (isProxy ? 'proxy-pill' : 'direct-pill');
      }
      if (targetEl) {
        const tm = this.targetMarker;
        targetEl.textContent = tm
          ? `目標：${tm.domain}${tm.ip ? ' (' + tm.ip + ')' : ''}`
          : (this.liveStats.domain ? `目標：${this.liveStats.domain}` : '等待壓測目標連線…');
      }
      if (rpsEl) {
        const shownRps = (!this.demoTimer && !this.replayTimer && this.liveStats.rps)
          ? Math.round(this.liveStats.rps)
          : this.localRps;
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
        box.innerHTML = '<div class="lm-empty">尚無請求軌跡。發起壓測或點擊「預覽模擬」即可即時觀看每條發送 IP 軌跡。</div>';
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
            <span class="lm-ip mono">${escHtml(r.src_ip)}</span>
            <span class="lm-reg">${escHtml(r.src_region || '—')}</span>
            <span class="lm-code mono ${statusCls}">${escHtml(r.code || '200')}</span>
            <span class="lm-ms mono">${r.ms != null ? r.ms + 'ms' : '—'}</span>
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

    project(vec, cx, cy, R, altitude = 1.0) {
      const cyaw = Math.cos(this.yaw);
      const syaw = Math.sin(this.yaw);
      const cpitch = Math.cos(this.pitch);
      const spitch = Math.sin(this.pitch);

      // Rotate around Y (yaw)
      const x1 = vec[0] * cyaw + vec[2] * syaw;
      const y1 = vec[1];
      const z1 = -vec[0] * syaw + vec[2] * cyaw;

      // Rotate around X (pitch)
      const y2 = y1 * cpitch - z1 * spitch;
      const z2 = y1 * spitch + z1 * cpitch;

      const scale = R * altitude;
      return {
        x: cx + x1 * scale,
        y: cy - y2 * scale,
        z: z2,
      };
    }

    startLoop() {
      const step = () => {
        if (!this.active) return;
        this.draw();
        this.rafId = requestAnimationFrame(step);
      };
      this.rafId = requestAnimationFrame(step);
    }

    draw() {
      const canvas = this.canvas;
      const ctx = this.ctx;
      if (!canvas || !ctx) return;

      const dpr = Math.min(window.devicePixelRatio || 1, 2);
      const w = canvas.clientWidth;
      const h = canvas.clientHeight;
      if (!w || !h) return;
      if (canvas.width !== Math.floor(w * dpr) || canvas.height !== Math.floor(h * dpr)) {
        canvas.width = Math.floor(w * dpr);
        canvas.height = Math.floor(h * dpr);
      }

      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      const now = performance.now() * 0.001;

      if (this.focusTween) {
        this.focusTween.t += 0.08;
        this.yaw += (this.focusTween.yaw - this.yaw) * 0.14;
        this.pitch += (this.focusTween.pitch - this.pitch) * 0.14;
        if (this.focusTween.t >= 1.5) this.focusTween = null;
      } else if (this.autoRotate && !this.dragging) {
        this.yaw += 0.0018;
      }

      // Position globe centered with slight left offset on wide screens (room for right feed panel)
      const wide = w > 960;
      const cx = wide ? w * 0.41 : w * 0.5;
      const cy = h * 0.52;
      const R = Math.min(wide ? w * 0.34 : w * 0.4, h * 0.39) * this.zoom;

      // 1. Deep space + emerald cosmic nebula backdrop
      ctx.fillStyle = '#020705';
      ctx.fillRect(0, 0, w, h);

      const nebula = ctx.createRadialGradient(cx, cy, R * 0.4, cx, cy, R * 2.25);
      nebula.addColorStop(0, 'rgba(16, 185, 129, 0.16)');
      nebula.addColorStop(0.45, 'rgba(6, 78, 59, 0.12)');
      nebula.addColorStop(1, 'rgba(2, 7, 5, 0)');
      ctx.fillStyle = nebula;
      ctx.fillRect(0, 0, w, h);

      // Stars
      for (let i = 0; i < this.stars.length; i += 1) {
        const s = this.stars[i];
        const alpha = 0.25 + 0.55 * (0.5 + 0.5 * Math.sin(now * s.speed + s.phase));
        ctx.fillStyle = `rgba(210, 240, 230, ${alpha.toFixed(2)})`;
        ctx.beginPath();
        ctx.arc(s.x * w, s.y * h, s.r, 0, Math.PI * 2);
        ctx.fill();
      }

      // 2. Outer atmospheric halo
      const halo = ctx.createRadialGradient(cx, cy, R * 0.92, cx, cy, R * 1.18);
      halo.addColorStop(0, 'rgba(16, 185, 129, 0.22)');
      halo.addColorStop(0.5, 'rgba(56, 189, 248, 0.08)');
      halo.addColorStop(1, 'rgba(0, 0, 0, 0)');
      ctx.fillStyle = halo;
      ctx.beginPath();
      ctx.arc(cx, cy, R * 1.18, 0, Math.PI * 2);
      ctx.fill();

      // 3. Earth sphere (clipped)
      ctx.save();
      ctx.beginPath();
      ctx.arc(cx, cy, R, 0, Math.PI * 2);
      ctx.clip();

      const sphereGrad = ctx.createRadialGradient(
        cx - R * 0.32, cy - R * 0.3, R * 0.12,
        cx, cy, R * 1.05
      );
      sphereGrad.addColorStop(0, '#1d262b');
      sphereGrad.addColorStop(0.55, '#11171b');
      sphereGrad.addColorStop(1, '#070a0c');
      ctx.fillStyle = sphereGrad;
      ctx.fillRect(cx - R, cy - R, R * 2, R * 2);

      // Subtle lat/lon graticule
      ctx.strokeStyle = 'rgba(148, 163, 184, 0.06)';
      ctx.lineWidth = 0.8;
      for (let lat = -60; lat <= 60; lat += 30) {
        ctx.beginPath();
        let started = false;
        for (let lon = -180; lon <= 180; lon += 10) {
          const p = this.project(latLonToVec(lat, lon), cx, cy, R);
          if (p.z > -0.05) {
            if (!started) { ctx.moveTo(p.x, p.y); started = true; }
            else ctx.lineTo(p.x, p.y);
          } else {
            started = false;
          }
        }
        ctx.stroke();
      }
      for (let lon = -180; lon < 180; lon += 30) {
        ctx.beginPath();
        let started = false;
        for (let lat = -85; lat <= 85; lat += 8) {
          const p = this.project(latLonToVec(lat, lon), cx, cy, R);
          if (p.z > -0.05) {
            if (!started) { ctx.moveTo(p.x, p.y); started = true; }
            else ctx.lineTo(p.x, p.y);
          } else {
            started = false;
          }
        }
        ctx.stroke();
      }

      // Continents
      ctx.fillStyle = 'rgba(54, 65, 72, 0.88)';
      ctx.strokeStyle = 'rgba(148, 163, 184, 0.24)';
      ctx.lineWidth = 0.9;
      for (let i = 0; i < LANDMASSES.length; i += 1) {
        const poly = LANDMASSES[i];
        let frontCount = 0;
        const pts = poly.map(([lon, lat]) => {
          const v = latLonToVec(lat, lon);
          const p = this.project(v, cx, cy, R);
          if (p.z > 0) frontCount += 1;
          return p;
        });
        if (frontCount < 2) continue;
        ctx.beginPath();
        pts.forEach((p, idx) => {
          // Clamp slightly back-facing edge vertices onto horizon limb for clean wrap
          if (p.z < 0) {
            const dx = p.x - cx;
            const dy = p.y - cy;
            const len = Math.hypot(dx, dy) || 1;
            const px = cx + (dx / len) * R;
            const py = cy + (dy / len) * R;
            if (idx === 0) ctx.moveTo(px, py);
            else ctx.lineTo(px, py);
          } else if (idx === 0) {
            ctx.moveTo(p.x, p.y);
          } else {
            ctx.lineTo(p.x, p.y);
          }
        });
        ctx.closePath();
        ctx.fill();
        ctx.stroke();
      }

      // Inner rim shadow
      const rimShade = ctx.createRadialGradient(cx, cy, R * 0.72, cx, cy, R);
      rimShade.addColorStop(0, 'rgba(0,0,0,0)');
      rimShade.addColorStop(1, 'rgba(0,0,0,0.48)');
      ctx.fillStyle = rimShade;
      ctx.fillRect(cx - R, cy - R, R * 2, R * 2);
      ctx.restore();

      // Thin crisp limb ring
      ctx.strokeStyle = 'rgba(52, 211, 153, 0.25)';
      ctx.lineWidth = 1.1;
      ctx.beginPath();
      ctx.arc(cx, cy, R, 0, Math.PI * 2);
      ctx.stroke();

      // 4. Vertical telemetry stacks on globe surface (matching screenshot)
      this.stacks.forEach((st) => {
        st.energy = Math.max(0.22, st.energy * 0.985);
        const v = latLonToVec(st.lat, st.lon);
        const p0 = this.project(v, cx, cy, R, 1.0);
        if (p0.z <= 0.02) return;

        const segments = st.energy > 0.5 ? 5 : 3;
        const baseColor = st.rgb
          ? (st.mode === 'err' ? mixRgb(st.rgb, [244, 63, 94], 0.6) : st.rgb)
          : st.mode === 'proxy'
            ? [236, 72, 153]
            : st.mode === 'err'
              ? [244, 63, 94]
              : st.mode === 'direct'
                ? [56, 189, 248]
                : [100, 116, 139];

        // Surface glow dot
        ctx.fillStyle = `rgba(${baseColor[0]}, ${baseColor[1]}, ${baseColor[2]}, ${0.5 + st.energy * 0.5})`;
        ctx.beginPath();
        ctx.arc(p0.x, p0.y, 2.3, 0, Math.PI * 2);
        ctx.fill();

        for (let s = 1; s <= segments; s += 1) {
          const pA = this.project(v, cx, cy, R, 1 + s * 0.015);
          const pB = this.project(v, cx, cy, R, 1 + (s + 0.65) * 0.015);
          const alpha = (0.85 - s * 0.12) * st.energy;
          ctx.strokeStyle = `rgba(${baseColor[0]}, ${baseColor[1]}, ${baseColor[2]}, ${alpha.toFixed(2)})`;
          ctx.lineWidth = 2.0;
          ctx.beginPath();
          ctx.moveTo(pA.x, pA.y);
          ctx.lineTo(pB.x, pB.y);
          ctx.stroke();
        }
      });

      // 5. Target marker bullseye
      if (this.targetMarker) {
        const tv = latLonToVec(this.targetMarker.lat, this.targetMarker.lon);
        const tp = this.project(tv, cx, cy, R, 1.004);
        if (tp.z > 0) {
          const pulse = 5 + ((now * 14) % 14);
          ctx.strokeStyle = 'rgba(244, 63, 94, 0.72)';
          ctx.lineWidth = 1.3;
          ctx.beginPath();
          ctx.arc(tp.x, tp.y, pulse, 0, Math.PI * 2);
          ctx.stroke();

          ctx.fillStyle = '#fb7185';
          ctx.beginPath();
          ctx.arc(tp.x, tp.y, 3.6, 0, Math.PI * 2);
          ctx.fill();
        }
      }

      // 6. 3D Orbital Flight Arcs (1 request = 1 arc)
      ctx.save();
      ctx.globalCompositeOperation = 'lighter';
      for (let i = this.arcs.length - 1; i >= 0; i -= 1) {
        const arc = this.arcs[i];
        arc.t += arc.speed;
        if (arc.t >= 1.0 && !arc.rippled) {
          arc.rippled = true;
          this.ripples.push({
            v: arc.b,
            r: 2,
            alpha: 0.9,
            mode: arc.ok ? arc.mode : 'err',
          });
        }
        if (arc.t >= 1.35) {
          this.arcs.splice(i, 1);
          continue;
        }

        const headT = Math.min(1.0, arc.t);
        const tailT = Math.max(0.0, arc.t - 0.34);
        const steps = 22;
        const color = arc.rgb
          ? (arc.ok ? arc.rgb.join(', ') : mixRgb(arc.rgb, [244, 63, 94], 0.6).join(', '))
          : !arc.ok
            ? '251, 113, 133'
            : arc.mode === 'proxy'
              ? '236, 72, 153'
              : '56, 189, 248';
        const headColor = arc.rgb
          ? (arc.ok ? lighten(arc.rgb).join(', ') : '254, 205, 211')
          : !arc.ok
            ? '254, 205, 211'
            : arc.mode === 'proxy'
              ? '251, 207, 232'
              : '224, 242, 254';

        let prev = null;
        for (let s = 0; s <= steps; s += 1) {
          const frac = s / steps;
          const u = tailT + (headT - tailT) * frac;
          const v = slerpVec(arc.a, arc.b, u);
          const elev = 1.0 + arc.alt * Math.sin(Math.PI * u);
          const p = this.project(v, cx, cy, R, elev);
          const visible = p.z > -0.15 || elev > 1.06;
          if (prev && visible && prev.visible) {
            const alpha = frac * (arc.t > 1 ? Math.max(0, 1 - (arc.t - 1) / 0.35) : 1) * 0.92;
            ctx.strokeStyle = `rgba(${color}, ${alpha.toFixed(3)})`;
            ctx.lineWidth = 0.7 + frac * 1.9;
            ctx.beginPath();
            ctx.moveTo(prev.x, prev.y);
            ctx.lineTo(p.x, p.y);
            ctx.stroke();
          }
          prev = { x: p.x, y: p.y, visible };
        }

        // Comet head spark
        if (arc.t <= 1.02 && prev && prev.visible) {
          ctx.fillStyle = `rgba(${headColor}, 0.95)`;
          ctx.beginPath();
          ctx.arc(prev.x, prev.y, 2.5, 0, Math.PI * 2);
          ctx.fill();
        }
      }

      // Impact shockwaves
      for (let i = this.ripples.length - 1; i >= 0; i -= 1) {
        const rp = this.ripples[i];
        rp.r += 0.9;
        rp.alpha -= 0.032;
        if (rp.alpha <= 0) {
          this.ripples.splice(i, 1);
          continue;
        }
        const p = this.project(rp.v, cx, cy, R, 1.005);
        if (p.z <= 0) continue;
        const c = rp.mode === 'proxy'
          ? '236, 72, 153'
          : rp.mode === 'err'
            ? '244, 63, 94'
            : '56, 189, 248';
        ctx.strokeStyle = `rgba(${c}, ${rp.alpha.toFixed(2)})`;
        ctx.lineWidth = 1.4;
        ctx.beginPath();
        ctx.arc(p.x, p.y, rp.r, 0, Math.PI * 2);
        ctx.stroke();
      }
      ctx.restore();

      // 7. Floating on-globe IP callout pills
      if (this.showLabels) {
        ctx.font = '600 10.5px "JetBrains Mono", monospace';
        ctx.textBaseline = 'middle';
        for (let i = this.callouts.length - 1; i >= 0; i -= 1) {
          const c = this.callouts[i];
          c.life -= 0.008;
          if (c.life <= 0) {
            this.callouts.splice(i, 1);
            continue;
          }
          const p = this.project(latLonToVec(c.lat, c.lon), cx, cy, R, 1.03);
          if (p.z <= 0.08) continue;

          const text = `${c.mode === 'proxy' ? 'PROXY ' : ''}${c.ip}${c.region && c.region !== '—' ? ' · ' + c.region : ''}`;
          const tw = ctx.measureText(text).width;
          const bw = tw + 12;
          const bh = 18;
          const bx = p.x + 8;
          const by = p.y - 16;
          const alpha = Math.min(1, c.life * 1.6);

          ctx.save();
          ctx.globalAlpha = alpha;
          ctx.fillStyle = 'rgba(7, 13, 22, 0.84)';
          ctx.strokeStyle = c.mode === 'proxy'
            ? 'rgba(236, 72, 153, 0.72)'
            : c.mode === 'err'
              ? 'rgba(244, 63, 94, 0.78)'
              : 'rgba(56, 189, 248, 0.72)';
          ctx.lineWidth = 1;
          ctx.beginPath();
          if (ctx.roundRect) ctx.roundRect(bx, by - bh / 2, bw, bh, 5);
          else ctx.rect(bx, by - bh / 2, bw, bh);
          ctx.fill();
          ctx.stroke();

          ctx.fillStyle = '#e2e8f0';
          ctx.fillText(text, bx + 6, by);
          ctx.restore();
        }
      }
    }
  }

  window.LiveMap = new CyberGlobe();
})();
