// Canvas editing surface. All mask geometry lives in source-image pixels;
// zoom/pan/CSS scaling only affect the view transform, never the mask.
export class CanvasEditor {
  constructor({ stage, canvas, onChange = () => {} }) {
    this.stage = stage;
    this.canvas = canvas;
    this.ctx = canvas.getContext('2d');
    this.mask = document.createElement('canvas');
    this.mctx = this.mask.getContext('2d', { willReadFrequently: true });
    this.image = new Image();
    this.view = { zoom: 1, x: 0, y: 0 };
    this.tool = 'pin';
    this.brush = 18;
    this.onChange = onChange;
    this.undoStack = [];
    this.redoStack = [];
    this.overlays = [];
    this.selected = false;
    this.spaceDown = false;
    this.drag = null;
    this.points = [];
    this.image.onload = () => {
      this.mask.width = this.image.naturalWidth;
      this.mask.height = this.image.naturalHeight;
      this.undoStack = [];
      this.redoStack = [];
      this.pending = null;
      this.wholeCaptured = false;
      this.selected = false;
      this.fit();
      this.onChange('image-loaded');
    };
    this._bind();
  }

  setImage(url) { this.image.src = url; }
  setTool(tool) { this.tool = tool; this.onChange('tool'); }
  setBrush(value) { this.brush = Number(value); }

  fit() {
    if (!this.image.naturalWidth) return;
    const padding = 32;
    const zoom = Math.min((this.stage.clientWidth - padding) / this.image.naturalWidth,
                          (this.stage.clientHeight - padding) / this.image.naturalHeight, 1);
    this.view.zoom = Math.max(0.05, zoom);
    this.center();
  }

  actual() { this.view.zoom = 1; this.center(); }

  center() {
    this.view.x = (this.stage.clientWidth - this.image.naturalWidth * this.view.zoom) / 2;
    this.view.y = (this.stage.clientHeight - this.image.naturalHeight * this.view.zoom) / 2;
    this.render();
  }

  zoomAt(factor, clientX, clientY) {
    const rect = this.canvas.getBoundingClientRect();
    const px = clientX - rect.left, py = clientY - rect.top;
    const old = this.view.zoom;
    const next = Math.min(16, Math.max(0.05, old * factor));
    this.view.x = px - (px - this.view.x) * (next / old);
    this.view.y = py - (py - this.view.y) * (next / old);
    this.view.zoom = next;
    this.render();
    this.onChange('zoom');
  }

  toImage(clientX, clientY) {
    const rect = this.canvas.getBoundingClientRect();
    return { x: (clientX - rect.left - this.view.x) / this.view.zoom,
             y: (clientY - rect.top - this.view.y) / this.view.zoom };
  }

  beginStroke() {
    this.pending = { regions: [] };
    this.wholeCaptured = false;
  }

  captureWhole() {
    if (!this.pending || this.wholeCaptured) return;
    this.pending.regions.push({
      x: 0, y: 0,
      data: this.mctx.getImageData(0, 0, this.mask.width, this.mask.height),
    });
    this.wholeCaptured = true;
  }

  captureRegion(x0, y0, x1, y1) {
    if (!this.pending || this.wholeCaptured) return;
    const left = Math.max(0, Math.floor(Math.min(x0, x1)));
    const top = Math.max(0, Math.floor(Math.min(y0, y1)));
    const right = Math.min(this.mask.width, Math.ceil(Math.max(x0, x1)));
    const bottom = Math.min(this.mask.height, Math.ceil(Math.max(y0, y1)));
    if (right <= left || bottom <= top) return;
    this.pending.regions.push({
      x: left, y: top,
      data: this.mctx.getImageData(left, top, right - left, bottom - top),
    });
  }

  commitStroke() {
    if (!this.pending) return;
    if (this.pending.regions.length) {
      this.undoStack.push(this.pending);
      if (this.undoStack.length > 24) this.undoStack.shift();
      this.redoStack = [];
    }
    this.pending = null;
    this.wholeCaptured = false;
  }

  restoreRegions(entry) {
    return entry.regions.map(region => ({
      x: region.x, y: region.y,
      data: this.mctx.getImageData(region.x, region.y,
                                   region.data.width, region.data.height),
    }));
  }

  refreshSelection() {
    // Downscale before scanning: a full 40 MP getImageData would allocate ~160 MB.
    const probe = document.createElement('canvas');
    probe.width = Math.min(64, this.mask.width);
    probe.height = Math.min(64, this.mask.height);
    const ctx = probe.getContext('2d', { willReadFrequently: true });
    ctx.drawImage(this.mask, 0, 0, probe.width, probe.height);
    const pixels = ctx.getImageData(0, 0, probe.width, probe.height).data;
    this.selected = pixels.some((value, index) => index % 4 === 3 && value > 0);
  }

  undo() {
    if (!this.undoStack.length) return;
    const entry = this.undoStack.pop();
    this.redoStack.push({ regions: this.restoreRegions(entry) });
    for (const region of entry.regions) this.mctx.putImageData(region.data, region.x, region.y);
    this.refreshSelection();
    this.render();
    this.onChange('undo');
  }

  redo() {
    if (!this.redoStack.length) return;
    const entry = this.redoStack.pop();
    this.undoStack.push({ regions: this.restoreRegions(entry) });
    for (const region of entry.regions) this.mctx.putImageData(region.data, region.x, region.y);
    this.refreshSelection();
    this.render();
    this.onChange('redo');
  }

  clearMask(record = true) {
    if (record) this.beginStroke();
    this.captureWhole();
    this.mctx.clearRect(0, 0, this.mask.width, this.mask.height);
    this.selected = false;
    if (record) this.commitStroke();
    this.render();
    this.onChange('clear');
  }

  exportMask() {
    const output = document.createElement('canvas');
    output.width = this.mask.width;
    output.height = this.mask.height;
    const ctx = output.getContext('2d');
    ctx.fillStyle = 'black';
    ctx.fillRect(0, 0, output.width, output.height);
    ctx.drawImage(this.mask, 0, 0);
    return output.toDataURL('image/png');
  }

  setOverlays(annotations) {
    this.overlays = (annotations || []).map(a => a.geometry || {}).filter(g => g.bbox);
    this.render();
  }

  paint(p1, p2) {
    const ctx = this.mctx;
    ctx.lineJoin = 'round';
    ctx.lineCap = 'round';
    if (this.tool === 'rect') {
      this.captureWhole();
      ctx.clearRect(0, 0, this.mask.width, this.mask.height);
      ctx.fillStyle = '#fff';
      ctx.fillRect(Math.min(p1.x, p2.x), Math.min(p1.y, p2.y),
                   Math.abs(p2.x - p1.x), Math.abs(p2.y - p1.y));
    } else if (this.tool === 'brush' || this.tool === 'eraser') {
      const pad = this.brush + 2;
      this.captureRegion(Math.min(p1.x, p2.x) - pad, Math.min(p1.y, p2.y) - pad,
                         Math.max(p1.x, p2.x) + pad, Math.max(p1.y, p2.y) + pad);
      ctx.globalCompositeOperation = this.tool === 'eraser' ? 'destination-out' : 'source-over';
      ctx.strokeStyle = '#fff';
      ctx.fillStyle = '#fff';
      ctx.lineWidth = this.brush * 2;
      ctx.beginPath();
      ctx.moveTo(p1.x, p1.y);
      ctx.lineTo(p2.x, p2.y);
      ctx.stroke();
      ctx.beginPath();
      ctx.arc(p2.x, p2.y, this.brush, 0, Math.PI * 2);
      ctx.fill();
      ctx.globalCompositeOperation = 'source-over';
    }
    if (this.tool === 'eraser') this.refreshSelection();
    else this.selected = true;
    this.render();
    this.onChange('selection');
  }

  _bind() {
    this.canvas.addEventListener('pointerdown', event => {
      if (!this.image.naturalWidth) return;
      const pan = event.button === 1 || this.spaceDown || event.shiftKey;
      this.canvas.setPointerCapture(event.pointerId);
      this.drag = { start: this.toImage(event.clientX, event.clientY), pan,
                    screenX: event.clientX, screenY: event.clientY };
      if (pan) return;
      this.beginStroke();
      const point = this.drag.start;
      if (this.tool === 'pin') {
        this.captureWhole();  // pin clears the previous selection
        const radius = Math.max(6, this.brush);
        this.mctx.clearRect(0, 0, this.mask.width, this.mask.height);
        this.mctx.fillStyle = '#fff';
        this.mctx.beginPath();
        this.mctx.arc(point.x, point.y, radius, 0, Math.PI * 2);
        this.mctx.fill();
        this.selected = true;
        this.commitStroke();
        this.drag = null;
        this.render();
        this.onChange('selection');
      } else if (this.tool === 'lasso') {
        this.points = [point];
      } else {
        this.paint(point, point);
      }
    });

    this.canvas.addEventListener('pointermove', event => {
      if (!this.drag) return;
      if (this.drag.pan) {
        this.view.x += event.clientX - this.drag.screenX;
        this.view.y += event.clientY - this.drag.screenY;
        this.drag.screenX = event.clientX;
        this.drag.screenY = event.clientY;
        this.render();
        return;
      }
      const point = this.toImage(event.clientX, event.clientY);
      if (this.tool === 'lasso') {
        this.points.push(point);
        this.captureWhole();
        this.mctx.clearRect(0, 0, this.mask.width, this.mask.height);
        this.mctx.fillStyle = '#fff';
        this.mctx.beginPath();
        this.mctx.moveTo(this.points[0].x, this.points[0].y);
        for (const p of this.points) this.mctx.lineTo(p.x, p.y);
        this.mctx.closePath();
        this.mctx.fill();
        this.selected = true;
        this.render();
      } else {
        this.paint(this.drag.start, point);
      }
    });

    const finish = () => {
      if (this.tool === 'lasso' && this.points.length > 2) this.refreshSelection();
      this.commitStroke();
      this.drag = null;
      this.points = [];
    };
    this.canvas.addEventListener('pointerup', finish);
    this.canvas.addEventListener('pointercancel', finish);
    this.canvas.addEventListener('wheel', event => {
      if (!this.image.naturalWidth) return;
      event.preventDefault();
      this.zoomAt(event.deltaY < 0 ? 1.12 : 1 / 1.12, event.clientX, event.clientY);
    }, { passive: false });
  }

  render() {
    const w = this.stage.clientWidth, h = this.stage.clientHeight;
    if (!w || !h) return;
    if (this.canvas.width !== w || this.canvas.height !== h) {
      this.canvas.width = w;
      this.canvas.height = h;
      this.canvas.style.width = `${w}px`;
      this.canvas.style.height = `${h}px`;
    }
    const ctx = this.ctx;
    ctx.setTransform(1, 0, 0, 1, 0, 0);
    ctx.clearRect(0, 0, w, h);
    if (!this.image.naturalWidth) return;
    ctx.save();
    ctx.translate(this.view.x, this.view.y);
    ctx.scale(this.view.zoom, this.view.zoom);
    ctx.drawImage(this.image, 0, 0);
    ctx.globalAlpha = 0.32;
    ctx.drawImage(this.mask, 0, 0);
    ctx.globalAlpha = 1;
    ctx.lineWidth = 1.5 / this.view.zoom;
    ctx.strokeStyle = '#ffd166';
    for (const overlay of this.overlays) {
      const [x0, y0, x1, y1] = overlay.bbox;
      ctx.strokeRect(x0 * this.image.naturalWidth, y0 * this.image.naturalHeight,
                     (x1 - x0) * this.image.naturalWidth, (y1 - y0) * this.image.naturalHeight);
    }
    ctx.restore();
  }
}
