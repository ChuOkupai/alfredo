/**
 * Interactive Canvas Circles & Multi-Circle Relationship Graph for Alfredo Studio.
 * Features planar-oriented crossing-minimized layout, component packing,
 * radial/hierarchical/circle-cluster modes, obstacle-avoiding Bezier edges,
 * shape-encoded entity types, neighborhood focus, and zoom-to-cursor.
 */

// Fallback circle for items stored without one (the server sends the configured default).
const DEFAULT_CIRCLE = "personal";

// Labels are drawn in screen pixels so they stay readable at any zoom level.
const LABEL_FONT = "600 12px Inter, -apple-system, sans-serif";
const LABEL_FONT_ACTIVE = "700 12px Inter, -apple-system, sans-serif";
const LABEL_H = 18;
const LABEL_PAD_X = 5;
const LABEL_GAP = 3;
const HULL_LABEL_FONT = "600 12px JetBrains Mono, SF Mono, monospace";
const HULL_LABEL_H = 22;

const KNOWN_CIRCLE_COLORS = {
  pro: "#38bdf8",
  friends: "#f472b6",
  family: "#fb923c",
  personal: "#a78bfa",
  perso: "#a78bfa", // legacy name of `personal`
  contacts: "#2dd4bf",
  finance: "#34d399",
  health: "#f43f5e",
  journal: "#fbbf24",
  hobbies: "#c084fc",
  identity: "#60a5fa",
};

// Palette for custom circles: the color is picked from a hash of the name, so a circle
// keeps the same color across sessions and pages.
const HASHED_CIRCLE_PALETTE = [
  "#e879f9", "#22d3ee", "#a3e635", "#facc15", "#fb7185", "#818cf8",
  "#4ade80", "#f97316", "#14b8a6", "#eab308", "#ec4899", "#0ea5e9",
];

export function circleColor(name) {
  if (typeof name !== "string" || !name) return undefined;
  if (Object.prototype.hasOwnProperty.call(KNOWN_CIRCLE_COLORS, name)) return KNOWN_CIRCLE_COLORS[name];
  let h = 2166136261;
  for (let i = 0; i < name.length; i++) {
    h ^= name.charCodeAt(i);
    h = Math.imul(h, 16777619);
  }
  return HASHED_CIRCLE_PALETTE[(h >>> 0) % HASHED_CIRCLE_PALETTE.length];
}

// `CIRCLE_COLORS[name]` works for any circle: known ones keep their color, others are hashed.
export const CIRCLE_COLORS = new Proxy(KNOWN_CIRCLE_COLORS, {
  get(target, key) {
    if (typeof key !== "string") return target[key];
    return circleColor(key);
  },
});

export const TYPE_COLORS = {
  person: "#fb7185",
  project: "#38bdf8",
  org: "#a78bfa",
  place: "#34d399",
  activity: "#fbbf24",
  skill: "#2dd4bf",
  life_event: "#f97316",
};

export const TYPE_SHAPES = {
  person: "circle",
  project: "square",
  org: "hexagon",
  place: "diamond",
  activity: "octagon",
  skill: "triangle",
  life_event: "badge",
};

// ---------------------------------------------------------------------------
// Geometry helpers (segment intersection, point-to-segment distance, Bezier)
// ---------------------------------------------------------------------------

function ccw(ax, ay, bx, by, cx, cy) {
  return (cy - ay) * (bx - ax) - (by - ay) * (cx - ax);
}

function segmentsIntersect(ax, ay, bx, by, cx, cy, dx, dy) {
  const d1 = ccw(ax, ay, bx, by, cx, cy);
  const d2 = ccw(ax, ay, bx, by, dx, dy);
  const d3 = ccw(cx, cy, dx, dy, ax, ay);
  const d4 = ccw(cx, cy, dx, dy, bx, by);
  return ((d1 > 0 && d2 < 0) || (d1 < 0 && d2 > 0)) && ((d3 > 0 && d4 < 0) || (d3 < 0 && d4 > 0));
}

function closestPointOnSegment(px, py, ax, ay, bx, by) {
  const dx = bx - ax;
  const dy = by - ay;
  const len2 = dx * dx + dy * dy;
  if (len2 < 1e-6) return { x: ax, y: ay, t: 0 };
  const t = Math.max(0, Math.min(1, ((px - ax) * dx + (py - ay) * dy) / len2));
  return { x: ax + t * dx, y: ay + t * dy, t };
}

function quadPoint(ax, ay, cx, cy, bx, by, t) {
  const mt = 1 - t;
  return {
    x: mt * mt * ax + 2 * mt * t * cx + t * t * bx,
    y: mt * mt * ay + 2 * mt * t * cy + t * t * by,
  };
}

function quadTangent(ax, ay, cx, cy, bx, by, t) {
  const mt = 1 - t;
  return {
    x: 2 * mt * (cx - ax) + 2 * t * (bx - cx),
    y: 2 * mt * (cy - ay) + 2 * t * (by - cy),
  };
}

function distToQuadCurve(px, py, ax, ay, cx, cy, bx, by) {
  let best = Infinity;
  for (let i = 0; i <= 12; i++) {
    const p = quadPoint(ax, ay, cx, cy, bx, by, i / 12);
    const d = Math.hypot(px - p.x, py - p.y);
    if (d < best) best = d;
  }
  return best;
}

function countPairCrossings(edgePairs, byId) {
  let crossings = 0;
  for (let i = 0; i < edgePairs.length; i++) {
    const e1 = edgePairs[i];
    const a = byId.get(e1.u);
    const b = byId.get(e1.v);
    if (!a || !b) continue;
    for (let j = i + 1; j < edgePairs.length; j++) {
      const e2 = edgePairs[j];
      if (e1.u === e2.u || e1.u === e2.v || e1.v === e2.u || e1.v === e2.v) continue;
      const c = byId.get(e2.u);
      const d = byId.get(e2.v);
      if (!c || !d) continue;
      if (segmentsIntersect(a.x, a.y, b.x, b.y, c.x, c.y, d.x, d.y)) {
        crossings++;
      }
    }
  }
  return crossings;
}

function totalEdgeLength(edgePairs, byId) {
  let sum = 0;
  for (const e of edgePairs) {
    const a = byId.get(e.u);
    const b = byId.get(e.v);
    if (a && b) sum += Math.hypot(b.x - a.x, b.y - a.y);
  }
  return sum;
}

// ---------------------------------------------------------------------------
// Shape drawing helpers
// ---------------------------------------------------------------------------

function traceNodeShape(ctx, shape, x, y, r) {
  ctx.beginPath();
  if (shape === "square") {
    const s = r * 0.92;
    const rad = Math.max(3, r * 0.28);
    ctx.roundRect(x - s, y - s, s * 2, s * 2, rad);
  } else if (shape === "diamond") {
    const s = r * 1.16;
    ctx.moveTo(x, y - s);
    ctx.lineTo(x + s, y);
    ctx.lineTo(x, y + s);
    ctx.lineTo(x - s, y);
    ctx.closePath();
  } else if (shape === "hexagon") {
    const s = r * 1.08;
    for (let i = 0; i < 6; i++) {
      const a = (Math.PI / 3) * i - Math.PI / 6;
      const px = x + Math.cos(a) * s;
      const py = y + Math.sin(a) * s;
      if (i === 0) ctx.moveTo(px, py);
      else ctx.lineTo(px, py);
    }
    ctx.closePath();
  } else if (shape === "octagon") {
    const s = r * 1.05;
    for (let i = 0; i < 8; i++) {
      const a = (Math.PI / 4) * i + Math.PI / 8;
      const px = x + Math.cos(a) * s;
      const py = y + Math.sin(a) * s;
      if (i === 0) ctx.moveTo(px, py);
      else ctx.lineTo(px, py);
    }
    ctx.closePath();
  } else if (shape === "triangle") {
    const s = r * 1.18;
    for (let i = 0; i < 3; i++) {
      const a = (Math.PI * 2 * i) / 3 - Math.PI / 2;
      const px = x + Math.cos(a) * s;
      const py = y + Math.sin(a) * s;
      if (i === 0) ctx.moveTo(px, py);
      else ctx.lineTo(px, py);
    }
    ctx.closePath();
  } else if (shape === "badge") {
    const outer = r * 1.15;
    const inner = r * 0.72;
    for (let i = 0; i < 10; i++) {
      const rad = i % 2 === 0 ? outer : inner;
      const a = (Math.PI * i) / 5 - Math.PI / 2;
      const px = x + Math.cos(a) * rad;
      const py = y + Math.sin(a) * rad;
      if (i === 0) ctx.moveTo(px, py);
      else ctx.lineTo(px, py);
    }
    ctx.closePath();
  } else {
    ctx.arc(x, y, r, 0, Math.PI * 2);
  }
}

// ---------------------------------------------------------------------------
// EntityGraph
// ---------------------------------------------------------------------------

export class EntityGraph {
  constructor(canvas, { onSelect, onSelectEdge, onMetrics } = {}) {
    this.canvas = canvas;
    this.ctx = canvas.getContext("2d");
    this.onSelect = onSelect || null;
    this.onSelectEdge = onSelectEdge || null;
    this.onMetrics = onMetrics || null;

    this.nodes = [];
    this.edges = [];
    this.uniqueEdgePairs = [];
    this.byId = new Map();
    this.adj = new Map();

    this.layoutMode = "planar"; // planar | radial | hierarchical | circles
    this.edgeLabelMode = "smart"; // smart | always | hidden
    this.showIsolated = true;

    this.transform = { x: 0, y: 0, scale: 1 };
    this.dragNode = null;
    this.hoverNode = null;
    this.hoverEdge = null;
    this.selectedNode = null;
    this.selectedEdge = null;
    this.searchMatchIds = null; // null = no search filter, Set = highlighted ids
    this.isPan = false;
    this.panStart = { x: 0, y: 0 };
    this.destroyed = false;

    this.clusterHulls = [];
    this.radialGuides = null;
    this.isolatedDividerY = null;
    this.metrics = { nodeCount: 0, edgeCount: 0, crossings: 0, componentCount: 0, isolatedCount: 0 };

    this._bind();
    this._resize();
  }

  setData(nodes, edges, { preserveSelection = false } = {}) {
    const prevSelectedId = preserveSelection && this.selectedNode ? this.selectedNode.id : null;

    this.nodes = nodes.map((n) => ({
      ...n,
      circles: n.circles && n.circles.length ? n.circles : [n.circle || DEFAULT_CIRCLE],
      x: 0,
      y: 0,
      vx: 0,
      vy: 0,
      pinned: false,
      degree: 0,
      radius: Math.min(20, 10 + Math.sqrt(n.fact_count || 0) * 2.4),
    }));
    this.byId = new Map(this.nodes.map((n) => [n.id, n]));
    this.adj = new Map(this.nodes.map((n) => [n.id, new Set()]));

    // Filter out dangling edges and compute parallel edge indices
    const pairGroups = new Map();
    this.edges = [];
    for (const raw of edges) {
      if (!this.byId.has(raw.from_entity_id) || !this.byId.has(raw.to_entity_id)) continue;
      if (raw.from_entity_id === raw.to_entity_id) continue;
      const u = raw.from_entity_id;
      const v = raw.to_entity_id;
      const key = u < v ? `${u}::${v}` : `${v}::${u}`;
      const e = {
        ...raw,
        circles: raw.circles && raw.circles.length ? raw.circles : [raw.circle || DEFAULT_CIRCLE],
        _pairKey: key,
        _cp: { x: 0, y: 0 },
      };
      this.edges.push(e);
      if (!pairGroups.has(key)) pairGroups.set(key, []);
      pairGroups.get(key).push(e);
      this.adj.get(u).add(v);
      this.adj.get(v).add(u);
    }

    this.uniqueEdgePairs = [];
    for (const [key, list] of pairGroups.entries()) {
      list.forEach((e, idx) => {
        e._parallelIndex = idx;
        e._parallelCount = list.length;
      });
      const [u, v] = key.split("::");
      this.uniqueEdgePairs.push({ u, v });
    }

    for (const n of this.nodes) {
      n.degree = this.adj.get(n.id).size;
      // Slightly boost hub radius so central entities read clearly
      n.radius = Math.min(22, 10 + Math.sqrt(n.fact_count || 0) * 2.1 + Math.min(5, n.degree * 0.7));
    }

    this.selectedNode = prevSelectedId ? this.byId.get(prevSelectedId) || null : null;
    this.selectedEdge = null;

    this.computeLayout();
    this.fitToView();
    this.render();
  }

  setLayoutMode(mode) {
    if (this.layoutMode === mode) return;
    this.layoutMode = mode;
    for (const n of this.nodes) n.pinned = false;
    this.computeLayout();
    this.fitToView();
    this.render();
  }

  setEdgeLabelMode(mode) {
    this.edgeLabelMode = mode;
    this.render();
  }

  setShowIsolated(show) {
    this.showIsolated = show;
    this.computeLayout();
    this.fitToView();
    this.render();
  }

  setSearchQuery(query) {
    const q = (query || "").trim().toLowerCase();
    if (!q) {
      this.searchMatchIds = null;
      this.render();
      return [];
    }
    const matches = this.nodes.filter(
      (n) =>
        (n.name || "").toLowerCase().includes(q) ||
        (n.summary || "").toLowerCase().includes(q) ||
        (n.entity_type || "").toLowerCase().includes(q) ||
        (n.circles || []).some((c) => c.toLowerCase().includes(q))
    );
    this.searchMatchIds = new Set(matches.map((n) => n.id));
    if (matches.length === 1) {
      this.focusNode(matches[0].id, { select: false });
    } else {
      this.render();
    }
    return matches;
  }

  focusNode(nodeId, { select = true, zoom = true } = {}) {
    const n = this.byId.get(nodeId);
    if (!n) return;
    if (select) {
      this.selectedNode = n;
      this.selectedEdge = null;
      if (this.onSelect) this.onSelect(n);
    }
    if (zoom) {
      const targetScale = Math.max(this.transform.scale, 1.15);
      this.transform.scale = Math.min(2.2, targetScale);
      this.transform.x = -n.x * this.transform.scale;
      this.transform.y = -n.y * this.transform.scale;
    }
    this.render();
  }

  relayout() {
    for (const n of this.nodes) n.pinned = false;
    this.computeLayout();
    this.fitToView();
    this.render();
  }

  zoomBy(factor) {
    this.transform.scale = Math.min(4, Math.max(0.2, this.transform.scale * factor));
    this.render();
  }

  /**
   * Fit every visible node, its screen-size label and (By Circle) every cluster hull into the
   * canvas. Labels keep a fixed size in screen pixels, so their world size depends on the
   * scale: iterate a few times until the scale settles. Margins are balanced on both axes,
   * with room reserved for the HUD pill (top) and the zoom buttons (bottom).
   */
  fitToView() {
    const visible = this._visibleNodes();
    if (!visible.length || !this.w || !this.h) {
      this.transform = { x: 0, y: 0, scale: 1 };
      return;
    }
    const pad = { left: 28, right: 28, top: 52, bottom: 52 };
    const availW = Math.max(80, this.w - pad.left - pad.right);
    const availH = Math.max(80, this.h - pad.top - pad.bottom);
    const labelW = new Map(visible.map((n) => [n.id, this._measureLabelWidth(n.name || "", LABEL_FONT) + LABEL_PAD_X * 2]));
    let scale = 1;
    let box = null;
    for (let iter = 0; iter < 4; iter++) {
      let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity;
      for (const n of visible) {
        const halfLabel = labelW.get(n.id) / 2 / scale;
        const ring = n.radius + 6;
        const below = ring + (LABEL_GAP + LABEL_H) / scale;
        minX = Math.min(minX, n.x - Math.max(ring, halfLabel));
        maxX = Math.max(maxX, n.x + Math.max(ring, halfLabel));
        minY = Math.min(minY, n.y - ring);
        maxY = Math.max(maxY, n.y + below);
      }
      if (this.layoutMode === "circles" && this.clusterHulls.length) {
        for (const h of this.clusterHulls) {
          minX = Math.min(minX, h.cx - h.r);
          maxX = Math.max(maxX, h.cx + h.r);
          minY = Math.min(minY, h.cy - h.r - HULL_LABEL_H / scale);
          maxY = Math.max(maxY, h.cy + h.r);
        }
      }
      box = { minX, maxX, minY, maxY };
      const bw = Math.max(60, maxX - minX);
      const bh = Math.max(60, maxY - minY);
      const next = Math.min(1.35, Math.max(0.2, Math.min(availW / bw, availH / bh)));
      if (Math.abs(next - scale) < 0.002) {
        scale = next;
        break;
      }
      scale = next;
    }
    const cx = (box.minX + box.maxX) / 2;
    const cy = (box.minY + box.maxY) / 2;
    this.transform = {
      scale,
      x: -cx * scale + (pad.left - pad.right) / 2,
      y: -cy * scale + (pad.top - pad.bottom) / 2,
    };
    this.render();
  }

  destroy() {
    this.destroyed = true;
    window.removeEventListener("resize", this._onResize);
    window.removeEventListener("mousemove", this._onMouseMove);
    window.removeEventListener("mouseup", this._onMouseUp);
  }

  _visibleNodes() {
    if (this.showIsolated) return this.nodes;
    return this.nodes.filter((n) => n.degree > 0);
  }

  // -------------------------------------------------------------------------
  // Layout Engine
  // -------------------------------------------------------------------------

  computeLayout() {
    this.clusterHulls = [];
    this.radialGuides = null;
    this.isolatedDividerY = null;

    if (!this.nodes.length) {
      this._updateMetrics(0, 0);
      return;
    }

    const { connected, isolated } = this._findComponents();

    if (this.layoutMode === "circles") {
      this._layoutByCircles();
    } else {
      // Lay out each connected component independently so they never overlap
      const boxes = [];
      for (const comp of connected) {
        const compIds = new Set(comp.map((n) => n.id));
        const compPairs = this.uniqueEdgePairs.filter((e) => compIds.has(e.u) && compIds.has(e.v));

        if (this.layoutMode === "radial") {
          this._layoutComponentRadial(comp, compPairs);
        } else if (this.layoutMode === "hierarchical") {
          this._layoutComponentHierarchical(comp, compPairs);
        } else {
          this._layoutComponentPlanar(comp, compPairs);
        }

        boxes.push(this._componentBox(comp));
      }

      // Pack connected components in a balanced grid
      const packedBounds = this._packComponentBoxes(boxes);

      // Keep radial guide rings only when there is a single dominant component in radial mode
      if (this.layoutMode === "radial" && connected.length === 1 && this.radialGuides) {
        const root = connected[0][0];
        this.radialGuides.cx = root.x;
        this.radialGuides.cy = root.y;
      } else if (this.layoutMode !== "radial") {
        this.radialGuides = null;
      }

      // Place isolated nodes neatly in a clean shelf below connected components
      if (isolated.length) {
        this._layoutIsolatedShelf(isolated, packedBounds);
      }
    }

    this._computeEdgeControlPoints();
    this._updateMetrics(connected.length, isolated.length);
  }

  _findComponents() {
    const visited = new Set();
    const connected = [];
    const isolated = [];

    for (const n of this.nodes) {
      if (visited.has(n.id)) continue;
      if (n.degree === 0) {
        visited.add(n.id);
        isolated.push(n);
        continue;
      }
      const comp = [];
      const queue = [n];
      visited.add(n.id);
      while (queue.length) {
        const cur = queue.shift();
        comp.push(cur);
        for (const nbId of this.adj.get(cur.id)) {
          if (!visited.has(nbId)) {
            visited.add(nbId);
            queue.push(this.byId.get(nbId));
          }
        }
      }
      // Sort component so root (highest degree, then fact_count) is first
      comp.sort((a, b) => b.degree - a.degree || (b.fact_count || 0) - (a.fact_count || 0) || a.name.localeCompare(b.name));
      connected.push(comp);
    }

    connected.sort((a, b) => b.length - a.length);
    isolated.sort(
      (a, b) =>
        (a.circles[0] || "z").localeCompare(b.circles[0] || "z") ||
        (a.entity_type || "").localeCompare(b.entity_type || "") ||
        (a.name || "").localeCompare(b.name || "")
    );
    return { connected, isolated };
  }

  /**
   * BFS layering + Sugiyama barycenter angular ordering + 2-opt crossing swaps.
   * Shared foundation for both Planar and Radial layouts.
   */
  _bfsOrderedLayers(comp) {
    const root = comp[0];
    const layers = [];
    const depth = new Map([[root.id, 0]]);
    const parent = new Map();
    const queue = [root];

    while (queue.length) {
      const u = queue.shift();
      const d = depth.get(u.id);
      if (!layers[d]) layers[d] = [];
      layers[d].push(u);
      const nbs = [...this.adj.get(u.id)]
        .map((id) => this.byId.get(id))
        .sort(
          (a, b) =>
            (a.circles[0] || "z").localeCompare(b.circles[0] || "z") ||
            b.degree - a.degree ||
            a.name.localeCompare(b.name)
        );
      for (const v of nbs) {
        if (!depth.has(v.id)) {
          depth.set(v.id, d + 1);
          parent.set(v.id, u.id);
          queue.push(v);
        }
      }
    }

    // Initial order index
    const orderIdx = new Map();
    const refreshIndices = () => {
      layers.forEach((layer) => layer.forEach((n, idx) => orderIdx.set(n.id, idx)));
    };
    refreshIndices();

    // 4 sweeps of barycenter ordering to untangle inter-layer edges
    for (let sweep = 0; sweep < 4; sweep++) {
      // Top-down
      for (let l = 1; l < layers.length; l++) {
        const prevLen = Math.max(1, layers[l - 1].length);
        layers[l].sort((a, b) => {
          const ba = this._barycenter(a, depth, l - 1, orderIdx, prevLen);
          const bb = this._barycenter(b, depth, l - 1, orderIdx, prevLen);
          if (Math.abs(ba - bb) > 1e-4) return ba - bb;
          return (a.circles[0] || "z").localeCompare(b.circles[0] || "z");
        });
        refreshIndices();
      }
      // Bottom-up
      for (let l = layers.length - 2; l >= 1; l--) {
        const nextLen = Math.max(1, layers[l + 1].length);
        layers[l].sort((a, b) => {
          const ba = this._barycenter(a, depth, l + 1, orderIdx, nextLen);
          const bb = this._barycenter(b, depth, l + 1, orderIdx, nextLen);
          if (Math.abs(ba - bb) > 1e-4) return ba - bb;
          return (a.circles[0] || "z").localeCompare(b.circles[0] || "z");
        });
        refreshIndices();
      }
    }

    return { root, layers, depth, parent };
  }

  _barycenter(node, depthMap, targetLayer, orderIdx, targetLen) {
    let sum = 0;
    let count = 0;
    for (const nbId of this.adj.get(node.id)) {
      if (depthMap.get(nbId) === targetLayer) {
        sum += orderIdx.get(nbId) / targetLen;
        count++;
      }
    }
    return count > 0 ? sum / count : 0.5;
  }

  _placeOnConcentricRings(layers) {
    const radii = [0];
    let prevR = 0;
    for (let l = 1; l < layers.length; l++) {
      const count = layers[l].length;
      const minStep = l === 1 ? 155 : 145;
      const circumNeeded = count * 118;
      const r = Math.max(prevR + minStep, circumNeeded / (2 * Math.PI));
      radii.push(r);
      prevR = r;
    }

    layers[0][0].x = 0;
    layers[0][0].y = 0;

    for (let l = 1; l < layers.length; l++) {
      const layer = layers[l];
      const r = radii[l];
      const angleOffset = (l % 2) * (Math.PI / Math.max(3, layer.length));
      layer.forEach((n, idx) => {
        const a = (idx / layer.length) * Math.PI * 2 - Math.PI / 2 + angleOffset;
        n.x = Math.cos(a) * r;
        n.y = Math.sin(a) * r;
      });
    }
    return radii;
  }

  _runTwoOptSwaps(layers, compPairs, maxRounds = 3) {
    if (compPairs.length < 2) return;
    let curCross = countPairCrossings(compPairs, this.byId);
    let curLen = totalEdgeLength(compPairs, this.byId);

    for (let round = 0; round < maxRounds; round++) {
      let improved = false;
      for (let l = 1; l < layers.length; l++) {
        const layer = layers[l];
        if (layer.length < 2) continue;
        for (let i = 0; i < layer.length; i++) {
          for (let j = i + 1; j < layer.length; j++) {
            const a = layer[i];
            const b = layer[j];
            // Swap positions
            const tx = a.x, ty = a.y;
            a.x = b.x; a.y = b.y;
            b.x = tx; b.y = ty;

            const nextCross = countPairCrossings(compPairs, this.byId);
            const nextLen = totalEdgeLength(compPairs, this.byId);

            if (nextCross < curCross || (nextCross === curCross && nextLen < curLen - 6)) {
              curCross = nextCross;
              curLen = nextLen;
              improved = true;
            } else {
              // Revert swap
              b.x = a.x; b.y = a.y;
              a.x = tx; a.y = ty;
            }
          }
        }
      }
      if (!improved) break;
    }
  }

  /**
   * Radial-tree subtree-proportional wedge placement (guaranteed 0 crossings on spanning tree!)
   * followed by barycenter & 2-opt crossing reduction.
   */
  _placePlanarTreeWedges(comp) {
    const root = comp[0];
    const children = new Map(comp.map((n) => [n.id, []]));
    const depth = new Map([[root.id, 0]]);
    const parent = new Map();
    const layers = [];
    const queue = [root];

    while (queue.length) {
      const u = queue.shift();
      const d = depth.get(u.id);
      if (!layers[d]) layers[d] = [];
      layers[d].push(u);

      const nbs = [...this.adj.get(u.id)]
        .map((id) => this.byId.get(id))
        .sort(
          (a, b) =>
            (a.circles[0] || "z").localeCompare(b.circles[0] || "z") ||
            b.degree - a.degree ||
            a.name.localeCompare(b.name)
        );
      for (const v of nbs) {
        if (!depth.has(v.id)) {
          depth.set(v.id, d + 1);
          parent.set(v.id, u.id);
          children.get(u.id).push(v);
          queue.push(v);
        }
      }
    }

    // Compute subtree leaf-weight for proportional angular allocation
    const weight = new Map();
    const computeWeight = (u) => {
      const ch = children.get(u.id) || [];
      if (!ch.length) {
        weight.set(u.id, 1);
        return 1;
      }
      let sum = 0;
      for (const v of ch) sum += computeWeight(v);
      const w = Math.max(1, sum);
      weight.set(u.id, w);
      return w;
    };
    computeWeight(root);

    // Order children within each parent so nodes sharing cross-edges sit adjacent
    for (const u of comp) {
      const ch = children.get(u.id);
      if (ch.length <= 2) continue;
      ch.sort((a, b) => {
        const wa = weight.get(a.id) || 1;
        const wb = weight.get(b.id) || 1;
        if ((wa > 1) !== (wb > 1)) return wb - wa;
        return (a.circles[0] || "z").localeCompare(b.circles[0] || "z") || a.name.localeCompare(b.name);
      });
    }

    // Radii per depth level
    const radii = [0];
    let prevR = 0;
    for (let l = 1; l < layers.length; l++) {
      const count = layers[l].length;
      const minStep = l === 1 ? 160 : 150;
      const r = Math.max(prevR + minStep, (count * 122) / (2 * Math.PI));
      radii.push(r);
      prevR = r;
    }

    root.x = 0;
    root.y = 0;

    const assignAngles = (u, aStart, aEnd) => {
      const ch = children.get(u.id);
      if (!ch.length) return;
      const totalW = ch.reduce((s, v) => s + (weight.get(v.id) || 1), 0);
      let cur = aStart;
      for (const v of ch) {
        const span = ((weight.get(v.id) || 1) / totalW) * (aEnd - aStart);
        const mid = cur + span / 2;
        const d = depth.get(v.id);
        const r = radii[d] || d * 155;
        v.x = Math.cos(mid) * r;
        v.y = Math.sin(mid) * r;
        assignAngles(v, cur, cur + span);
        cur += span;
      }
    };
    assignAngles(root, -Math.PI / 2, (3 * Math.PI) / 2);

    return { root, layers, depth, parent, radii };
  }

  /**
   * Untangle crossings by:
   * 1) 2-opt swaps among nodes in same layer AND among nodes sharing a neighbor
   * 2) Relocating degree-1 leaves whose edge crosses another edge into the widest clean angular gap around their parent
   */
  _untangleCrossings(comp, layers, compPairs) {
    if (compPairs.length < 2) return;

    const evalState = () => ({
      cross: countPairCrossings(compPairs, this.byId),
      len: totalEdgeLength(compPairs, this.byId),
    });

    let best = evalState();

    // Pass 1: 2-opt swaps within each BFS layer
    for (let round = 0; round < 4 && best.cross > 0; round++) {
      let improved = false;
      for (let l = 1; l < layers.length; l++) {
        const layer = layers[l];
        if (layer.length < 2) continue;
        for (let i = 0; i < layer.length; i++) {
          for (let j = i + 1; j < layer.length; j++) {
            const a = layer[i], b = layer[j];
            const tx = a.x, ty = a.y;
            a.x = b.x; a.y = b.y;
            b.x = tx; b.y = ty;
            const next = evalState();
            if (next.cross < best.cross || (next.cross === best.cross && next.len < best.len - 6)) {
              best = next;
              improved = true;
            } else {
              b.x = a.x; b.y = a.y;
              a.x = tx; a.y = ty;
            }
          }
        }
      }
      if (!improved) break;
    }

    // Pass 2: For any remaining crossings, try relocating degree-1 leaves into clean angular slots around their parent
    if (best.cross > 0) {
      for (const n of comp) {
        if (n.degree !== 1) continue;
        const parentId = [...this.adj.get(n.id)][0];
        const p = this.byId.get(parentId);
        if (!p) continue;
        const dist = Math.max(125, Math.min(185, Math.hypot(n.x - p.x, n.y - p.y)));
        const origX = n.x, origY = n.y;
        let bestX = origX, bestY = origY;
        const samples = 24;
        for (let k = 0; k < samples; k++) {
          const a = (k / samples) * Math.PI * 2;
          const cx = p.x + Math.cos(a) * dist;
          const cy = p.y + Math.sin(a) * dist;
          // Skip positions too close to any other node
          let tooClose = false;
          for (const o of comp) {
            if (o === n) continue;
            if (Math.hypot(o.x - cx, o.y - cy) < 76) { tooClose = true; break; }
          }
          if (tooClose) continue;
          n.x = cx; n.y = cy;
          const next = evalState();
          if (next.cross < best.cross || (next.cross === best.cross && next.len < best.len - 8)) {
            best = next;
            bestX = cx; bestY = cy;
          }
        }
        n.x = bestX; n.y = bestY;
      }
    }
  }

  _layoutComponentPlanar(comp, compPairs) {
    if (comp.length === 2) {
      comp[0].x = -85; comp[0].y = 0;
      comp[1].x = 85; comp[1].y = 0;
      return;
    }

    const { layers } = this._placePlanarTreeWedges(comp);
    this._untangleCrossings(comp, layers, compPairs);

    // Synchronous planar-preserving force refinement with node-edge repulsion
    const iterations = comp.length > 80 ? 100 : 160;
    const baseTemp = 15;

    for (let iter = 0; iter < iterations; iter++) {
      const t = 1 - iter / iterations;
      const stepCap = baseTemp * (0.12 + 0.88 * t * t);

      for (const n of comp) {
        n.vx = 0;
        n.vy = 0;
      }

      // 1. Node-node repulsion (label-aware)
      for (let i = 0; i < comp.length; i++) {
        const a = comp[i];
        for (let j = i + 1; j < comp.length; j++) {
          const b = comp[j];
          let dx = a.x - b.x;
          let dy = a.y - b.y;
          const d2 = dx * dx + dy * dy + 16;
          const d = Math.sqrt(d2);
          const minClear = a.radius + b.radius + 78;
          let f = 5200 / d2;
          if (d < minClear) {
            f += ((minClear - d) / minClear) * 14;
          }
          const fx = (dx / d) * f;
          const fy = (dy / d) * f;
          a.vx += fx; a.vy += fy;
          b.vx -= fx; b.vy -= fy;
        }
      }

      // 2. Edge springs (ideal length scales gently with hub degree)
      for (const e of compPairs) {
        const a = this.byId.get(e.u);
        const b = this.byId.get(e.v);
        const dx = b.x - a.x;
        const dy = b.y - a.y;
        const d = Math.hypot(dx, dy) || 1;
        const ideal = Math.min(220, 125 + (a.degree + b.degree) * 5.2);
        const f = (d - ideal) * 0.045;
        const fx = (dx / d) * f;
        const fy = (dy / d) * f;
        a.vx += fx; a.vy += fy;
        b.vx -= fx; b.vy -= fy;
      }

      // 3. Node-to-non-incident-edge repulsion (prevents nodes sitting on edges!)
      const edgeClearance = 58;
      for (const n of comp) {
        for (const e of compPairs) {
          if (n.id === e.u || n.id === e.v) continue;
          const a = this.byId.get(e.u);
          const b = this.byId.get(e.v);
          const cp = closestPointOnSegment(n.x, n.y, a.x, a.y, b.x, b.y);
          const dx = n.x - cp.x;
          const dy = n.y - cp.y;
          const d = Math.hypot(dx, dy);
          if (d < edgeClearance) {
            const push = ((edgeClearance - d) / edgeClearance) * 9.5;
            if (d > 0.5) {
              n.vx += (dx / d) * push;
              n.vy += (dy / d) * push;
            } else {
              const ex = b.x - a.x;
              const ey = b.y - a.y;
              const elen = Math.hypot(ex, ey) || 1;
              n.vx += (-ey / elen) * push;
              n.vy += (ex / elen) * push;
            }
          }
        }
      }

      // 4. Mild centering gravity
      for (const n of comp) {
        n.vx -= n.x * 0.004;
        n.vy -= n.y * 0.004;
        const mag = Math.hypot(n.vx, n.vy);
        if (mag > stepCap) {
          n.vx = (n.vx / mag) * stepCap;
          n.vy = (n.vy / mag) * stepCap;
        }
        n.x += n.vx;
        n.y += n.vy;
      }
    }

    // 5. Post-refinement untangle + guaranteed overlap removal
    this._untangleCrossings(comp, layers, compPairs);
    this._removeOverlaps(comp, 24);
  }

  _layoutComponentRadial(comp, compPairs) {
    if (comp.length === 2) {
      comp[0].x = -85; comp[0].y = 0;
      comp[1].x = 85; comp[1].y = 0;
      this.radialGuides = null;
      return;
    }
    const { layers, radii } = this._placePlanarTreeWedges(comp);
    this._untangleCrossings(comp, layers, compPairs);
    this.radialGuides = { cx: 0, cy: 0, radii: radii.slice(1) };
  }

  _layoutComponentHierarchical(comp, compPairs) {
    const { layers } = this._bfsOrderedLayers(comp);
    const rowGap = 135;
    const colGap = 135;

    layers.forEach((layer, lIdx) => {
      const totalW = (layer.length - 1) * colGap;
      layer.forEach((n, i) => {
        n.x = -totalW / 2 + i * colGap;
        n.y = lIdx * rowGap;
      });
    });

    this._runTwoOptSwaps(layers, compPairs, 4);
    this._removeOverlaps(comp, 12);
  }

  _measureLabelWidth(text, font = "600 11px Inter, sans-serif") {
    const str = text || "";
    if (this.ctx) {
      this.ctx.save();
      this.ctx.font = font;
      const w = this.ctx.measureText(str).width;
      this.ctx.restore();
      return w;
    }
    return str.length * 6.8;
  }

  /**
   * Pack nodes of a single circle cluster in local coordinates around (0, 0),
   * keeping spacing >= 72px, preventing label overlap via a hull-constrained pass,
   * reserving top headroom for the `circle (N)` header, and returning the exact hullR
   * that encloses every node halo and label pill without overflow.
   */
  _packCircleCluster(circle, list) {
    list.sort(
      (a, b) =>
        b.degree - a.degree ||
        (b.fact_count || 0) - (a.fact_count || 0) ||
        (a.name || "").localeCompare(b.name || "")
    );

    let maxLabelW = 44;
    let sumLabelW = 0;
    for (const n of list) {
      const lw = this._measureLabelWidth(n.name || "") + 12; // pill padding + margin
      n._labelW = lw;
      if (lw > maxLabelW) maxLabelW = lw;
      sumLabelW += lw;
    }
    const avgLabelW = sumLabelW / Math.max(1, list.length);
    const headerW = this._measureLabelWidth(`${circle} (${list.length})`, "600 11px JetBrains Mono, monospace");
    const count = list.length;

    // 1. Initial tight, balanced local placement (minimum spacing >= 72px)
    if (count === 1) {
      list[0].x = 0;
      list[0].y = 0;
    } else if (count === 2) {
      const sep = Math.max(76, (list[0]._labelW + list[1]._labelW) * 0.5 + 14);
      list[0].x = -sep / 2;
      list[0].y = 0;
      list[1].x = sep / 2;
      list[1].y = 0;
    } else if (count === 3) {
      // Two nodes at upper-left/right, one at bottom (leaves 12 o'clock open for header)
      const r = Math.max(48, avgLabelW * 0.44);
      const angles = [(-5 * Math.PI) / 6, -Math.PI / 6, Math.PI / 2];
      list.forEach((n, i) => {
        n.x = Math.cos(angles[i]) * r;
        n.y = Math.sin(angles[i]) * r;
      });
    } else if (count === 4) {
      // Diamond/square rotated 45 deg so 12 o'clock is open for header
      const r = Math.max(58, avgLabelW * 0.5);
      const angles = [(-3 * Math.PI) / 4, -Math.PI / 4, Math.PI / 4, (3 * Math.PI) / 4];
      list.forEach((n, i) => {
        n.x = Math.cos(angles[i]) * r;
        n.y = Math.sin(angles[i]) * r;
      });
    } else if (count <= 7) {
      // Hub at center, remaining nodes on a clean ring (offset from 12 o'clock)
      list[0].x = 0;
      list[0].y = 0;
      const ringN = count - 1;
      const r = Math.max(82, (ringN * Math.max(78, avgLabelW * 0.85)) / (2 * Math.PI));
      const offset = Math.PI / ringN;
      for (let i = 0; i < ringN; i++) {
        const a = (i / ringN) * Math.PI * 2 - Math.PI / 2 + offset;
        list[1 + i].x = Math.cos(a) * r;
        list[1 + i].y = Math.sin(a) * r;
      }
    } else {
      // Sunflower (Vogel spiral) packing for dense clusters (uniform spacing, zero ring gaps)
      const goldenAngle = Math.PI * (3 - Math.sqrt(5));
      const scale = Math.max(46, Math.min(58, avgLabelW * 0.58));
      list[0].x = 0;
      list[0].y = 0;
      for (let i = 1; i < count; i++) {
        const r = Math.sqrt(i) * scale + 28;
        const a = i * goldenAngle + 0.4;
        list[i].x = Math.cos(a) * r;
        list[i].y = Math.sin(a) * r;
      }
    }

    // 2. Light intra-cluster overlap removal pass constrained within a soft circular hull
    if (count > 1) {
      let maxInitR = 0;
      for (const n of list) {
        const d = Math.hypot(n.x, n.y);
        if (d > maxInitR) maxInitR = d;
      }
      const softBoundR = Math.max(maxInitR + 36, Math.sqrt(count) * 56 + maxLabelW * 0.25);

      for (let pass = 0; pass < 18; pass++) {
        let moved = false;
        for (let i = 0; i < count; i++) {
          const a = list[i];
          for (let j = i + 1; j < count; j++) {
            const b = list[j];
            const minX = Math.max(74, Math.min(148, (a._labelW + b._labelW) * 0.5 + 10));
            const minY = Math.max(72, a.radius + b.radius + 42);
            const dx = a.x - b.x;
            const dy = a.y - b.y;
            const nx = dx / minX;
            const ny = dy / minY;
            const nd = Math.hypot(nx, ny);
            if (nd < 1) {
              moved = true;
              const push = (1 - nd) * 0.45;
              if (nd > 1e-4) {
                const ox = (nx / nd) * push * minX;
                const oy = (ny / nd) * push * minY;
                a.x += ox;
                a.y += oy;
                b.x -= ox;
                b.y -= oy;
              } else {
                a.x += minX * 0.28;
                b.x -= minX * 0.28;
              }
            }
          }
        }
        // Keep nodes gently constrained inside the circular cluster envelope
        for (const n of list) {
          const d = Math.hypot(n.x, n.y);
          if (d > softBoundR) {
            const pull = softBoundR / d;
            n.x *= 0.85 + 0.15 * pull;
            n.y *= 0.85 + 0.15 * pull;
          }
        }
        if (!moved) break;
      }
    }

    // 3. Recenter bounding box around (0, 0), then add slight downward offset for top header headroom
    let bMinX = Infinity, bMaxX = -Infinity, bMinY = Infinity, bMaxY = -Infinity;
    for (const n of list) {
      const halfW = Math.max(n.radius + 6, n._labelW / 2 + 2);
      const topY = n.y - n.radius - 6;
      const botY = n.y + n.radius + 25;
      if (n.x - halfW < bMinX) bMinX = n.x - halfW;
      if (n.x + halfW > bMaxX) bMaxX = n.x + halfW;
      if (topY < bMinY) bMinY = topY;
      if (botY > bMaxY) bMaxY = botY;
    }
    const midX = (bMinX + bMaxX) / 2;
    const midY = (bMinY + bMaxY) / 2;
    const headerOffset = 10;
    for (const n of list) {
      n.x -= midX;
      n.y = n.y - midY + headerOffset;
    }

    // 4. Compute exact hullR enclosing every node halo + label pill + top `circle (N)` header headroom
    let reqR = Math.max(66, maxLabelW / 2 + 22, headerW / 2 + 24);
    let minTopY = Infinity;
    for (const n of list) {
      const halfLabel = n._labelW / 2 + 3;
      const haloR = n.radius + 6;
      const topY = n.y - haloR;
      const labelTopY = n.y + n.radius + 8;
      const labelBotY = n.y + n.radius + 25;
      if (topY < minTopY) minTopY = topY;

      // Check extreme corners of both node halo and label pill against circle radius
      const dHaloTop = Math.hypot(Math.abs(n.x) + haloR * 0.72, topY);
      const dHaloSide = Math.hypot(Math.abs(n.x) + haloR, n.y);
      const dLabelTop = Math.hypot(Math.abs(n.x) + halfLabel, labelTopY);
      const dLabelBot = Math.hypot(Math.abs(n.x) + halfLabel, labelBotY);
      const nodeReq = Math.max(dHaloTop, dHaloSide, dLabelTop, dLabelBot) + 12;
      if (nodeReq > reqR) reqR = nodeReq;
    }

    // Header is drawn at `cy - hullR + 16`; keep >= 30px clearance from top of hull to highest node top
    const headerClearanceR = 30 - minTopY;
    const hullR = Math.ceil(Math.max(reqR, headerClearanceR));

    return { circle, list, hullR, maxLabelW };
  }

  /**
   * Order circle clusters using greedy nearest-neighbor + 2-opt swaps/reversals
   * to maximize adjacent inter-circle edge weight and minimize crossing chords.
   */
  _orderCircleClusters(clusterData, weightMatrix, useTwoRowSlots) {
    const k = clusterData.length;
    if (k <= 2) return clusterData.map((_, i) => i);

    // Precompute normalized slot distances
    const slotDist = Array.from({ length: k }, () => new Float64Array(k));
    if (useTwoRowSlots) {
      const topCount = Math.ceil(k / 2);
      const botCount = k - topCount;
      const pos = [];
      for (let s = 0; s < k; s++) {
        if (s < topCount) {
          pos.push({ x: s - (topCount - 1) / 2, y: -0.5 });
        } else {
          const col = k - 1 - s; // clockwise wrap on bottom row
          pos.push({ x: col - (botCount - 1) / 2, y: 0.5 });
        }
      }
      for (let i = 0; i < k; i++) {
        for (let j = i + 1; j < k; j++) {
          const d = Math.hypot(pos[i].x - pos[j].x, pos[i].y - pos[j].y);
          const cost = Math.pow(d, 1.6);
          slotDist[i][j] = cost;
          slotDist[j][i] = cost;
        }
      }
    } else {
      for (let i = 0; i < k; i++) {
        for (let j = i + 1; j < k; j++) {
          const cd = Math.min(Math.abs(i - j), k - Math.abs(i - j));
          const cost = Math.pow(cd, 1.6);
          slotDist[i][j] = cost;
          slotDist[j][i] = cost;
        }
      }
    }

    // 1. Greedy nearest-neighbor seed starting from most inter-connected cluster
    const totalW = clusterData.map((_, i) => {
      let s = 0;
      for (let j = 0; j < k; j++) s += weightMatrix[i][j];
      return s;
    });
    let start = 0;
    for (let i = 1; i < k; i++) {
      if (
        totalW[i] > totalW[start] ||
        (totalW[i] === totalW[start] && clusterData[i].list.length > clusterData[start].list.length)
      ) {
        start = i;
      }
    }

    const used = new Uint8Array(k);
    const order = [start];
    used[start] = 1;
    while (order.length < k) {
      const last = order[order.length - 1];
      let best = -1;
      let bestScore = -1;
      for (let c = 0; c < k; c++) {
        if (used[c]) continue;
        const score = weightMatrix[last][c] * 1000 + clusterData[c].list.length;
        if (score > bestScore) {
          bestScore = score;
          best = c;
        }
      }
      order.push(best);
      used[best] = 1;
    }

    const evalOrder = (ord) => {
      let cost = 0;
      for (let u = 0; u < k; u++) {
        const cu = ord[u];
        for (let v = u + 1; v < k; v++) {
          const w = weightMatrix[cu][ord[v]];
          if (w > 0) cost += w * slotDist[u][v];
        }
      }
      return cost;
    };

    // 2. 2-opt segment reversals + pairwise swaps until convergence
    let bestCost = evalOrder(order);
    for (let round = 0; round < 12; round++) {
      let improved = false;
      // Pairwise swaps
      for (let i = 0; i < k; i++) {
        for (let j = i + 1; j < k; j++) {
          const tmp = order[i];
          order[i] = order[j];
          order[j] = tmp;
          const c = evalOrder(order);
          if (c < bestCost - 1e-6) {
            bestCost = c;
            improved = true;
          } else {
            order[j] = order[i];
            order[i] = tmp;
          }
        }
      }
      // 2-opt segment reversals
      for (let i = 0; i < k - 1; i++) {
        for (let j = i + 2; j < k; j++) {
          let l = i, r = j;
          while (l < r) {
            const tmp = order[l];
            order[l] = order[r];
            order[r] = tmp;
            l++;
            r--;
          }
          const c = evalOrder(order);
          if (c < bestCost - 1e-6) {
            bestCost = c;
            improved = true;
          } else {
            l = i;
            r = j;
            while (l < r) {
              const tmp = order[l];
              order[l] = order[r];
              order[r] = tmp;
              l++;
              r--;
            }
          }
        }
      }
      if (!improved) break;
    }

    return order;
  }

  _layoutByCircles() {
    const visible = this._visibleNodes();
    if (!visible.length) return;

    const groups = new Map();
    const visibleIds = new Set();
    for (const n of visible) {
      visibleIds.add(n.id);
      const primary = n.circles[0] || DEFAULT_CIRCLE;
      if (!groups.has(primary)) groups.set(primary, []);
      groups.get(primary).push(n);
    }

    const entries = [...groups.entries()].sort((a, b) => b[1].length - a[1].length);

    // 1. Pack each cluster in local coordinates first so we know exact hullR (zero label overflow)
    const clusterData = entries.map(([circle, list]) => this._packCircleCluster(circle, list));
    const circleIdx = new Map(clusterData.map((cl, i) => [cl.circle, i]));
    const k = clusterData.length;

    // 2. Build symmetric inter-circle edge-weight matrix
    const weightMatrix = Array.from({ length: k }, () => new Float64Array(k));
    for (const e of this.edges) {
      if (!visibleIds.has(e.from_entity_id) || !visibleIds.has(e.to_entity_id)) continue;
      const a = this.byId.get(e.from_entity_id);
      const b = this.byId.get(e.to_entity_id);
      if (!a || !b) continue;
      const ca = circleIdx.get(a.circles[0] || DEFAULT_CIRCLE);
      const cb = circleIdx.get(b.circles[0] || DEFAULT_CIRCLE);
      if (ca !== undefined && cb !== undefined && ca !== cb) {
        weightMatrix[ca][cb] += 1;
        weightMatrix[cb][ca] += 1;
      }
    }

    // 3. Adjacency-aware ordering (2-row compact clockwise loop for <= 6 clusters, ring for >= 7)
    const useTwoRow = k >= 3 && k <= 6;
    const order = this._orderCircleClusters(clusterData, weightMatrix, useTwoRow);
    const ordered = order.map((idx) => clusterData[idx]);

    const clusterGap = 64;

    if (k === 1) {
      ordered[0].cx = 0;
      ordered[0].cy = 0;
    } else if (k === 2) {
      const totalW = ordered[0].hullR * 2 + ordered[1].hullR * 2 + clusterGap;
      ordered[0].cx = -totalW / 2 + ordered[0].hullR;
      ordered[0].cy = 0;
      ordered[1].cx = totalW / 2 - ordered[1].hullR;
      ordered[1].cy = 0;
    } else if (useTwoRow) {
      // Compact 2-row clockwise layout (top row left-to-right, bottom row right-to-left)
      const topCount = Math.ceil(k / 2);
      const topRow = ordered.slice(0, topCount);
      const botRow = ordered.slice(topCount).reverse();

      const topMaxR = Math.max(...topRow.map((c) => c.hullR));
      const botMaxR = Math.max(...botRow.map((c) => c.hullR));
      const shiftY = topMaxR - botMaxR;
      const topCy = -(clusterGap / 2 + topMaxR) + shiftY;
      const botCy = clusterGap / 2 + botMaxR + shiftY;

      const placeRow = (row, cy) => {
        const rowW =
          row.reduce((acc, c) => acc + c.hullR * 2, 0) + Math.max(0, row.length - 1) * clusterGap;
        let curX = -rowW / 2;
        for (const c of row) {
          c.cx = curX + c.hullR;
          c.cy = cy;
          curX += c.hullR * 2 + clusterGap;
        }
      };
      placeRow(topRow, topCy);
      placeRow(botRow, botCy);
    } else {
      // Elliptical ring layout with hullR-proportional angular wedges (minimizes crossings & fits widescreen)
      const aspectX = 1.22;
      const aspectY = 1.0;
      const weights = ordered.map((c) => c.hullR + clusterGap * 0.5);
      const totalArc = weights.reduce((a, b) => a + b, 0);
      const angles = [];
      let accum = 0;
      for (let i = 0; i < k; i++) {
        const mid = accum + weights[i] / 2;
        angles.push((mid / totalArc) * Math.PI * 2 - Math.PI / 2);
        accum += weights[i];
      }

      let ringR = Math.max(220, (totalArc * 2) / (2 * Math.PI * 1.1));
      for (let iter = 0; iter < 4; iter++) {
        for (let i = 0; i < k; i++) {
          ordered[i].cx = Math.cos(angles[i]) * ringR * aspectX;
          ordered[i].cy = Math.sin(angles[i]) * ringR * aspectY;
        }
        let maxRatio = 1;
        for (let i = 0; i < k; i++) {
          for (let j = i + 1; j < k; j++) {
            const needed = ordered[i].hullR + ordered[j].hullR + clusterGap;
            const d = Math.hypot(ordered[i].cx - ordered[j].cx, ordered[i].cy - ordered[j].cy);
            if (d < needed) {
              const ratio = needed / Math.max(1, d);
              if (ratio > maxRatio) maxRatio = ratio;
            }
          }
        }
        if (maxRatio <= 1.005) break;
        ringR *= maxRatio;
      }

      // Center bounding box around (0, 0)
      let gMinX = Infinity, gMaxX = -Infinity, gMinY = Infinity, gMaxY = -Infinity;
      for (const c of ordered) {
        if (c.cx - c.hullR < gMinX) gMinX = c.cx - c.hullR;
        if (c.cx + c.hullR > gMaxX) gMaxX = c.cx + c.hullR;
        if (c.cy - c.hullR < gMinY) gMinY = c.cy - c.hullR;
        if (c.cy + c.hullR > gMaxY) gMaxY = c.cy + c.hullR;
      }
      const offX = (gMinX + gMaxX) / 2;
      const offY = (gMinY + gMaxY) / 2;
      for (const c of ordered) {
        c.cx -= offX;
        c.cy -= offY;
      }
    }

    // 4. Translate local packed nodes to their cluster centers and record hulls
    for (const cl of ordered) {
      for (const n of cl.list) {
        n.x += cl.cx;
        n.y += cl.cy;
      }
      this.clusterHulls.push({
        circle: cl.circle,
        cx: cl.cx,
        cy: cl.cy,
        r: cl.hullR,
        count: cl.list.length,
      });
    }
  }

  _removeOverlaps(nodes, passes = 20) {
    for (let p = 0; p < passes; p++) {
      let moved = false;
      for (let i = 0; i < nodes.length; i++) {
        const a = nodes[i];
        for (let j = i + 1; j < nodes.length; j++) {
          const b = nodes[j];
          const minX = a.radius + b.radius + 64;
          const minY = a.radius + b.radius + 46;
          const dx = a.x - b.x;
          const dy = a.y - b.y;
          const nx = dx / minX;
          const ny = dy / minY;
          const nd = Math.hypot(nx, ny);
          if (nd < 1) {
            moved = true;
            const push = (1 - nd) * 0.52;
            if (nd > 1e-4) {
              const ox = (nx / nd) * push * minX;
              const oy = (ny / nd) * push * minY;
              a.x += ox; a.y += oy;
              b.x -= ox; b.y -= oy;
            } else {
              a.x += minX * 0.3;
              b.x -= minX * 0.3;
            }
          }
        }
      }
      if (!moved) break;
    }
  }

  _componentBox(comp) {
    let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity;
    for (const n of comp) {
      if (n.x - n.radius - 40 < minX) minX = n.x - n.radius - 40;
      if (n.x + n.radius + 40 > maxX) maxX = n.x + n.radius + 40;
      if (n.y - n.radius - 30 < minY) minY = n.y - n.radius - 30;
      if (n.y + n.radius + 36 > maxY) maxY = n.y + n.radius + 36;
    }
    return { comp, minX, maxX, minY, maxY, w: maxX - minX, h: maxY - minY };
  }

  _packComponentBoxes(boxes) {
    if (!boxes.length) return { minX: 0, maxX: 0, minY: 0, maxY: 0 };
    const gap = 75;
    const totalArea = boxes.reduce((acc, b) => acc + b.w * b.h, 0);
    const targetRowW = Math.max(boxes[0].w, Math.sqrt(totalArea * 1.6));

    let curX = 0;
    let curY = 0;
    let rowH = 0;
    let gMinX = Infinity, gMaxX = -Infinity, gMinY = Infinity, gMaxY = -Infinity;

    for (const box of boxes) {
      if (curX > 0 && curX + box.w > targetRowW) {
        curX = 0;
        curY += rowH + gap;
        rowH = 0;
      }
      const dx = curX - box.minX;
      const dy = curY - box.minY;
      for (const n of box.comp) {
        n.x += dx;
        n.y += dy;
      }
      gMinX = Math.min(gMinX, curX);
      gMaxX = Math.max(gMaxX, curX + box.w);
      gMinY = Math.min(gMinY, curY);
      gMaxY = Math.max(gMaxY, curY + box.h);

      curX += box.w + gap;
      rowH = Math.max(rowH, box.h);
    }

    // Center whole packed layout around (0, 0)
    const cx = (gMinX + gMaxX) / 2;
    const cy = (gMinY + gMaxY) / 2;
    for (const box of boxes) {
      for (const n of box.comp) {
        n.x -= cx;
        n.y -= cy;
      }
    }
    return {
      minX: gMinX - cx,
      maxX: gMaxX - cx,
      minY: gMinY - cy,
      maxY: gMaxY - cy,
    };
  }

  _layoutIsolatedShelf(isolated, packedBounds) {
    const colGap = 115;
    const rowGap = 78;
    const spanW = Math.max(520, packedBounds.maxX - packedBounds.minX);
    const cols = Math.max(3, Math.min(8, Math.floor(spanW / colGap) + 1));
    const startY = packedBounds.maxY === 0 && packedBounds.minY === 0 ? 0 : packedBounds.maxY + 88;
    if (packedBounds.maxY !== 0 || packedBounds.minY !== 0) {
      this.isolatedDividerY = startY - 46;
    }

    isolated.forEach((n, idx) => {
      const row = Math.floor(idx / cols);
      const col = idx % cols;
      const itemsInRow = Math.min(cols, isolated.length - row * cols);
      const rowW = (itemsInRow - 1) * colGap;
      n.x = -rowW / 2 + col * colGap;
      n.y = startY + row * rowGap;
    });
  }

  _computeEdgeControlPoints() {
    const visible = this._visibleNodes();
    const isCircles = this.layoutMode === "circles" && this.clusterHulls.length > 1;
    let clusterByCircle = null;
    if (isCircles) {
      clusterByCircle = new Map(this.clusterHulls.map((h) => [h.circle, h]));
    }

    for (const e of this.edges) {
      const a = this.byId.get(e.from_entity_id);
      const b = this.byId.get(e.to_entity_id);
      if (!a || !b) continue;
      const mx = (a.x + b.x) / 2;
      const my = (a.y + b.y) / 2;
      const dx = b.x - a.x;
      const dy = b.y - a.y;
      const len = Math.hypot(dx, dy) || 1;
      const nx = -dy / len;
      const ny = dx / len;

      // Inter-cluster edge bundling in By Circle mode
      if (isCircles) {
        const ca = a.circles[0] || DEFAULT_CIRCLE;
        const cb = b.circles[0] || DEFAULT_CIRCLE;
        if (ca !== cb && clusterByCircle.has(ca) && clusterByCircle.has(cb)) {
          const hullA = clusterByCircle.get(ca);
          const hullB = clusterByCircle.get(cb);
          const cmx = (hullA.cx + hullB.cx) / 2;
          const cmy = (hullA.cy + hullB.cy) / 2;

          // Pull edge midpoint smoothly toward the cluster-center midpoint to form clean bundles
          const bundleStrength = 0.64;
          let cpx = mx + (cmx - mx) * bundleStrength;
          let cpy = my + (cmy - my) * bundleStrength;

          // If the bundled midpoint passes through an unrelated third cluster hull, bow gently around it
          const cdx = hullB.cx - hullA.cx;
          const cdy = hullB.cy - hullA.cy;
          const cLen = Math.hypot(cdx, cdy) || 1;
          const cnx = -cdy / cLen;
          const cny = cdx / cLen;

          for (const h of this.clusterHulls) {
            if (h.circle === ca || h.circle === cb) continue;
            const dToHull = Math.hypot(cpx - h.cx, cpy - h.cy);
            const clearR = h.r + 24;
            if (dToHull < clearR) {
              const side = (h.cx - hullA.cx) * cnx + (h.cy - hullA.cy) * cny;
              const pushSign = side >= 0 ? -1 : 1;
              const pushDist = clearR - dToHull + 16;
              cpx += cnx * pushSign * pushDist;
              cpy += cny * pushSign * pushDist;
            }
          }

          // Preserve readable separation for parallel edges between the exact same pair of nodes
          if (e._parallelCount > 1) {
            const idx = e._parallelIndex - (e._parallelCount - 1) / 2;
            cpx += nx * idx * 28;
            cpy += ny * idx * 28;
          }

          e._cp = { x: cpx, y: cpy };
          continue;
        }
      }

      let bend = 0;
      if (e._parallelCount > 1) {
        const idx = e._parallelIndex - (e._parallelCount - 1) / 2;
        bend = idx * 44;
      } else {
        // Gentle obstacle avoidance if straight segment passes close to a third node
        let obstacleSign = 0;
        let maxPenetration = 0;
        for (const c of visible) {
          if (c.id === a.id || c.id === b.id) continue;
          const cp = closestPointOnSegment(c.x, c.y, a.x, a.y, b.x, b.y);
          if (cp.t < 0.1 || cp.t > 0.9) continue;
          const d = Math.hypot(c.x - cp.x, c.y - cp.y);
          const threshold = c.radius + 26;
          if (d < threshold && threshold - d > maxPenetration) {
            maxPenetration = threshold - d;
            const side = (c.x - a.x) * nx + (c.y - a.y) * ny;
            obstacleSign = side >= 0 ? -1 : 1;
          }
        }
        if (maxPenetration > 0) {
          bend = obstacleSign * Math.min(54, 24 + maxPenetration * 1.1);
        }
      }

      e._cp = { x: mx + nx * bend, y: my + ny * bend };
    }
  }

  _updateMetrics(componentCount, isolatedCount) {
    const crossings = countPairCrossings(this.uniqueEdgePairs, this.byId);
    this.metrics = {
      nodeCount: this._visibleNodes().length,
      edgeCount: this.edges.length,
      crossings,
      componentCount,
      isolatedCount,
    };
    if (this.onMetrics) this.onMetrics(this.metrics);
  }

  // -------------------------------------------------------------------------
  // Canvas sizing, coordinate mapping & hit-testing
  // -------------------------------------------------------------------------

  _resize() {
    if (!this.canvas || !this.canvas.parentElement) return;
    const rect = this.canvas.parentElement.getBoundingClientRect();
    const dpr = window.devicePixelRatio || 1;
    this.w = rect.width;
    this.h = rect.height;
    this.canvas.width = Math.max(1, Math.floor(this.w * dpr));
    this.canvas.height = Math.max(1, Math.floor(this.h * dpr));
    this.ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    this.render();
  }

  _toWorld(sx, sy) {
    return {
      x: (sx - this.w / 2 - this.transform.x) / this.transform.scale,
      y: (sy - this.h / 2 - this.transform.y) / this.transform.scale,
    };
  }

  _hitNode(wx, wy) {
    const visible = this._visibleNodes();
    for (let i = visible.length - 1; i >= 0; i--) {
      const n = visible[i];
      const dx = wx - n.x;
      const dy = wy - n.y;
      if (dx * dx + dy * dy <= (n.radius + 7) ** 2) return n;
    }
    return null;
  }

  _hitEdge(wx, wy) {
    const tol = 8 / Math.max(0.5, this.transform.scale);
    let best = null;
    let bestD = tol;
    for (const e of this.edges) {
      const a = this.byId.get(e.from_entity_id);
      const b = this.byId.get(e.to_entity_id);
      if (!a || !b) continue;
      const d = distToQuadCurve(wx, wy, a.x, a.y, e._cp.x, e._cp.y, b.x, b.y);
      if (d < bestD) {
        bestD = d;
        best = e;
      }
    }
    return best;
  }

  _bind() {
    this._onResize = () => this._resize();
    window.addEventListener("resize", this._onResize);

    const pt = (e) => {
      const r = this.canvas.getBoundingClientRect();
      return { sx: e.clientX - r.left, sy: e.clientY - r.top };
    };

    this.canvas.addEventListener("mousedown", (e) => {
      if (e.button !== 0) return;
      const { sx, sy } = pt(e);
      const { x, y } = this._toWorld(sx, sy);
      const h = this._hitNode(x, y);
      this._moved = false;
      if (h) {
        this.dragNode = h;
      } else {
        this.isPan = true;
        this.panStart = { x: sx - this.transform.x, y: sy - this.transform.y };
        this.canvas.style.cursor = "grabbing";
      }
    });

    this.canvas.addEventListener("dblclick", (e) => {
      const { sx, sy } = pt(e);
      const { x, y } = this._toWorld(sx, sy);
      const h = this._hitNode(x, y);
      if (h) {
        this.focusNode(h.id, { select: true, zoom: true });
      } else {
        this.fitToView();
      }
    });

    this._onMouseMove = (e) => {
      if (this.destroyed) return;
      const { sx, sy } = pt(e);
      if (this.dragNode) {
        const { x, y } = this._toWorld(sx, sy);
        this.dragNode.x = x;
        this.dragNode.y = y;
        this.dragNode.pinned = true;
        this._moved = true;
        this._computeEdgeControlPoints();
        this._updateMetrics(this.metrics.componentCount, this.metrics.isolatedCount);
        this.render();
      } else if (this.isPan) {
        const nx = sx - this.panStart.x;
        const ny = sy - this.panStart.y;
        if (Math.hypot(nx - this.transform.x, ny - this.transform.y) > 2) this._moved = true;
        this.transform.x = nx;
        this.transform.y = ny;
        this.render();
      } else {
        const { x, y } = this._toWorld(sx, sy);
        const hNode = this._hitNode(x, y);
        const hEdge = hNode ? null : this._hitEdge(x, y);
        if (hNode !== this.hoverNode || hEdge !== this.hoverEdge) {
          this.hoverNode = hNode;
          this.hoverEdge = hEdge;
          this.canvas.style.cursor = hNode || hEdge ? "pointer" : "grab";
          this.render();
        }
      }
    };
    window.addEventListener("mousemove", this._onMouseMove);

    this._onMouseUp = (e) => {
      if (this.destroyed) return;
      if (this.dragNode && !this._moved) {
        this.selectedNode = this.dragNode;
        this.selectedEdge = null;
        if (this.onSelect) this.onSelect(this.dragNode);
        this.render();
      } else if (this.isPan && !this._moved) {
        const { sx, sy } = pt(e);
        const { x, y } = this._toWorld(sx, sy);
        const hEdge = this._hitEdge(x, y);
        if (hEdge) {
          this.selectedEdge = hEdge;
          this.selectedNode = null;
          if (this.onSelectEdge) this.onSelectEdge(hEdge);
        } else {
          this.selectedNode = null;
          this.selectedEdge = null;
          if (this.onSelect) this.onSelect(null);
        }
        this.render();
      }
      this.dragNode = null;
      this.isPan = false;
      this.canvas.style.cursor = this.hoverNode || this.hoverEdge ? "pointer" : "grab";
    };
    window.addEventListener("mouseup", this._onMouseUp);

    this.canvas.addEventListener(
      "wheel",
      (e) => {
        e.preventDefault();
        const { sx, sy } = pt(e);
        const before = this._toWorld(sx, sy);
        const factor = e.deltaY < 0 ? 1.12 : 0.89;
        const nextScale = Math.min(4, Math.max(0.2, this.transform.scale * factor));
        this.transform.scale = nextScale;
        this.transform.x = sx - this.w / 2 - before.x * nextScale;
        this.transform.y = sy - this.h / 2 - before.y * nextScale;
        this.render();
      },
      { passive: false }
    );
  }

  // -------------------------------------------------------------------------
  // Rendering
  // -------------------------------------------------------------------------

  render() {
    const ctx = this.ctx;
    if (!ctx || !this.w) return;
    const isDark = document.documentElement.getAttribute("data-theme") !== "light";

    ctx.clearRect(0, 0, this.w, this.h);

    // Subtle dot grid in background
    this._drawBackgroundGrid(ctx, isDark);

    ctx.save();
    ctx.translate(this.w / 2 + this.transform.x, this.h / 2 + this.transform.y);
    ctx.scale(this.transform.scale, this.transform.scale);

    // Optional guide rings (Radial mode)
    if (this.radialGuides && this.layoutMode === "radial") {
      ctx.save();
      ctx.strokeStyle = isDark ? "rgba(148,163,184,0.10)" : "rgba(15,23,42,0.08)";
      ctx.setLineDash([4, 6]);
      ctx.lineWidth = 1;
      for (const r of this.radialGuides.radii) {
        ctx.beginPath();
        ctx.arc(this.radialGuides.cx, this.radialGuides.cy, r, 0, Math.PI * 2);
        ctx.stroke();
      }
      ctx.restore();
    }

    // Optional circle cluster hulls (Circles mode)
    if (this.clusterHulls.length && this.layoutMode === "circles") {
      for (const h of this.clusterHulls) {
        const col = CIRCLE_COLORS[h.circle] || "#94a3b8";
        ctx.save();
        ctx.beginPath();
        ctx.arc(h.cx, h.cy, h.r, 0, Math.PI * 2);
        ctx.fillStyle = col;
        ctx.globalAlpha = isDark ? 0.065 : 0.08;
        ctx.fill();
        ctx.globalAlpha = isDark ? 0.28 : 0.35;
        ctx.lineWidth = 1.4;
        ctx.setLineDash([5, 5]);
        ctx.strokeStyle = col;
        ctx.stroke();
        ctx.setLineDash([]);
        ctx.restore();
      }
    }

    // Optional isolated shelf divider
    if (this.showIsolated && this.isolatedDividerY !== null && this.layoutMode !== "circles") {
      ctx.save();
      ctx.strokeStyle = isDark ? "rgba(148,163,184,0.16)" : "rgba(15,23,42,0.14)";
      ctx.setLineDash([6, 6]);
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(-360, this.isolatedDividerY);
      ctx.lineTo(360, this.isolatedDividerY);
      ctx.stroke();
      ctx.setLineDash([]);
      ctx.font = "500 10.5px JetBrains Mono, monospace";
      ctx.fillStyle = isDark ? "rgba(148,163,184,0.65)" : "rgba(71,85,105,0.75)";
      ctx.textAlign = "center";
      ctx.fillText("Isolated entities (no relations)", 0, this.isolatedDividerY - 8);
      ctx.restore();
    }

    // Determine focus neighborhood for dimming
    const focusNode = this.hoverNode || this.selectedNode;
    const focusEdge = !focusNode ? this.hoverEdge || this.selectedEdge : null;
    const hasSearch = this.searchMatchIds !== null;

    const isNodeHighlighted = (n) => {
      if (focusNode) {
        return n.id === focusNode.id || this.adj.get(focusNode.id)?.has(n.id);
      }
      if (focusEdge) {
        return n.id === focusEdge.from_entity_id || n.id === focusEdge.to_entity_id;
      }
      if (hasSearch) {
        return this.searchMatchIds.has(n.id);
      }
      return true;
    };

    const isEdgeHighlighted = (e) => {
      if (focusNode) {
        return e.from_entity_id === focusNode.id || e.to_entity_id === focusNode.id;
      }
      if (focusEdge) {
        return e.id === focusEdge.id;
      }
      if (hasSearch) {
        return this.searchMatchIds.has(e.from_entity_id) || this.searchMatchIds.has(e.to_entity_id);
      }
      return true;
    };

    // Draw edges (dimmed first, highlighted on top)
    const dimmedEdges = [];
    const litEdges = [];
    for (const e of this.edges) {
      if (isEdgeHighlighted(e)) litEdges.push(e);
      else dimmedEdges.push(e);
    }

    for (const e of dimmedEdges) this._drawEdge(ctx, e, isDark, false);
    for (const e of litEdges) this._drawEdge(ctx, e, isDark, true, Boolean(focusNode || focusEdge));

    // Draw nodes (dimmed first, highlighted on top)
    const visible = this._visibleNodes();
    const dimmedNodes = [];
    const litNodes = [];
    for (const n of visible) {
      if (isNodeHighlighted(n)) litNodes.push(n);
      else dimmedNodes.push(n);
    }

    for (const n of dimmedNodes) this._drawNode(ctx, n, isDark, false);
    for (const n of litNodes) this._drawNode(ctx, n, isDark, true);

    ctx.restore();

    // Labels last, in screen space: above every edge and node, at a fixed readable size.
    this._drawLabels(ctx, isDark, visible, isNodeHighlighted, Boolean(focusNode || focusEdge || hasSearch));
  }

  _toScreen(wx, wy) {
    return {
      x: this.w / 2 + this.transform.x + wx * this.transform.scale,
      y: this.h / 2 + this.transform.y + wy * this.transform.scale,
    };
  }

  /**
   * Node and cluster labels drawn in screen pixels (constant size whatever the zoom).
   * Greedy decluttering: cluster titles first, then the active node, highlighted nodes and
   * nodes by degree; a label that would overlap one already placed is skipped (hover or
   * zoom in to reveal it).
   */
  _drawLabels(ctx, isDark, visible, isNodeHighlighted, focusActive) {
    const scale = this.transform.scale;
    const placed = [];
    const overlaps = (r) =>
      placed.some((p) => r.x < p.x + p.w && r.x + r.w > p.x && r.y < p.y + p.h && r.y + r.h > p.y);
    ctx.save();
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";

    if (this.layoutMode === "circles" && this.clusterHulls.length) {
      ctx.font = HULL_LABEL_FONT;
      for (const h of this.clusterHulls) {
        const col = CIRCLE_COLORS[h.circle] || "#94a3b8";
        const text = `${h.circle} (${h.count})`;
        const top = this._toScreen(h.cx, h.cy - h.r);
        const tw = ctx.measureText(text).width;
        const r = { x: top.x - tw / 2 - 8, y: top.y - HULL_LABEL_H, w: tw + 16, h: HULL_LABEL_H - 2 };
        ctx.globalAlpha = 0.95;
        ctx.fillStyle = isDark ? "rgba(10, 13, 19, 0.78)" : "rgba(255, 255, 255, 0.9)";
        ctx.beginPath();
        ctx.roundRect(r.x, r.y, r.w, r.h, 6);
        ctx.fill();
        ctx.fillStyle = col;
        ctx.fillText(text, top.x, r.y + r.h / 2 + 0.5);
        placed.push(r);
      }
    }

    const active = new Set([this.hoverNode, this.selectedNode].filter(Boolean));
    const degree = (n) => this.adj.get(n.id)?.size || 0;
    const ordered = [...visible].sort((a, b) => {
      const ka = (active.has(a) ? 4 : 0) + (isNodeHighlighted(a) ? 2 : 0);
      const kb = (active.has(b) ? 4 : 0) + (isNodeHighlighted(b) ? 2 : 0);
      return kb - ka || degree(b) - degree(a) || (a.name || "").localeCompare(b.name || "");
    });
    // Node discs are obstacles too: a label may not hide another node.
    const discs = visible.map((n) => {
      const c = this._toScreen(n.x, n.y);
      return { n, x: c.x, y: c.y, r: (n.radius + 5) * scale + 1 };
    });
    const hitsDisc = (r, self) =>
      discs.some((d) => {
        if (d.n === self) return false;
        const nx = Math.max(r.x, Math.min(d.x, r.x + r.w));
        const ny = Math.max(r.y, Math.min(d.y, r.y + r.h));
        return (nx - d.x) ** 2 + (ny - d.y) ** 2 < d.r * d.r;
      });
    for (const n of ordered) {
      const isActive = active.has(n);
      const lit = isNodeHighlighted(n);
      if (focusActive && !lit) continue;
      const label = n.name || "";
      if (!label) continue;
      ctx.font = isActive ? LABEL_FONT_ACTIVE : LABEL_FONT;
      const tw = ctx.measureText(label).width;
      const c = this._toScreen(n.x, n.y);
      const ring = (n.radius + 6) * scale;
      const w = tw + LABEL_PAD_X * 2;
      // Candidate slots: below, above, right, left of the node.
      const slots = [
        { x: c.x - w / 2, y: c.y + ring + LABEL_GAP },
        { x: c.x - w / 2, y: c.y - ring - LABEL_GAP - LABEL_H },
        { x: c.x + ring + LABEL_GAP, y: c.y - LABEL_H / 2 },
        { x: c.x - ring - LABEL_GAP - w, y: c.y - LABEL_H / 2 },
      ].map((p) => ({ x: p.x, y: p.y, w, h: LABEL_H }));
      let r = slots.find((cand) => !overlaps(cand) && !hitsDisc(cand, n));
      if (!r && isActive) r = slots[0];
      if (!r) continue;
      if (r.x > this.w || r.x + r.w < 0 || r.y > this.h || r.y + r.h < 0) continue;
      const cy = r.y + LABEL_H / 2;
      placed.push(r);
      ctx.globalAlpha = 1;
      ctx.fillStyle = isDark ? "rgba(10, 13, 19, 0.84)" : "rgba(255, 255, 255, 0.92)";
      ctx.beginPath();
      ctx.roundRect(r.x, r.y, r.w, r.h, 5);
      ctx.fill();
      if (isActive) {
        ctx.strokeStyle = CIRCLE_COLORS[(n.circles || [DEFAULT_CIRCLE])[0]] || "#38bdf8";
        ctx.lineWidth = 1;
        ctx.stroke();
      }
      ctx.fillStyle = isDark ? "#eef2f7" : "#0f172a";
      ctx.fillText(label, r.x + r.w / 2, cy + 0.5);
    }
    ctx.restore();
  }

  _drawBackgroundGrid(ctx, isDark) {
    const step = 28 * this.transform.scale;
    if (step < 14) return;
    const ox = ((this.w / 2 + this.transform.x) % step + step) % step;
    const oy = ((this.h / 2 + this.transform.y) % step + step) % step;
    ctx.save();
    ctx.fillStyle = isDark ? "rgba(148,163,184,0.09)" : "rgba(15,23,42,0.08)";
    for (let x = ox; x < this.w; x += step) {
      for (let y = oy; y < this.h; y += step) {
        ctx.fillRect(x - 0.7, y - 0.7, 1.4, 1.4);
      }
    }
    ctx.restore();
  }

  _drawEdge(ctx, e, isDark, highlighted, isFocusActive = false) {
    const a = this.byId.get(e.from_entity_id);
    const b = this.byId.get(e.to_entity_id);
    if (!a || !b) return;

    const circles = e.circles || [DEFAULT_CIRCLE];
    const cp = e._cp;
    const dx = b.x - a.x;
    const dy = b.y - a.y;
    const len = Math.hypot(dx, dy) || 1;
    const nx = -dy / len;
    const ny = dx / len;
    const isSelected = e === this.selectedEdge || e === this.hoverEdge;

    ctx.save();
    const baseAlpha = !highlighted ? 0.12 : isSelected || isFocusActive ? 0.92 : 0.68;

    circles.slice(0, 3).forEach((c, idx) => {
      const offset = circles.length > 1 ? (idx - (Math.min(3, circles.length) - 1) / 2) * 3.0 : 0;
      ctx.beginPath();
      ctx.moveTo(a.x + nx * offset, a.y + ny * offset);
      ctx.quadraticCurveTo(cp.x + nx * offset, cp.y + ny * offset, b.x + nx * offset, b.y + ny * offset);
      ctx.strokeStyle = CIRCLE_COLORS[c] || (isDark ? "#94a3b8" : "#475569");
      ctx.lineWidth = isSelected ? 2.8 : circles.length > 1 ? 1.9 : 1.7;
      ctx.globalAlpha = baseAlpha;
      ctx.stroke();
    });

    // Directional arrowhead at target boundary
    const tang = quadTangent(a.x, a.y, cp.x, cp.y, b.x, b.y, 0.98);
    const tLen = Math.hypot(tang.x, tang.y) || 1;
    const ux = tang.x / tLen;
    const uy = tang.y / tLen;
    const stopDist = b.radius + 7;
    const tipX = b.x - ux * stopDist;
    const tipY = b.y - uy * stopDist;
    const arrowLen = isSelected ? 8.5 : 7;
    const arrowW = 4.2;

    ctx.beginPath();
    ctx.moveTo(tipX, tipY);
    ctx.lineTo(tipX - ux * arrowLen - uy * arrowW, tipY - uy * arrowLen + ux * arrowW);
    ctx.lineTo(tipX - ux * arrowLen + uy * arrowW, tipY - uy * arrowLen - ux * arrowW);
    ctx.closePath();
    ctx.fillStyle = CIRCLE_COLORS[circles[0]] || (isDark ? "#94a3b8" : "#475569");
    ctx.globalAlpha = baseAlpha;
    ctx.fill();

    // Edge label (decluttered pill)
    const showLabel =
      this.edgeLabelMode === "always"
        ? highlighted
        : this.edgeLabelMode === "smart"
        ? highlighted && (isSelected || isFocusActive || this.transform.scale >= 1.15 || this.edges.length <= 14)
        : false;

    if (showLabel) {
      const mid = quadPoint(a.x, a.y, cp.x, cp.y, b.x, b.y, 0.5);
      const label = circles.length > 1 ? `${e.relation_type} · ${circles.join("+")}` : e.relation_type;
      ctx.globalAlpha = isSelected || isFocusActive ? 0.98 : 0.85;
      const k = Math.max(1, 1 / this.transform.scale); // keep >= 10px on screen when zoomed out
      ctx.font = `500 ${(10 * k).toFixed(2)}px JetBrains Mono, monospace`;
      const tw = ctx.measureText(label).width;
      const px = 5 * k;
      const ph = 15 * k;
      ctx.fillStyle = isDark ? "rgba(10, 13, 19, 0.86)" : "rgba(255, 255, 255, 0.92)";
      ctx.strokeStyle = isSelected
        ? CIRCLE_COLORS[circles[0]] || "#38bdf8"
        : isDark
        ? "rgba(255,255,255,0.12)"
        : "rgba(15,23,42,0.14)";
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.roundRect(mid.x - tw / 2 - px, mid.y - ph / 2, tw + px * 2, ph, 5);
      ctx.fill();
      ctx.stroke();

      ctx.fillStyle = isDark ? "#e2e8f0" : "#1e293b";
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      ctx.fillText(label, mid.x, mid.y + 0.5);
    }

    ctx.restore();
  }

  _drawNode(ctx, n, isDark, highlighted) {
    const circles = n.circles || [DEFAULT_CIRCLE];
    const shape = TYPE_SHAPES[n.entity_type] || "circle";
    const fill = TYPE_COLORS[n.entity_type] || "#94a3b8";
    const isActive = n === this.hoverNode || n === this.selectedNode;

    ctx.save();
    ctx.globalAlpha = highlighted ? 1 : 0.16;

    // Selection glow
    if (isActive) {
      ctx.beginPath();
      ctx.arc(n.x, n.y, n.radius + 9, 0, Math.PI * 2);
      ctx.fillStyle = CIRCLE_COLORS[circles[0]] || "#38bdf8";
      ctx.globalAlpha = highlighted ? 0.2 : 0.08;
      ctx.fill();
      ctx.globalAlpha = highlighted ? 1 : 0.16;
    }

    // Outer circle halo ring(s): encodes Circle membership
    const ringR = n.radius + 4.5;
    if (circles.length === 1) {
      ctx.beginPath();
      ctx.arc(n.x, n.y, ringR, 0, Math.PI * 2);
      ctx.strokeStyle = CIRCLE_COLORS[circles[0]] || "#94a3b8";
      ctx.lineWidth = isActive ? 2.8 : 2.1;
      ctx.stroke();
    } else {
      const count = Math.min(4, circles.length);
      const gap = 0.14;
      circles.slice(0, count).forEach((c, idx) => {
        const startA = (idx / count) * Math.PI * 2 - Math.PI / 2 + gap / 2;
        const endA = ((idx + 1) / count) * Math.PI * 2 - Math.PI / 2 - gap / 2;
        ctx.beginPath();
        ctx.arc(n.x, n.y, ringR, startA, endA);
        ctx.strokeStyle = CIRCLE_COLORS[c] || "#94a3b8";
        ctx.lineWidth = isActive ? 3.2 : 2.5;
        ctx.lineCap = "round";
        ctx.stroke();
      });
    }

    // Main node shape: encodes Entity Type
    traceNodeShape(ctx, shape, n.x, n.y, n.radius);
    ctx.fillStyle = fill;
    ctx.fill();
    ctx.lineWidth = isActive ? 2.4 : 1.4;
    ctx.strokeStyle = isDark ? "#0a0d13" : "#ffffff";
    ctx.stroke();

    // Inner subtle initial for larger nodes
    if (n.radius >= 12) {
      const ch = (n.name || "?").trim().charAt(0).toUpperCase();
      ctx.font = `700 ${Math.round(n.radius * 0.76)}px Inter, sans-serif`;
      ctx.fillStyle = "#081018";
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      ctx.fillText(ch, n.x, n.y + 0.5);
    }

    // Pin indicator dot if user manually dragged this node
    if (n.pinned) {
      ctx.beginPath();
      ctx.arc(n.x + n.radius * 0.75, n.y - n.radius * 0.75, 3, 0, Math.PI * 2);
      ctx.fillStyle = "#fbbf24";
      ctx.fill();
    }

    ctx.restore();
  }
}
