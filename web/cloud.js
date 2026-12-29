// Input is one current LiDAR scan: interleaved x, y, z (metres), intensity.
// Draw only the supplied samples. In particular, never accumulate old scans
// without a time-aligned pose transform.
(() => {
  'use strict';
  const clamp = (x, a, b) => Math.min(b, Math.max(a, x));
  const colors = [[65,135,255], [33,226,255], [64,239,175], [243,228,92], [255,132,69]];
  const tones = 96;
  const palette = Array.from({length: tones}, (_, index) => {
    const t = index * 4 / (tones - 1), k = Math.min(3, Math.floor(t));
    const rgb = colors[k].map((c, j) => Math.round(c + (colors[k + 1][j] - c) * (t - k)));
    return 'rgb(' + rgb.join(',') + ')';
  });

  class CloudView {
    constructor(canvas) {
      this.canvas = canvas;
      this.ctx = canvas.getContext('2d', {alpha: false});
      this.grid = document.createElement('canvas');
      this.mode = 'height';
      this.points = null;
      this.bins = new Int32Array(tones * 4);
      this.next = new Int32Array(0);
      this.drag = null;
      this.pending = false;
      this.reset();
      this.resize();
      this.observe = new ResizeObserver(() => this.resize());
      this.observe.observe(canvas);
      canvas.style.touchAction = 'none';
      canvas.style.cursor = 'grab';
      canvas.addEventListener('pointerdown', e => {
        if (!e.isPrimary || e.button !== 0) return;
        canvas.setPointerCapture(e.pointerId);
        this.drag = {id: e.pointerId, x: e.clientX, y: e.clientY, yaw: this.yaw, pitch: this.pitch};
        canvas.style.cursor = 'grabbing';
      });
      canvas.addEventListener('pointermove', e => {
        const d = this.drag;
        if (!d || d.id !== e.pointerId) return;
        this.yaw = d.yaw - (e.clientX - d.x) * 0.009;
        this.pitch = clamp(d.pitch + (e.clientY - d.y) * 0.008, 0.03, Math.PI / 2);
        this.invalidate();
      });
      canvas.addEventListener('lostpointercapture', e => {
        if (this.drag && this.drag.id === e.pointerId) {
          this.drag = null;
          canvas.style.cursor = 'grab';
          this.drawSoon();
        }
      });
      canvas.addEventListener('wheel', e => {
        e.preventDefault();
        const pixels = e.deltaY * (e.deltaMode === 1 ? 16 : e.deltaMode === 2 ? 300 : 1);
        this.zoom(Math.exp(-clamp(pixels, -240, 240) * 0.0017));
      }, {passive: false});
    }

    set(scan) {
      this.points = scan instanceof Float32Array && scan.length % 4 === 0 ? scan : null;
      this.drawSoon();
    }

    color(mode) {
      this.mode = mode === 'intensity' ? mode : 'height';
      this.drawSoon();
    }

    reset() {
      // A fixed orbit keeps the view stable when a near or distant return drops out.
      this.yaw = -0.67;
      this.pitch = 0.53;
      this.factor = 1;
      this.invalidate();
    }

    top() {
      this.yaw = this.pitch = Math.PI / 2; // +X forward, +Y left
      this.factor = 0.78;
      this.invalidate();
    }

    zoom(factor) {
      if (!Number.isFinite(factor) || factor <= 0) return;
      this.factor = clamp(this.factor * factor, 0.22, 9);
      this.invalidate();
    }

    resize() {
      const dpr = Math.min(window.devicePixelRatio || 1, 2.5);
      const width = Math.round(this.canvas.clientWidth * dpr);
      const height = Math.round(this.canvas.clientHeight * dpr);
      if (!width || !height) return;
      if (width === this.w && height === this.h && dpr === this.dpr) return;
      this.w = this.canvas.width = this.grid.width = width;
      this.h = this.canvas.height = this.grid.height = height;
      this.dpr = dpr;
      this.invalidate();
    }

    invalidate() {
      this.dirty = true;
      this.drawSoon();
    }

    drawSoon() {
      if (this.pending || !this.w) return;
      this.pending = true;
      requestAnimationFrame(() => {
        this.pending = false;
        if (this.dirty) this.prepare();
        this.ctx.drawImage(this.grid, 0, 0);
        if (this.points && this.points.length) this.paintPoints();
        this.axes();
      });
    }

    prepare() {
      this.dirty = false;
      const w = this.w, h = this.h, r = this.dpr;
      const u = Math.cos(this.yaw), v = Math.sin(this.yaw);
      const a = Math.sin(this.pitch), b = Math.cos(this.pitch);
      const scale = Math.min(w / 13.4, h / 8.65) * this.factor;
      // Fade the perspective term to zero at the nadir for a true plan view.
      const k = b / 21;
      this.camera = {u, v, a, b, scale, k};
      this.project = (x, y, z) => {
        x -= 0.4; y += 0.8; z -= 0.85;
        const fwd = x * v + y * u;
        const f = scale / Math.max(0.12, 1 + k * (b * fwd - a * z));
        return [w / 2 + f * (x * u - y * v), h / 2 - f * (a * fwd + b * z)];
      };
      const c = this.grid.getContext('2d', {alpha: false});
      const bg = c.createRadialGradient(w * 0.49, h * 0.54, 0, w * 0.49, h * 0.54, Math.hypot(w, h) * 0.52);
      bg.addColorStop(0, '#102335');
      bg.addColorStop(0.64, '#0a1624');
      bg.addColorStop(1, '#080f19');
      c.fillStyle = bg;
      c.fillRect(0, 0, w, h);
      const vertex = (x, y) => c.lineTo(...this.project(x, y, 0));
      // Metre grid in the sensor XY plane. The rings are 2 m apart.
      for (let level = 0; level < 2; level++) {
        c.beginPath();
        for (let i = -15; i <= 15; i++) {
          if ((i % 5 === 0) !== !!level) continue;
          c.moveTo(...this.project(-15, i, 0)); vertex(15, i);
          c.moveTo(...this.project(i, -15, 0)); vertex(i, 15);
        }
        c.strokeStyle = level ? 'rgba(107,159,193,0.31)' : 'rgba(96,148,184,0.19)';
        c.lineWidth = (level ? 0.9 : 0.68) * r;
        c.stroke();
      }
      c.lineWidth = r * 0.95;
      for (let radius = 2; radius <= 14; radius += 2) {
        c.beginPath();
        c.moveTo(...this.project(radius, 0, 0));
        for (let i = 1; i <= 144; i++) {
          const t = i * Math.PI / 72;
          vertex(radius * Math.cos(t), radius * Math.sin(t));
        }
        c.strokeStyle = 'rgba(93,178,217,' + (0.43 - radius * 0.018) + ')';
        c.stroke();
      }
    }

    paintPoints() {
      const {u, v, a, b, scale, k} = this.camera;
      const w = this.w, h = this.h, c = this.ctx;
      const p = this.points, n = p.length / 4;
      const intensity = this.mode === 'intensity';
      // Group pixels by distance and colour. Reuse storage to avoid making
      // tens of thousands of Canvas state changes and objects on every scan.
      if (n > this.next.length) {
        this.next = new Int32Array(n);
        this.xs = new Float32Array(n);
        this.ys = new Float32Array(n);
      }
      const {next, xs, ys, bins} = this;
      bins.fill(-1);
      for (let i = 0, j = 0; i < n; i++, j += 4) {
        const x = p[j] - 0.4, y = p[j+1] + 0.8, z = p[j+2] - 0.85;
        const fwd = x * v + y * u;
        const depth = b * fwd - a * z;
        const d = 1 + k * depth;
        if (d < 0.12) continue;
        const f = scale / d;
        const px = w / 2 + f * (x * u - y * v), py = h / 2 - f * (a * fwd + b * z);
        if (!(px >= 0 && py >= 0 && px < w && py < h)) continue;
        const t = intensity ? Math.sqrt(Math.max(0, p[j+3]) / 255) : (p[j+2] + 0.3) / 4.4;
        if (!Number.isFinite(t)) continue;
        const layer = depth > 3 ? 0 : depth > 0 ? 1 : depth > -3 ? 2 : 3;
        const id = layer * tones + Math.round(clamp(t, 0, 1) * (tones - 1));
        xs[i] = px; ys[i] = py;
        next[i] = bins[id]; bins[id] = i;
      }
      const size = this.dpr * clamp(Math.pow(scale / (32 * this.dpr), 0.35), 0.8, 2.0);
      for (let id = 0; id < bins.length; id++) {
        const head = bins[id];
        if (head < 0) continue;
        const layer = Math.floor(id / tones);
        c.fillStyle = palette[id % tones];
        const s = size * (1.18 + 0.18 * layer);
        c.globalAlpha = 0.68 + layer * 0.1;
        for (let i = head; i !== -1; i = next[i]) {
          c.fillRect(xs[i] - s/2, ys[i] - s/2, s, s);
        }
      }
      c.globalAlpha = 1;
    }

    axes() {
      const c = this.ctx, r = this.dpr, [x, y] = this.project(0, 0, 0);
      c.save();
      c.lineCap = 'round';
      const arrow = (color, target) => {
        const [tx, ty] = target, dx = tx - x, dy = ty - y, length = Math.hypot(dx, dy);
        if (length < 5 * r) return;
        const hx = 4.5 * r * dx / length, hy = 4.5 * r * dy / length;
        c.beginPath();
        c.moveTo(x, y); c.lineTo(tx, ty);
        c.lineTo(tx - hx - hy/2, ty - hy + hx/2);
        c.moveTo(tx, ty); c.lineTo(tx - hx + hy/2, ty - hy - hx/2);
        c.strokeStyle = '#041225'; c.lineWidth = 3.8 * r; c.stroke();
        c.strokeStyle = color; c.lineWidth = 1.85 * r; c.stroke();
      };
      arrow('#ff7164', this.project(1, 0, 0));
      arrow('#57f4a5', this.project(0, 1, 0));
      arrow('#6ab6ff', this.project(0, 0, 1));
      c.restore();
    }
  }

  window.CloudView = CloudView;
})();
