// three.js scene. Z up, inches, G54 frame: X0 Y0 front-left of stock, Z0 stock top.
// Renders on demand only.

import * as THREE from "three";
import { OrbitControls } from "three/addons/controls/OrbitControls.js";

const VIEWS = {
  top: [0, -0.0001, 1],
  front: [0, -1, 0],
  right: [1, 0, 0],
  iso: [0.8, -1.2, 0.9],
};

const PATH_CLASS = { rapid: "rapid", feed: "feed", plunge: "plunge", drill: "plunge" };
const CHROME_PX = 130; // toolbar above and scrub bar below the model

export class Viewer {
  constructor(host) {
    this.host = host;
    this.ok = false;
    this.visible = { part: true, edges: true, stock: true, envelope: true, table: true, rapid: true, feed: true, plunge: true };
    this.toolFilter = null;
    this.onProgress = () => {};
    this.path = null;
    this.sceneInput = null;
    this.highlightIds = [];
    try {
      this.renderer = new THREE.WebGLRenderer({ antialias: true });
    } catch {
      return;
    }
    this.ok = true;
    this.renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
    host.append(this.renderer.domElement);
    this.renderer.domElement.setAttribute("aria-label", "Part and toolpath. Drag to rotate, right-drag to pan, scroll to zoom.");

    this.scene = new THREE.Scene();
    this.camera = new THREE.OrthographicCamera(-1, 1, 1, -1, 0.01, 500);
    this.camera.up.set(0, 0, 1);
    this.camera.position.set(8, -12, 9);
    this.controls = new OrbitControls(this.camera, this.renderer.domElement);
    this.controls.addEventListener("change", () => this.requestRender());

    this.scene.add(new THREE.AmbientLight(0xffffff, 1.5));
    this.sun = new THREE.DirectionalLight(0xffffff, 1.6);
    this.scene.add(this.sun, this.sun.target);

    this.sceneGroup = new THREE.Group();
    this.highlightGroup = new THREE.Group();
    this.pathGroup = new THREE.Group();
    this.cutterGroup = new THREE.Group();
    this.scene.add(this.sceneGroup, this.highlightGroup, this.pathGroup, this.cutterGroup);

    this.bounds = new THREE.Box3(new THREE.Vector3(0, 0, -1), new THREE.Vector3(4, 4, 0));
    this.halfHeight = 4;
    this.viewName = "iso";
    new ResizeObserver(() => this.resize()).observe(host);
    this.readColors();
    document.addEventListener("haascam:theme", () => this.retheme());
  }

  readColors() {
    const css = getComputedStyle(document.documentElement);
    const get = (name) => new THREE.Color(css.getPropertyValue(name).trim() || "#888888");
    this.colors = {};
    for (const k of ["bg", "part", "edge", "stock", "envelope", "table", "board", "rapid", "feed", "plunge", "hl", "cutter", "axis"]) {
      this.colors[k] = get(`--v-${k}`);
    }
    this.scene.background = this.colors.bg;
  }

  retheme() {
    this.readColors();
    if (this.sceneInput) this.buildScene();
    if (this.path) {
      const { segments, toolOf, position, engaged } = this.path;
      this.setToolpath(segments, toolOf);
      if (engaged) this.setDistance(position);
    }
    this.highlight(this.highlightIds);
    this.requestRender();
  }

  requestRender() {
    if (!this.ok || this.pending) return;
    this.pending = true;
    requestAnimationFrame(() => {
      this.pending = false;
      this.sun.position.copy(this.camera.position).add(new THREE.Vector3(2, -1, 4));
      this.sun.target.position.copy(this.controls.target);
      this.renderer.render(this.scene, this.camera);
    });
  }

  resize() {
    const w = this.host.clientWidth;
    const hgt = this.host.clientHeight;
    if (!w || !hgt) return;
    const first = !this.sized;
    this.sized = true;
    this.renderer.setSize(w, hgt);
    if (first || this.fitPending) this.view(this.viewName);
    else this.frustum();
  }

  frustum() {
    const aspect = (this.host.clientWidth || 1) / (this.host.clientHeight || 1);
    const c = this.camera;
    c.top = this.halfHeight;
    c.bottom = -this.halfHeight;
    c.left = -this.halfHeight * aspect;
    c.right = this.halfHeight * aspect;
    c.updateProjectionMatrix();
    this.requestRender();
  }

  /** Point the camera from a named direction and fit the stock and part. */
  view(name) {
    if (!this.ok) return;
    this.viewName = name;
    this.fitPending = !this.host.clientWidth;
    this.aim(new THREE.Vector3(...(VIEWS[name] || VIEWS.iso)).normalize());
  }

  fit() {
    if (!this.ok) return;
    this.aim(this.camera.position.clone().sub(this.controls.target).normalize());
  }

  aim(dir) {
    const center = this.bounds.getCenter(new THREE.Vector3());
    this.controls.target.copy(center);
    this.camera.position.copy(center).addScaledVector(dir, 60);
    this.camera.zoom = 1;
    this.camera.lookAt(center);
    this.camera.updateMatrixWorld();
    const inverse = this.camera.matrixWorldInverse;
    let halfW = 0.1;
    let halfH = 0.1;
    const { min, max } = this.bounds;
    for (let i = 0; i < 8; i++) {
      const p = new THREE.Vector3(i & 1 ? max.x : min.x, i & 2 ? max.y : min.y, i & 4 ? max.z : min.z).applyMatrix4(inverse);
      halfW = Math.max(halfW, Math.abs(p.x));
      halfH = Math.max(halfH, Math.abs(p.y));
    }
    const aspect = (this.host.clientWidth || 1) / (this.host.clientHeight || 1);
    const usable = Math.max(0.5, 1 - CHROME_PX / (this.host.clientHeight || 600));
    this.halfHeight = Math.max(halfH / usable, halfW / aspect) * 1.06;
    this.frustum();
    this.controls.update();
    this.requestRender();
  }

  // ---------------- part, stock, machine ----------------

  setScene(mesh, part, settings, limits) {
    if (!this.ok) return;
    const before = this.shownStock;
    this.shownStock = part.stock.join();
    this.sceneInput = { mesh, part, settings, limits };
    this.buildScene();
    this.highlight(this.highlightIds);
    // refit for a new part or new stock, otherwise keep the user's camera
    if (before !== this.shownStock) this.view(before ? this.viewName : "iso");
    this.requestRender();
  }

  buildScene() {
    dispose(this.sceneGroup);
    const { mesh, part, settings, limits } = this.sceneInput;
    const c = this.colors;
    this.layers = {};
    const layer = (name) => {
      const g = new THREE.Group();
      g.visible = this.visible[name];
      this.sceneGroup.add(g);
      this.layers[name] = g;
      return g;
    };

    const geo = new THREE.BufferGeometry();
    geo.setAttribute("position", new THREE.Float32BufferAttribute(mesh.positions, 3));
    geo.setAttribute("normal", new THREE.Float32BufferAttribute(mesh.normals, 3));
    layer("part").add(new THREE.Mesh(geo, new THREE.MeshLambertMaterial({
      color: c.part, side: THREE.DoubleSide, polygonOffset: true, polygonOffsetFactor: 1, polygonOffsetUnits: 1,
    })));

    const edgePoints = [];
    for (const line of mesh.edges || []) {
      for (let i = 0; i + 5 < line.length; i += 3) edgePoints.push(line[i], line[i + 1], line[i + 2], line[i + 3], line[i + 4], line[i + 5]);
    }
    layer("edges").add(lines(edgePoints, new THREE.LineBasicMaterial({ color: c.edge })));

    const [sx, sy, sz] = part.stock;
    const stockGeo = new THREE.BoxGeometry(sx, sy, sz);
    stockGeo.translate(sx / 2, sy / 2, -sz / 2);
    const stock = layer("stock");
    stock.add(new THREE.Mesh(stockGeo, new THREE.MeshBasicMaterial({ color: c.stock, transparent: true, opacity: 0.08, depthWrite: false })));
    stock.add(new THREE.LineSegments(new THREE.EdgesGeometry(stockGeo), new THREE.LineBasicMaterial({ color: c.stock, transparent: true, opacity: 0.8 })));

    const fixture = settings?.fixture_height ?? 0.5;
    const board = settings?.spoilboard_thickness ?? 0.25;
    const tableZ = -sz - fixture;
    const table = layer("table");
    const fixtureMaterial = new THREE.MeshLambertMaterial({ color: c.board, transparent: true, opacity: 0.35, depthWrite: false });
    const fixtureEdge = new THREE.LineBasicMaterial({ color: c.table });
    const addFixture = (geo) => {
      table.add(new THREE.Mesh(geo, fixtureMaterial));
      table.add(new THREE.LineSegments(new THREE.EdgesGeometry(geo), fixtureEdge));
    };
    if (settings?.workholding === "vise") {
      // Vise: two jaws on the front and back (Y) faces of the stock, tops at
      // -stock z + grip depth, a bed between them under the stock, all down to the table.
      const grip = settings.grip_depth ?? 0.2;
      const jawTop = -sz + grip;
      const jawThickness = 0.5;
      const jawLength = Math.max(sx, 1.5);
      const x0 = sx / 2 - jawLength / 2;
      const jawBottom = tableZ;
      const jawHeight = Math.max(0.02, jawTop - jawBottom);
      for (const y of [-jawThickness, sy]) {
        const jaw = new THREE.BoxGeometry(jawLength, jawThickness, jawHeight);
        jaw.translate(x0 + jawLength / 2, y + jawThickness / 2, jawBottom + jawHeight / 2);
        addFixture(jaw);
      }
      const bedHeight = Math.max(0.01, -sz - tableZ);
      const bed = new THREE.BoxGeometry(jawLength, sy, bedHeight);
      bed.translate(x0 + jawLength / 2, sy / 2, tableZ + bedHeight / 2);
      addFixture(bed);
    } else {
      const boardGeo = new THREE.BoxGeometry(sx + 0.8, sy + 0.8, board);
      boardGeo.translate(sx / 2, sy / 2, -sz - board / 2 - 0.001);
      addFixture(boardGeo);
    }

    const tx = limits?.x ?? 6;
    const ty = limits?.y ?? 10;
    const tz = limits?.z ?? 3;
    const x0 = sx / 2 - tx / 2;
    const y0 = sy / 2 - ty / 2;
    const grid = [];
    for (let i = 0; i <= Math.ceil(tx); i++) {
      const x = x0 + Math.min(i, tx);
      grid.push(x, y0, tableZ, x, y0 + ty, tableZ);
    }
    for (let j = 0; j <= Math.ceil(ty); j++) {
      const y = y0 + Math.min(j, ty);
      grid.push(x0, y, tableZ, x0 + tx, y, tableZ);
    }
    table.add(lines(grid, new THREE.LineBasicMaterial({ color: c.table, transparent: true, opacity: 0.45 })));

    const envGeo = new THREE.BoxGeometry(tx, ty, tz);
    envGeo.translate(sx / 2, sy / 2, tableZ + tz / 2);
    const envLines = new THREE.LineSegments(new THREE.EdgesGeometry(envGeo), new THREE.LineDashedMaterial({ color: c.envelope, dashSize: 0.18, gapSize: 0.1 }));
    envGeo.dispose();
    envLines.computeLineDistances();
    layer("envelope").add(envLines);

    // G54 origin
    const axis = new THREE.LineBasicMaterial({ color: c.axis, depthTest: false });
    this.sceneGroup.add(lines([0, 0, 0, 0.45, 0, 0, 0, 0, 0, 0, 0.45, 0, 0, 0, 0, 0, 0, 0.45], axis));
    for (const [text, x, y, z] of [["X", 0.58, 0, 0], ["Y", 0, 0.58, 0], ["Z", 0, 0, 0.58], ["G54", -0.22, -0.22, 0.05]]) {
      this.sceneGroup.add(label(text, c.axis, x, y, z));
    }

    this.bounds = new THREE.Box3(new THREE.Vector3(0, 0, -sz), new THREE.Vector3(sx, sy, 0.1));
    geo.computeBoundingBox();
    if (geo.boundingBox && !geo.boundingBox.isEmpty()) this.bounds.union(geo.boundingBox);
    // room for the G54 labels and the moves just outside the stock
    this.bounds.expandByVector(new THREE.Vector3(0.35, 0.35, 0));
    this.bounds.max.z = Math.max(this.bounds.max.z, settings?.clearance_z ?? 0.25);
  }

  clearScene() {
    this.sceneInput = null;
    this.layers = null;
    if (!this.ok) return;
    dispose(this.sceneGroup);
    dispose(this.highlightGroup);
    this.requestRender();
  }

  /** Highlight CAD faces by index into mesh.face_ranges. */
  highlight(faceIds) {
    this.highlightIds = faceIds || [];
    if (!this.ok) return;
    dispose(this.highlightGroup);
    const mesh = this.sceneInput?.mesh;
    if (mesh && this.highlightIds.length) {
      const pos = [];
      for (const id of this.highlightIds) {
        const range = mesh.face_ranges[id];
        if (!range) continue;
        for (let i = range[0] * 9; i < (range[0] + range[1]) * 9; i++) pos.push(mesh.positions[i]);
      }
      if (pos.length) {
        const geo = new THREE.BufferGeometry();
        geo.setAttribute("position", new THREE.Float32BufferAttribute(pos, 3));
        const solid = new THREE.MeshBasicMaterial({ color: this.colors.hl, side: THREE.DoubleSide, polygonOffset: true, polygonOffsetFactor: -2, polygonOffsetUnits: -2 });
        // a faint second pass so faces hidden inside the part (blind holes, floors) still show
        const through = new THREE.MeshBasicMaterial({ color: this.colors.hl, side: THREE.DoubleSide, transparent: true, opacity: 0.3, depthTest: false, depthWrite: false });
        this.highlightGroup.add(new THREE.Mesh(geo, solid), new THREE.Mesh(geo.clone(), through));
      }
    }
    this.requestRender();
  }

  // ---------------- toolpath ----------------

  /** segments: validator segments of the combined program. toolOf: T number -> Tool or null. */
  setToolpath(segments, toolOf) {
    if (!this.ok) return;
    dispose(this.pathGroup);
    dispose(this.cutterGroup);
    let pieces = 0;
    for (const s of segments) pieces += Math.max(0, s.points.length / 3 - 1);
    if (!pieces) {
      this.path = null;
      this.requestRender();
      return;
    }
    const xyz = new Float32Array(pieces * 6);
    const cum = new Float64Array(pieces);
    const owner = new Int32Array(pieces);
    const buckets = new Map();
    let k = 0;
    let total = 0;
    segments.forEach((seg, si) => {
      const p = seg.points;
      const cls = PATH_CLASS[seg.kind] || "feed";
      const key = `${seg.tool}|${cls}`;
      let bucket = buckets.get(key);
      if (!bucket) buckets.set(key, (bucket = { tool: seg.tool, cls, ids: [] }));
      for (let i = 0; i + 5 < p.length; i += 3, k++) {
        for (let j = 0; j < 6; j++) xyz[k * 6 + j] = p[i + j];
        total += Math.hypot(p[i + 3] - p[i], p[i + 4] - p[i + 1], p[i + 5] - p[i + 2]);
        cum[k] = total;
        owner[k] = si;
        bucket.ids.push(k);
      }
    });

    for (const bucket of buckets.values()) {
      const pos = new Float32Array(bucket.ids.length * 6);
      bucket.ids.forEach((id, i) => pos.set(xyz.subarray(id * 6, id * 6 + 6), i * 6));
      const geo = new THREE.BufferGeometry();
      geo.setAttribute("position", new THREE.BufferAttribute(pos, 3));
      const obj = new THREE.LineSegments(geo, this.pathMaterial(bucket.cls));
      if (bucket.cls === "rapid") obj.computeLineDistances();
      obj.frustumCulled = false;
      bucket.object = obj;
      this.pathGroup.add(obj);
    }

    const partialGeo = new THREE.BufferGeometry();
    partialGeo.setAttribute("position", new THREE.BufferAttribute(new Float32Array(6), 3));
    const partial = new THREE.LineSegments(partialGeo, new THREE.LineBasicMaterial({ color: this.colors.feed }));
    partial.frustumCulled = false;
    partial.visible = false;
    this.pathGroup.add(partial);

    this.path = { segments, toolOf, buckets: [...buckets.values()], partial, xyz, cum, owner, total, position: total, engaged: false, cutterTool: null };
    this.applyVisibility();
    this.requestRender();
  }

  clearToolpath() {
    this.path = null;
    if (!this.ok) return;
    dispose(this.pathGroup);
    dispose(this.cutterGroup);
    this.requestRender();
  }

  pathMaterial(cls) {
    if (cls === "rapid") return new THREE.LineDashedMaterial({ color: this.colors.rapid, dashSize: 0.07, gapSize: 0.045 });
    return new THREE.LineBasicMaterial({ color: this.colors[cls] });
  }

  /** Move the tool to a distance along the whole path and draw only what has been travelled. */
  setDistance(distance) {
    const path = this.path;
    if (!this.ok || !path) return;
    const s = Math.max(0, Math.min(distance, path.total));
    path.position = s;
    path.engaged = s < path.total;
    this.place(lowerBound(path.cum, s), s);
  }

  place(k, s) {
    const path = this.path;
    k = Math.min(k, path.cum.length - 1);
    const before = k ? path.cum[k - 1] : 0;
    const len = path.cum[k] - before;
    const f = len > 0 ? Math.max(0, Math.min(1, (s - before) / len)) : 1;
    const a = path.xyz.subarray(k * 6, k * 6 + 3);
    const b = path.xyz.subarray(k * 6 + 3, k * 6 + 6);
    const at = [0, 1, 2].map((i) => a[i] + (b[i] - a[i]) * f);
    const seg = path.segments[path.owner[k]];

    for (const bucket of path.buckets) {
      // whole pieces already travelled; the one in progress is drawn by `partial`
      const n = path.engaged ? lowerBound(bucket.ids, k) : bucket.ids.length;
      bucket.object.geometry.setDrawRange(0, n * 2);
    }
    const partial = path.partial;
    const attr = partial.geometry.getAttribute("position");
    attr.array.set([a[0], a[1], a[2], at[0], at[1], at[2]]);
    attr.needsUpdate = true;
    const cls = PATH_CLASS[seg.kind] || "feed";
    partial.material.color.copy(this.colors[cls]);
    Object.assign(partial.userData, { wanted: path.engaged, tool: seg.tool, cls });

    this.drawCutter(seg.tool, at);
    this.applyVisibility();
    this.onProgress({ distance: s, total: path.total, at, tool: seg.tool, line: seg.line, kind: seg.kind, engaged: path.engaged });
    this.requestRender();
  }

  /** Put the tool where the given line of the combined program leaves it. */
  showLine(line) {
    const path = this.path;
    if (!this.ok || !path) return false;
    const segs = path.segments;
    let lo = 0;
    let hi = segs.length;
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      if (segs[mid].line <= line) lo = mid + 1;
      else hi = mid;
    }
    const si = Math.max(0, lo - 1);
    // last piece belonging to that segment (or an earlier one if it has a single point)
    const k = Math.max(0, lowerBound(path.owner, si + 1) - 1);
    path.position = path.cum[k];
    path.engaged = true;
    this.place(k, path.cum[k]);
    return true;
  }

  drawCutter(number, at) {
    const path = this.path;
    if (path.cutterTool !== number) {
      dispose(this.cutterGroup);
      path.cutterTool = number;
      this.cutterGroup.add(...cutterMeshes(path.toolOf(number), this.colors));
    }
    this.cutterGroup.position.set(at[0], at[1], at[2]);
  }

  setVisible(name, on) {
    this.visible[name] = on;
    if (!this.ok) return;
    if (this.layers?.[name]) this.layers[name].visible = on;
    this.applyVisibility();
    this.requestRender();
  }

  setToolFilter(number) {
    this.toolFilter = number;
    this.applyVisibility();
    this.requestRender();
  }

  applyVisibility() {
    const path = this.path;
    if (!path) return;
    const shown = (tool, cls) => this.visible[cls] && (this.toolFilter === null || tool === this.toolFilter);
    for (const b of path.buckets) b.object.visible = shown(b.tool, b.cls);
    const p = path.partial;
    p.visible = !!p.userData.wanted && shown(p.userData.tool, p.userData.cls);
    this.cutterGroup.visible = path.engaged && (this.toolFilter === null || path.cutterTool === this.toolFilter);
  }

  /** Drop everything that belongs to the current job. */
  clear() {
    this.toolFilter = null;
    this.highlightIds = [];
    this.shownStock = null;
    this.clearToolpath();
    this.clearScene();
  }
}

function lines(points, material) {
  const geo = new THREE.BufferGeometry();
  geo.setAttribute("position", new THREE.Float32BufferAttribute(points, 3));
  return new THREE.LineSegments(geo, material);
}

function label(text, color, x, y, z) {
  const canvas = document.createElement("canvas");
  canvas.width = 128;
  canvas.height = 64;
  const g = canvas.getContext("2d");
  g.font = "600 40px ui-monospace, Menlo, monospace";
  g.textAlign = "center";
  g.textBaseline = "middle";
  g.fillStyle = `#${color.getHexString()}`;
  g.fillText(text, 64, 32);
  const sprite = new THREE.Sprite(new THREE.SpriteMaterial({ map: new THREE.CanvasTexture(canvas), depthTest: false }));
  sprite.scale.set(0.4, 0.2, 1);
  sprite.position.set(x, y, z);
  return sprite;
}

/** Simple cutter: tip at the origin, +Z up the tool, ER11 nut above the stickout. */
function cutterMeshes(tool, colors) {
  const r = (tool?.diameter || 0.125) / 2;
  const flute = tool?.flute_length || 0.5;
  const stick = Math.max(tool?.stickout || 0.8, flute);
  const shankR = (tool?.shank_diameter || tool?.diameter || 0.125) / 2;
  const material = (color, opacity) => new THREE.MeshLambertMaterial({ color, transparent: true, opacity, depthWrite: false });
  const cylinder = (top, bottom, height, base, mat) => {
    const geo = new THREE.CylinderGeometry(top, bottom, height, 24);
    geo.rotateX(Math.PI / 2);
    geo.translate(0, 0, base + height / 2);
    return new THREE.Mesh(geo, mat);
  };
  const out = [];
  let tipHeight = 0;
  if (tool?.kind === "ball") {
    const geo = new THREE.SphereGeometry(r, 24, 12, 0, Math.PI * 2, Math.PI / 2, Math.PI / 2);
    geo.rotateX(Math.PI / 2);
    geo.translate(0, 0, r);
    out.push(new THREE.Mesh(geo, material(colors.cutter, 0.85)));
    tipHeight = r;
  } else if (["drill", "spot", "chamfer"].includes(tool?.kind)) {
    const flat = Math.min(r, (tool.tip_diameter || 0) / 2);
    const half = THREE.MathUtils.degToRad((tool.tip_angle || 118) / 2);
    tipHeight = Math.max(0.001, (r - flat) / Math.tan(half));
    out.push(cylinder(r, flat, tipHeight, 0, material(colors.cutter, 0.85)));
  }
  out.push(cylinder(r, r, Math.max(0.01, flute - tipHeight), tipHeight, material(colors.cutter, 0.7)));
  if (stick > flute) out.push(cylinder(shankR, shankR, stick - flute, flute, material(colors.cutter, 0.45)));
  out.push(cylinder(0.374, 0.374, 0.45, stick, material(colors.envelope, 0.35)));
  return out;
}

function lowerBound(arr, value) {
  let lo = 0;
  let hi = arr.length;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    if (arr[mid] < value) lo = mid + 1;
    else hi = mid;
  }
  return lo;
}

function dispose(group) {
  group.traverse((obj) => {
    if (obj === group) return;
    // sprites share one geometry inside three.js; leave it alone
    if (!obj.isSprite) obj.geometry?.dispose();
    const materials = Array.isArray(obj.material) ? obj.material : obj.material ? [obj.material] : [];
    for (const m of materials) {
      m.map?.dispose();
      m.dispose();
    }
  });
  group.clear();
}
