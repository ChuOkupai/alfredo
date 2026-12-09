import { CIRCLE_COLORS, TYPE_COLORS, TYPE_SHAPES, EntityGraph } from "./graph.js";

const state = {
  view: "overview",
  meta: null,
  q: "",
  circle: "all",
  sensitivity: "all",
  includeHistorical: false,
  explorerReqId: 0,
  auditAgent: "",
  auditProfile: "",
  auditAction: "",
  auditHitl: "", // "" | "any" | "approved" | "denied"
  auditShowSystem: false,
  auditOptions: { agents: [], profiles: [], actions: [] },
  systemAgents: ["studio-ui", "alfredo-demo-seed", "demo-tour-reference"],
  graphCircles: new Set(), // empty = all circles
  graphLayout: "planar",
  graphEdgeLabels: "smart",
  graphShowIsolated: true,
  graphExpanded: false,
  graphLegendOpen: false,
  graphSearch: "",
  graphData: null,
  selectedGraphNode: null,
  graph: null,
};

const el = {
  content: document.getElementById("content"),
  nav: document.getElementById("nav"),
  sidebar: document.getElementById("sidebar"),
  sidebarBackdrop: document.getElementById("sidebarBackdrop"),
  menuBtn: document.getElementById("menuBtn"),
  sidebarMeta: document.getElementById("sidebarMeta"),
  search: document.getElementById("searchInput"),
  explorerFilters: document.getElementById("explorerFilters"),
  circleFilter: document.getElementById("circleFilter"),
  sensFilter: document.getElementById("sensFilter"),
  histToggle: document.getElementById("histToggle"),
  themeBtn: document.getElementById("themeBtn"),
  newFactBtn: document.getElementById("newFactBtn"),
  backupBtn: document.getElementById("backupBtn"),
  drawer: document.getElementById("drawer"),
  backdrop: document.getElementById("backdrop"),
  drawerTitle: document.getElementById("drawerTitle"),
  drawerBody: document.getElementById("drawerBody"),
  closeDrawer: document.getElementById("closeDrawer"),
};

const esc = (s) =>
  String(s || "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");

function showToast(message, type = "info") {
  let stack = document.getElementById("toastStack");
  if (!stack) {
    stack = document.createElement("div");
    stack.id = "toastStack";
    stack.className = "toast-stack";
    document.body.appendChild(stack);
  }
  const t = document.createElement("div");
  t.className = `toast ${type}`;
  t.textContent = message;
  stack.appendChild(t);
  setTimeout(() => t.remove(), 3400);
}

async function withLoading(btn, fn, label = "Saving…") {
  if (!btn || btn.disabled) return;
  const origText = btn.textContent;
  btn.disabled = true;
  btn.classList.add("is-loading");
  btn.textContent = label;
  try {
    return await fn();
  } finally {
    btn.disabled = false;
    btn.classList.remove("is-loading");
    btn.textContent = origText;
  }
}

function openSidebar() {
  el.sidebar.classList.add("open");
  el.sidebarBackdrop.classList.add("open");
  el.menuBtn.setAttribute("aria-expanded", "true");
}

function closeSidebar() {
  el.sidebar.classList.remove("open");
  el.sidebarBackdrop.classList.remove("open");
  el.menuBtn.setAttribute("aria-expanded", "false");
}

function toggleSidebar() {
  if (el.sidebar.classList.contains("open")) closeSidebar();
  else openSidebar();
}

function syncTopbarFilters() {
  el.explorerFilters.classList.toggle("hidden", state.view !== "explorer");
}

async function api(path, opts = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...opts,
  });
  if (res.status === 401) {
    showToast("Session expired: open the URL printed by `alfredo ui` again.", "err");
    throw new Error("Authentication required");
  }
  if (!res.ok) {
    const txt = await res.text();
    showToast(`API error: ${txt.slice(0, 140)}`, "err");
    throw new Error(txt);
  }
  return res.json();
}

async function loadMeta() {
  state.meta = await api("/api/meta");
  const s = state.meta.stats;
  el.sidebarMeta.innerHTML = `
    <div>DB: SQLCipher (AES-256)</div>
    <div>Embed: ${esc(s.embedding_backend)}</div>
    <div>Facts: ${s.active_facts} active / ${s.historical_facts} hist</div>
    <div>Entities: ${s.entities} · Ep: ${s.episodes}</div>
  `;
  const cur = el.circleFilter.value || "all";
  el.circleFilter.innerHTML =
    `<option value="all">All circles</option>` +
    state.meta.circles.map((c) => `<option value="${c}">${c}</option>`).join("");
  el.circleFilter.value = cur;
}

function closeDrawer() {
  el.drawer.classList.remove("open");
  el.backdrop.classList.remove("open");
}

function openDrawer() {
  // The drawer sits below the top bar so search and filters stay visible and usable.
  const topbar = document.querySelector(".topbar");
  if (topbar && window.innerWidth > 900) {
    document.documentElement.style.setProperty("--topbar-h", `${topbar.offsetHeight}px`);
  } else {
    document.documentElement.style.removeProperty("--topbar-h");
  }
  el.drawer.classList.add("open");
  el.backdrop.classList.add("open");
}

function openFactEditor(fact = null) {
  const isNew = !fact;
  el.drawerTitle.textContent = isNew ? "New Fact" : `Edit Fact · ${fact.id}`;
  const circles = state.meta.circles;
  const sensList = state.meta.sensitivities;

  el.drawerBody.innerHTML = `
    <div class="field">
      <label>Title</label>
      <input class="input" id="fTitle" value="${esc(fact?.title || "")}" placeholder="Short descriptive title" />
    </div>
    <div class="field">
      <label>Content</label>
      <textarea id="fContent" placeholder="Fact content (clear, atomic statement)">${esc(fact?.content || "")}</textarea>
    </div>
    <div class="row-2">
      <div class="field">
        <label>Circle</label>
        <select class="select" id="fCircle">
          ${circles.map((c) => `<option value="${c}" ${(fact?.circle || state.meta.default_circle) === c ? "selected" : ""}>${c}</option>`).join("")}
        </select>
      </div>
      <div class="field">
        <label>Sensitivity</label>
        <select class="select" id="fSens">
          ${sensList.map((s) => `<option value="${s}" ${(fact?.sensitivity || "private") === s ? "selected" : ""}>${s}</option>`).join("")}
        </select>
      </div>
    </div>
    <div class="row-2">
      <div class="field">
        <label>Category</label>
        <input class="input" id="fCat" value="${esc(fact?.category || "general")}" />
      </div>
      <div class="field" style="justify-content:flex-end;">
        <label class="check-label" style="padding:8px 0;">
          <input type="checkbox" id="fCore" ${fact?.is_core ? "checked" : ""} />
          <span>Core Memory (short-term pinned)</span>
        </label>
      </div>
    </div>
    <div style="display:flex;gap:8px;flex-wrap:wrap;margin-top:6px;">
      <button class="btn btn-primary" id="saveFactBtn">${isNew ? "Create Fact" : "Save Direct Edit"}</button>
      ${!isNew ? `<button class="btn" id="supersedeBtn">Bi-Temporal Supersede</button>` : ""}
      ${!isNew ? `<button class="btn btn-danger" id="deleteFactBtn" style="margin-left:auto;">Delete</button>` : ""}
    </div>
    ${
      !isNew
        ? `<dl class="drawer-meta">
             <dt>Source agent</dt><dd>${esc(fact.source_agent || "unknown")}${fact.source_agent_inferred ? ` <span class="inferred">(from audit log)</span>` : ""}</dd>
             <dt>Valid from</dt><dd>${esc(fact.valid_from || "-")}</dd>
             <dt>Valid until</dt><dd>${esc(fact.valid_until || "active")}</dd>
             <dt>Recorded at</dt><dd>${esc(fact.recorded_at || "-")}</dd>
             ${fact.entity_name ? `<dt>Entity</dt><dd>${esc(fact.entity_name)}</dd>` : ""}
           </dl>`
        : ""
    }
  `;

  const saveFactBtn = document.getElementById("saveFactBtn");
  saveFactBtn.addEventListener("click", () =>
    withLoading(saveFactBtn, async () => {
      const body = {
        title: document.getElementById("fTitle").value,
        content: document.getElementById("fContent").value,
        circle: document.getElementById("fCircle").value,
        sensitivity: document.getElementById("fSens").value,
        category: document.getElementById("fCat").value,
        is_core: document.getElementById("fCore").checked,
      };
      if (!body.content.trim()) {
        showToast("Fact content is required.", "err");
        return;
      }
      if (isNew) {
        await api("/api/facts", { method: "POST", body: JSON.stringify(body) });
        showToast("Fact created", "ok");
      } else {
        await api(`/api/facts/${fact.id}`, { method: "PATCH", body: JSON.stringify(body) });
        showToast("Fact updated", "ok");
      }
      closeDrawer();
      await loadMeta();
      render();
    })
  );

  if (!isNew) {
    const supersedeBtn = document.getElementById("supersedeBtn");
    supersedeBtn.addEventListener("click", () =>
      withLoading(supersedeBtn, async () => {
        const newContent = document.getElementById("fContent").value;
        const newTitle = document.getElementById("fTitle").value;
        if (!newContent.trim()) {
          showToast("Updated content is required to supersede.", "err");
          return;
        }
        await api(`/api/facts/${fact.id}/supersede`, {
          method: "POST",
          body: JSON.stringify({ new_content: newContent, new_title: newTitle }),
        });
        showToast("Fact superseded", "ok");
        closeDrawer();
        await loadMeta();
        render();
      })
    );
    const deleteFactBtn = document.getElementById("deleteFactBtn");
    deleteFactBtn.addEventListener("click", () => {
      if (!confirm("Delete this fact permanently?")) return;
      withLoading(deleteFactBtn, async () => {
        await api(`/api/facts/${fact.id}`, { method: "DELETE" });
        showToast("Fact deleted", "ok");
        closeDrawer();
        await loadMeta();
        render();
      });
    });
  }

  openDrawer();
}

function openEpisodeReader(ep) {
  if (!ep) return;
  const sensClass = ep.sensitivity === "sensitive" ? "badge-sensitive" : ep.sensitivity === "secret" ? "badge-secret" : "";
  const occurred = (ep.occurred_at || ep.recorded_at || "").replace("T", " ").slice(0, 19);
  el.drawerTitle.textContent = ep.title || "Journal Episode";
  el.drawerBody.innerHTML = `
    <div class="badges">
      <span class="badge">${esc(ep.circle || "journal")}</span>
      <span class="badge ${sensClass}">${esc(ep.sensitivity || "private")}</span>
      ${ep.mood ? `<span class="badge badge-core">mood ${esc(ep.mood)}/5</span>` : ""}
      ${ep.energy ? `<span class="badge">energy ${esc(ep.energy)}/5</span>` : ""}
    </div>
    <div class="episode-content">${esc(ep.content || "")}</div>
    <dl class="drawer-meta">
      <dt>Occurred at</dt><dd>${esc(occurred || "-")}</dd>
      <dt>Source agent</dt><dd>${esc(ep.source_agent || "unknown")}${ep.source_agent_inferred ? ` <span class="inferred">(from audit log)</span>` : ""}</dd>
      ${ep.id ? `<dt>Id</dt><dd>${esc(ep.id)}</dd>` : ""}
    </dl>
  `;
  openDrawer();
}

function openEpisodeEditor() {
  el.drawerTitle.textContent = "New Journal Episode";
  const circles = state.meta.circles;
  const sensList = state.meta.sensitivities;
  const defaultCircle = state.meta.journal_circle || (circles.includes("journal") ? "journal" : state.meta.default_circle || circles[0]);
  const scoreOpts = [1, 2, 3, 4, 5].map((n) => `<option value="${n}">${n} / 5</option>`).join("");

  el.drawerBody.innerHTML = `
    <div class="field">
      <label>Title</label>
      <input class="input" id="epTitle" placeholder="Short title for this entry" />
    </div>
    <div class="field">
      <label>Content</label>
      <textarea id="epContent" style="min-height:170px;" placeholder="Write your journal entry, reflections, or event notes…"></textarea>
    </div>
    <div class="row-2">
      <div class="field">
        <label>Mood (1–5)</label>
        <select class="select" id="epMood">
          <option value="">Not set</option>
          ${scoreOpts}
        </select>
      </div>
      <div class="field">
        <label>Energy (1–5)</label>
        <select class="select" id="epEnergy">
          <option value="">Not set</option>
          ${scoreOpts}
        </select>
      </div>
    </div>
    <div class="row-2">
      <div class="field">
        <label>Circle</label>
        <select class="select" id="epCircle">
          ${circles.map((c) => `<option value="${c}" ${c === defaultCircle ? "selected" : ""}>${c}</option>`).join("")}
        </select>
      </div>
      <div class="field">
        <label>Sensitivity</label>
        <select class="select" id="epSens">
          ${sensList.map((s) => `<option value="${s}" ${s === "private" ? "selected" : ""}>${s}</option>`).join("")}
        </select>
      </div>
    </div>
    <button class="btn btn-primary" id="saveEpisodeBtn">Create Episode</button>
  `;

  const saveBtn = document.getElementById("saveEpisodeBtn");
  saveBtn.addEventListener("click", () =>
    withLoading(saveBtn, async () => {
      const title = document.getElementById("epTitle").value.trim();
      const content = document.getElementById("epContent").value.trim();
      if (!title || !content) {
        showToast("Title and content are required.", "err");
        return;
      }
      const moodVal = document.getElementById("epMood").value;
      const energyVal = document.getElementById("epEnergy").value;
      const body = {
        title,
        content,
        circle: document.getElementById("epCircle").value,
        sensitivity: document.getElementById("epSens").value,
      };
      if (moodVal) body.mood = Number(moodVal);
      if (energyVal) body.energy = Number(energyVal);
      await api("/api/episodes", { method: "POST", body: JSON.stringify(body) });
      showToast("Journal episode saved", "ok");
      closeDrawer();
      await loadMeta();
      render();
    })
  );

  openDrawer();
}

async function renderOverview() {
  const s = state.meta.stats;
  const maxC = Math.max(1, ...s.circles.map((c) => c.count));
  const { items: recentFacts } = await api("/api/facts");

  el.content.innerHTML = `
    <div class="kpi-grid">
      <button type="button" class="kpi kpi-btn" data-kpi="active_facts"><div class="kpi-label">Active Facts</div><div class="kpi-val">${s.active_facts}</div></button>
      <button type="button" class="kpi kpi-btn" data-kpi="historical_facts"><div class="kpi-label">Historical (Superseded)</div><div class="kpi-val">${s.historical_facts}</div></button>
      <button type="button" class="kpi kpi-btn" data-kpi="entities"><div class="kpi-label">Entities</div><div class="kpi-val">${s.entities}</div></button>
      <button type="button" class="kpi kpi-btn" data-kpi="relations"><div class="kpi-label">Relations</div><div class="kpi-val">${s.relations}</div></button>
      <button type="button" class="kpi kpi-btn" data-kpi="episodes"><div class="kpi-label">Journal Episodes</div><div class="kpi-val">${s.episodes}</div></button>
      <button type="button" class="kpi kpi-btn" data-kpi="audit_events" title="Events recorded for agents. System events (Studio reads, demo seed) are counted apart."><div class="kpi-label">Agent Audit Events</div><div class="kpi-val">${s.agent_audit_events ?? s.audit_events}${s.system_audit_events ? `<span class="kpi-hint">(+${s.system_audit_events} system)</span>` : ""}</div></button>
    </div>

    <div class="panel">
      <div class="panel-title"><span>Memory by Circle</span><span class="mono">${s.circles.length} active</span></div>
      <div class="circle-bars">
        ${s.circles
          .map(
            (c) => `
          <div class="circle-row" tabindex="0" role="button" data-jump-circle="${esc(c.circle)}">
            <span class="mono">${esc(c.circle)}</span>
            <div class="track"><div class="fill" style="width:${Math.round((c.count / maxC) * 100)}%"></div></div>
            <span class="mono" style="text-align:right;">${c.count}</span>
          </div>`
          )
          .join("")}
      </div>
    </div>

    <div class="panel">
      <div class="panel-title"><span>Pinned Core & Recent Facts</span></div>
      <div class="card-grid" id="ovCards"></div>
    </div>
  `;

  renderFactCards(document.getElementById("ovCards"), recentFacts.slice(0, 12));

  el.content.querySelectorAll("[data-kpi]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const kpi = btn.dataset.kpi;
      if (kpi === "active_facts") {
        state.includeHistorical = false;
        el.histToggle.checked = false;
        switchView("explorer");
      } else if (kpi === "historical_facts") {
        state.includeHistorical = true;
        el.histToggle.checked = true;
        switchView("explorer");
      } else if (kpi === "entities" || kpi === "relations") {
        switchView("graph");
      } else if (kpi === "episodes") {
        switchView("timeline");
      } else if (kpi === "audit_events") {
        switchView("audit");
      }
    });
  });

  el.content.querySelectorAll("[data-jump-circle]").forEach((row) => {
    const jump = () => {
      state.circle = row.dataset.jumpCircle;
      el.circleFilter.value = state.circle;
      switchView("explorer");
    };
    row.addEventListener("click", jump);
    row.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        jump();
      }
    });
  });
}

function renderFactCards(container, items) {
  if (!items.length) {
    container.innerHTML = `<div class="empty">No matching memories.</div>`;
    return;
  }
  container.innerHTML = items
    .map((f) => {
      const isHist = Boolean(f.valid_until || f.superseded_by);
      const isEp = f.item_type === "episode";
      const sensClass = f.sensitivity === "sensitive" ? "badge-sensitive" : f.sensitivity === "secret" ? "badge-secret" : "";
      return `
        <div class="fact-card ${isHist ? "historical" : ""}" tabindex="0" role="button" data-fid="${esc(f.id)}">
          <div class="badges">
            <span class="badge">${esc(f.circle)}</span>
            <span class="badge ${sensClass}">${esc(f.sensitivity)}</span>
            ${isEp ? `<span class="badge badge-core">EPISODE</span>` : ""}
            ${f.is_core ? `<span class="badge badge-core">CORE</span>` : ""}
            ${isHist ? `<span class="badge">HISTORICAL</span>` : ""}
            ${f.score !== undefined ? `<span class="badge">score ${f.score}</span>` : ""}
          </div>
          <div class="fact-title">${esc(f.title || f.entity_name || f.category)}</div>
          <div class="fact-body">${esc(f.content)}</div>
          <div class="fact-foot">
            <span>${esc((f.valid_from || f.occurred_at || "").slice(0, 10))}</span>
            <span>${esc(f.source_agent || f.item_type || "")}</span>
          </div>
        </div>
      `;
    })
    .join("");

  const byId = new Map(items.map((x) => [x.id, x]));
  container.querySelectorAll("[data-fid]").forEach((card) => {
    const open = () => {
      const f = byId.get(card.dataset.fid);
      if (!f) return;
      if (f.item_type === "episode") openEpisodeReader(f);
      else openFactEditor(f);
    };
    card.addEventListener("click", open);
    card.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        open();
      }
    });
  });
}

async function renderExplorer() {
  const reqId = ++state.explorerReqId;
  const hasFilters = Boolean(
    state.q.trim() || state.circle !== "all" || state.sensitivity !== "all" || state.includeHistorical
  );

  el.content.innerHTML = `
    <div class="explorer-bar">
      <div class="explorer-bar-left">
        <span class="loading-inline"><span class="loading-dot"></span>Searching memory…</span>
      </div>
    </div>
    <div class="card-grid" id="expGrid"></div>
  `;

  const params = new URLSearchParams({
    q: state.q,
    circle: state.circle,
    sensitivity: state.sensitivity,
    include_historical: String(state.includeHistorical),
  });
  const data = await api(`/api/facts?${params.toString()}`);
  if (reqId !== state.explorerReqId || state.view !== "explorer") return;

  el.content.innerHTML = `
    <div class="explorer-bar">
      <div class="explorer-bar-left">
        <strong>${data.items.length} result${data.items.length === 1 ? "" : "s"} <span class="mono" style="color:var(--muted);">(${esc(data.mode)})</span></strong>
        ${hasFilters ? `<button class="btn btn-sm" id="clearFiltersBtn">Clear filters</button>` : ""}
      </div>
    </div>
    <div class="card-grid" id="expGrid"></div>
  `;
  renderFactCards(document.getElementById("expGrid"), data.items);

  document.getElementById("clearFiltersBtn")?.addEventListener("click", () => {
    state.q = "";
    state.circle = "all";
    state.sensitivity = "all";
    state.includeHistorical = false;
    el.search.value = "";
    el.circleFilter.value = "all";
    el.sensFilter.value = "all";
    el.histToggle.checked = false;
    renderExplorer();
  });
}

function openEntityModal(entity = null) {
  const isEdit = Boolean(entity);
  const existingCircles = new Set(isEdit ? entity.circles || [entity.circle || state.meta.default_circle] : [state.meta.default_circle]);
  el.drawerTitle.textContent = isEdit ? `Edit Entity · ${entity.name}` : "New Entity (Multi-Circle)";
  el.drawerBody.innerHTML = `
    <div class="field"><label>Name</label><input class="input" id="eName" value="${esc(entity?.name || "")}" placeholder="e.g. Alice, Acme Launch, Springfield…" /></div>
    <div class="row-2">
      <div class="field">
        <label>Type</label>
        <select class="select" id="eType">
          ${state.meta.entity_types
            .map((t) => `<option value="${t}" ${(entity?.entity_type || "person") === t ? "selected" : ""}>${t}</option>`)
            .join("")}
        </select>
      </div>
      <div class="field">
        <label>Sensitivity</label>
        <select class="select" id="eSens">
          ${state.meta.sensitivities
            .map((s) => `<option value="${s}" ${(entity?.sensitivity || "private") === s ? "selected" : ""}>${s}</option>`)
            .join("")}
        </select>
      </div>
    </div>
    <div class="field">
      <label>Circles (select one or more, e.g. pro + friends)</label>
      <div class="circle-pills" id="eCircles">
        ${state.meta.circles
          .map(
            (c) => `<label class="circle-pill"><input type="checkbox" value="${c}" ${existingCircles.has(c) ? "checked" : ""} /> <span class="cdot" style="background:${CIRCLE_COLORS[c] || "#94a3b8"}"></span>${c}</label>`
          )
          .join("")}
      </div>
    </div>
    <div class="field"><label>Summary</label><textarea id="eSummary" placeholder="Who or what is this entity?">${esc(entity?.summary || "")}</textarea></div>
    <button class="btn btn-primary" id="saveEntityBtn">${isEdit ? "Save Changes" : "Create Entity"}</button>
  `;
  const saveEntityBtn = document.getElementById("saveEntityBtn");
  saveEntityBtn.addEventListener("click", () =>
    withLoading(saveEntityBtn, async () => {
      const circles = [...document.querySelectorAll("#eCircles input:checked")].map((i) => i.value);
      const name = document.getElementById("eName").value.trim();
      if (!name) {
        showToast("Entity name is required.", "err");
        return;
      }
      const payload = {
        name,
        entity_type: document.getElementById("eType").value,
        summary: document.getElementById("eSummary").value,
        circles: circles.length ? circles : [state.meta.default_circle],
        sensitivity: document.getElementById("eSens").value,
      };
      if (isEdit) {
        await api(`/api/entities/${entity.id}`, {
          method: "PATCH",
          body: JSON.stringify(payload),
        });
        state.selectedGraphNode = { id: entity.id };
        showToast("Entity updated", "ok");
      } else {
        await api("/api/entities", {
          method: "POST",
          body: JSON.stringify(payload),
        });
        showToast("Entity created", "ok");
      }
      closeDrawer();
      await loadMeta();
      render();
    })
  );
  openDrawer();
}

function openEntityMergeModal(sourceNode, allNodes) {
  const candidates = allNodes
    .filter((n) => n.id !== sourceNode.id)
    .sort((a, b) => (a.name || "").localeCompare(b.name || ""));
  if (!candidates.length) {
    showToast("No other entities available to merge into.", "err");
    return;
  }

  el.drawerTitle.textContent = `Merge Entity · ${sourceNode.name}`;
  el.drawerBody.innerHTML = `
    <div class="merge-notice">
      All facts and relations linked to <strong>${esc(sourceNode.name)}</strong> will be transferred to the target entity below, and <strong>${esc(sourceNode.name)}</strong> will be removed.
    </div>
    <div class="field">
      <label>Target Entity (kept)</label>
      <select class="select" id="mergeTargetSelect">
        ${candidates
          .map((n) => `<option value="${esc(n.id)}">${esc(n.name)} (${esc(n.entity_type)})</option>`)
          .join("")}
      </select>
    </div>
    <button class="btn btn-primary" id="confirmMergeBtn">Merge Entities</button>
  `;

  const confirmMergeBtn = document.getElementById("confirmMergeBtn");
  confirmMergeBtn.addEventListener("click", () => {
    const targetId = document.getElementById("mergeTargetSelect").value;
    const targetNode = candidates.find((n) => n.id === targetId);
    const targetName = targetNode ? targetNode.name : targetId;
    if (
      !confirm(
        `Merge "${sourceNode.name}" into "${targetName}"? All facts and relations will be transferred and "${sourceNode.name}" will be removed.`
      )
    ) {
      return;
    }
    withLoading(confirmMergeBtn, async () => {
      await api("/api/entities/merge", {
        method: "POST",
        body: JSON.stringify({
          source_entity_id: sourceNode.id,
          target_entity_id: targetId,
        }),
      });
      state.selectedGraphNode = { id: targetId };
      closeDrawer();
      showToast(`Merged "${sourceNode.name}" into "${targetName}"`, "ok");
      await loadMeta();
      render();
    });
  });

  openDrawer();
}

function openRelationModal(nodes, fromEntityId = null) {
  el.drawerTitle.textContent = "Link Entities (Multi-Circle Relation)";
  el.drawerBody.innerHTML = `
    <div class="row-2">
      <div class="field">
        <label>From</label>
        <select class="select" id="rFrom">
          ${nodes.map((n) => `<option value="${n.id}" ${fromEntityId && n.id === fromEntityId ? "selected" : ""}>${esc(n.name)} (${n.entity_type})</option>`).join("")}
        </select>
      </div>
      <div class="field">
        <label>To</label>
        <select class="select" id="rTo">
          ${nodes
            .map((n, i) => {
              const sel = fromEntityId ? n.id !== fromEntityId && i === (nodes[0]?.id === fromEntityId ? 1 : 0) : i === 1;
              return `<option value="${n.id}" ${sel ? "selected" : ""}>${esc(n.name)} (${n.entity_type})</option>`;
            })
            .join("")}
        </select>
      </div>
    </div>
    <div class="field"><label>Relation type</label><input class="input" id="rType" placeholder="e.g. co_founder, friend_of, colleague, mentor…" /></div>
    <div class="field">
      <label>Circles (e.g. check both pro AND friends!)</label>
      <div class="circle-pills" id="rCircles">
        ${state.meta.circles
          .map(
            (c) => `<label class="circle-pill"><input type="checkbox" value="${c}" ${c === "pro" || c === "friends" ? "checked" : ""} /> <span class="cdot" style="background:${CIRCLE_COLORS[c] || "#94a3b8"}"></span>${c}</label>`
          )
          .join("")}
      </div>
    </div>
    <div class="field"><label>Context</label><textarea id="rContext" placeholder="How do they know each other?"></textarea></div>
    <button class="btn btn-primary" id="saveRelBtn">Create Relation</button>
  `;
  const saveRelBtn = document.getElementById("saveRelBtn");
  saveRelBtn.addEventListener("click", () =>
    withLoading(saveRelBtn, async () => {
      const circles = [...document.querySelectorAll("#rCircles input:checked")].map((i) => i.value);
      const relation_type = document.getElementById("rType").value.trim() || "related_to";
      const fromId = document.getElementById("rFrom").value;
      const toId = document.getElementById("rTo").value;
      if (fromId === toId) {
        showToast("Select two different entities to link.", "err");
        return;
      }
      await api("/api/relations", {
        method: "POST",
        body: JSON.stringify({
          from_entity_id: fromId,
          to_entity_id: toId,
          relation_type,
          context: document.getElementById("rContext").value,
          circles: circles.length ? circles : [state.meta.default_circle],
        }),
      });
      closeDrawer();
      showToast("Relation created", "ok");
      await loadMeta();
      render();
    })
  );
  openDrawer();
}

async function renderGraph() {
  if (state.graph) {
    state.graph.destroy();
    state.graph = null;
  }
  const data = await api("/api/graph");
  state.graphData = data;

  const activeCircles = state.graphCircles;
  let edges = data.edges;
  let nodes = data.nodes;
  if (activeCircles.size > 0) {
    edges = data.edges.filter((e) => (e.circles || [e.circle]).some((c) => activeCircles.has(c)));
    const keepIds = new Set();
    edges.forEach((e) => { keepIds.add(e.from_entity_id); keepIds.add(e.to_entity_id); });
    nodes = data.nodes.filter(
      (n) => keepIds.has(n.id) || (n.circles || [n.circle]).some((c) => activeCircles.has(c))
    );
  }

  const layouts = [
    { id: "planar", label: "Planar" },
    { id: "radial", label: "Radial" },
    { id: "hierarchical", label: "Hierarchy" },
    { id: "circles", label: "By Circle" },
  ];

  el.content.innerHTML = `
    <div class="circle-pills">
      <button class="circle-pill ${activeCircles.size === 0 ? "active" : ""}" data-gc="all" title="Show every circle">All (${data.nodes.length})</button>
      ${state.meta.circles
        .map(
          (c) => `<button class="circle-pill ${activeCircles.has(c) ? "active" : ""}" data-gc="${c}">
            <span class="cdot" style="background:${CIRCLE_COLORS[c] || "#94a3b8"}"></span>${c}
          </button>`
        )
        .join("")}
    </div>

    <div class="graph-toolbar">
      <div class="seg-group" id="layoutSeg" title="Graph layout algorithm">
        ${layouts
          .map((l) => `<button class="seg-btn ${state.graphLayout === l.id ? "active" : ""}" data-layout="${l.id}">${l.label}</button>`)
          .join("")}
      </div>

      <select class="select" id="edgeLabelMode" title="Edge label density" aria-label="Edge label density">
        <option value="smart" ${state.graphEdgeLabels === "smart" ? "selected" : ""}>Labels: Smart</option>
        <option value="always" ${state.graphEdgeLabels === "always" ? "selected" : ""}>Labels: Always</option>
        <option value="hidden" ${state.graphEdgeLabels === "hidden" ? "selected" : ""}>Labels: Hidden</option>
      </select>

      <label class="check-label" title="Show entities without relations">
        <input type="checkbox" id="showIsolatedToggle" ${state.graphShowIsolated ? "checked" : ""} />
        <span id="isolatedLabel">Show isolated</span>
      </label>

      <span class="toolbar-spacer"></span>
      <input type="search" class="input graph-search" id="graphSearchInput" value="${esc(state.graphSearch)}" placeholder="Find entity…" aria-label="Find entity in graph" />
      <button class="btn btn-sm" id="addEntityBtn">+ Entity</button>
      <button class="btn btn-sm btn-primary" id="addRelBtn">+ Relation</button>
    </div>

    <div class="graph-layout ${state.graphExpanded ? "expanded" : ""}" id="graphLayoutWrap">
      <div class="graph-box">
        <div class="graph-hud-tl">
          <span class="hud-pill" id="graphMetricsPill">Computing layout…</span>
        </div>
        <canvas id="graphCanvas"></canvas>
        <div class="graph-hud-bl">
          <button class="hud-btn" id="legendToggleBtn">Legend</button>
          <div class="legend-panel ${state.graphLegendOpen ? "" : "hidden"}" id="legendPanel">
            <div style="font-weight:600;color:var(--text);">Shapes = Entity Type · Outer ring & edges = Circles</div>
            <div class="legend-grid">
              ${Object.entries(TYPE_SHAPES)
                .map(
                  ([type, shape]) =>
                    `<span class="legend-item"><span class="shape-swatch ${shape}" style="background:${TYPE_COLORS[type] || "#94a3b8"}"></span>${type}</span>`
                )
                .join("")}
            </div>
          </div>
        </div>
        <div class="graph-hud-br">
          <button class="hud-btn" id="zoomInBtn" title="Zoom in" aria-label="Zoom in">+</button>
          <button class="hud-btn" id="zoomOutBtn" title="Zoom out" aria-label="Zoom out">−</button>
          <button class="hud-btn" id="fitGraphBtn" title="Fit graph to view" aria-label="Fit graph to view">Fit</button>
          <button class="hud-btn" id="relayoutBtn" title="Reset pinned nodes & recompute layout" aria-label="Recompute graph layout">Relayout</button>
          <button class="hud-btn" id="expandGraphBtn" title="Toggle fullscreen canvas" aria-label="Toggle side panel">${state.graphExpanded ? "Side panel" : "Expand"}</button>
        </div>
      </div>
      <div class="graph-side" id="graphInspector"></div>
    </div>
  `;

  const byId = new Map(data.nodes.map((n) => [n.id, n]));

  const renderEmptyInspector = () => {
    const box = document.getElementById("graphInspector");
    if (!box) return;
    box.innerHTML = `
      <div style="font-weight:600;">Circles & Relations Explorer</div>
      <div style="font-size:12px;color:var(--muted);line-height:1.55;">
        Click a <strong>node</strong> to inspect its circles, summary, and relations, or click an <strong>edge</strong> to inspect the link context.<br/><br/>
        • Drag any node to pin its position.<br/>
        • Double-click a node to zoom in, or empty space to fit.<br/>
        • Hover a node to focus its 1-hop neighborhood.
      </div>
    `;
  };

  const renderEdgeInspector = (edge) => {
    const box = document.getElementById("graphInspector");
    if (!box || !edge) return;
    const fromNode = byId.get(edge.from_entity_id);
    const toNode = byId.get(edge.to_entity_id);
    box.innerHTML = `
      <div class="badges">
        <span class="badge badge-core">relation</span>
        ${(edge.circles || [edge.circle])
          .map((c) => `<span class="badge"><span class="cdot" style="background:${CIRCLE_COLORS[c] || "#94a3b8"};margin-right:4px;"></span>${esc(c)}</span>`)
          .join("")}
      </div>
      <div style="font-size:15px;font-weight:700;">${esc(edge.relation_type)}</div>
      <div class="rel-card">
        <div style="font-size:11px;color:var(--muted);">From</div>
        <button class="rel-link" data-jump-node="${esc(edge.from_entity_id)}">${esc(fromNode?.name || edge.from_entity_id)}</button>
        <div style="font-size:11px;color:var(--muted);margin-top:4px;">To</div>
        <button class="rel-link" data-jump-node="${esc(edge.to_entity_id)}">${esc(toNode?.name || edge.to_entity_id)}</button>
      </div>
      <div style="font-size:12.5px;color:var(--muted);">${esc(edge.context || "No relation context recorded.")}</div>
      <button class="btn btn-danger" id="delSelectedEdgeBtn" style="margin-top:auto;">Delete Relation</button>
    `;
    box.querySelectorAll("[data-jump-node]").forEach((btn) => {
      btn.addEventListener("click", () => state.graph?.focusNode(btn.dataset.jumpNode, { select: true, zoom: true }));
    });
    document.getElementById("delSelectedEdgeBtn")?.addEventListener("click", async () => {
      if (!confirm(`Delete relation "${edge.relation_type}"?`)) return;
      await api(`/api/relations/${edge.id}`, { method: "DELETE" });
      showToast("Relation deleted", "ok");
      state.selectedGraphNode = null;
      await loadMeta();
      renderGraph();
    });
  };

  const renderInspector = (node) => {
    if (!node) {
      renderEmptyInspector();
      return;
    }
    const box = document.getElementById("graphInspector");
    if (!box) return;
    const rels = data.edges.filter((e) => e.from_entity_id === node.id || e.to_entity_id === node.id);
    box.innerHTML = `
      <div class="badges">
        <span class="badge badge-core">${esc(node.entity_type)}</span>
        ${(node.circles || [node.circle])
          .map((c) => `<span class="badge"><span class="cdot" style="background:${CIRCLE_COLORS[c] || "#94a3b8"};margin-right:4px;"></span>${esc(c)}</span>`)
          .join("")}
      </div>
      <div style="font-size:16px;font-weight:700;">${esc(node.name)}</div>
      <div style="font-size:12.5px;color:var(--muted);">${esc(node.summary || "No summary yet.")}</div>
      <div style="display:flex;gap:6px;flex-wrap:wrap;">
        <button class="btn" id="jumpNodeFacts" style="flex:1;">Facts (${node.fact_count || 0})</button>
        <button class="btn btn-primary" id="linkFromNodeBtn">+ Link</button>
      </div>
      <div class="inspector-actions">
        <button class="btn btn-sm" id="editNodeBtn" style="flex:1;">Edit</button>
        <button class="btn btn-sm" id="mergeNodeBtn" style="flex:1;" ${data.nodes.length < 2 ? "disabled" : ""}>Merge…</button>
        <button class="btn btn-sm btn-danger" id="deleteNodeBtn">Delete</button>
      </div>
      <div style="font-weight:600;margin-top:4px;">Relations (${rels.length})</div>
      ${
        rels.length
          ? rels
              .map((r) => {
                const isOut = r.from_entity_id === node.id;
                const otherId = isOut ? r.to_entity_id : r.from_entity_id;
                const other = byId.get(otherId);
                return `
                  <div class="rel-card">
                    <div style="display:flex;justify-content:space-between;align-items:center;gap:6px;">
                      <button class="rel-link" data-jump-node="${esc(otherId)}">
                        ${isOut ? `${esc(r.relation_type)} →` : `← ${esc(r.relation_type)}`} ${esc(other?.name || otherId)}
                      </button>
                      <button class="icon-btn" style="width:24px;height:24px;font-size:11px;flex-shrink:0;" data-del-rel="${r.id}" title="Delete relation" aria-label="Delete relation">✕</button>
                    </div>
                    <div class="badges">
                      ${(r.circles || [r.circle])
                        .map((c) => `<span class="badge"><span class="cdot" style="background:${CIRCLE_COLORS[c] || "#94a3b8"};margin-right:4px;"></span>${esc(c)}</span>`)
                        .join("")}
                    </div>
                    ${r.context ? `<div style="font-size:11.5px;color:var(--muted);">${esc(r.context)}</div>` : ""}
                  </div>`;
              })
              .join("")
          : `<div style="font-size:12px;color:var(--dim);">No relations yet. Click "+ Link" to connect this entity.</div>`
      }
    `;
    document.getElementById("jumpNodeFacts")?.addEventListener("click", () => {
      state.q = node.name;
      el.search.value = node.name;
      switchView("explorer");
    });
    document.getElementById("linkFromNodeBtn")?.addEventListener("click", () => {
      openRelationModal(data.nodes, node.id);
    });
    document.getElementById("editNodeBtn")?.addEventListener("click", () => {
      openEntityModal(node);
    });
    document.getElementById("mergeNodeBtn")?.addEventListener("click", () => {
      openEntityMergeModal(node, data.nodes);
    });
    const deleteNodeBtn = document.getElementById("deleteNodeBtn");
    deleteNodeBtn?.addEventListener("click", () => {
      if (!confirm(`Delete entity "${node.name}" permanently?`)) return;
      withLoading(deleteNodeBtn, async () => {
        await api(`/api/entities/${node.id}`, { method: "DELETE" });
        state.selectedGraphNode = null;
        showToast(`Entity "${node.name}" deleted`, "ok");
        await loadMeta();
        renderGraph();
      });
    });
    box.querySelectorAll("[data-jump-node]").forEach((btn) => {
      btn.addEventListener("click", () => state.graph?.focusNode(btn.dataset.jumpNode, { select: true, zoom: true }));
    });
    box.querySelectorAll("[data-del-rel]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        if (!confirm("Delete this relation?")) return;
        await api(`/api/relations/${btn.dataset.delRel}`, { method: "DELETE" });
        showToast("Relation deleted", "ok");
        await loadMeta();
        renderGraph();
      });
    });
  };

  renderEmptyInspector();

  const updateMetricsPill = (m) => {
    const pill = document.getElementById("graphMetricsPill");
    if (pill) {
      // Edge crossings only mean something for the planar layout: show them there, muted.
      const crossings = state.graphLayout === "planar" ? ` · ${m.crossings} crossing${m.crossings === 1 ? "" : "s"}` : "";
      pill.textContent = `${m.nodeCount} nodes · ${m.edgeCount} edges${crossings}`;
    }
    const isoLbl = document.getElementById("isolatedLabel");
    if (isoLbl) {
      isoLbl.textContent = `Show isolated (${m.isolatedCount})`;
    }
  };

  const canvas = document.getElementById("graphCanvas");
  state.graph = new EntityGraph(canvas, {
    onSelect: (node) => {
      state.selectedGraphNode = node;
      renderInspector(node);
    },
    onSelectEdge: (edge) => {
      state.selectedGraphNode = null;
      renderEdgeInspector(edge);
    },
    onMetrics: updateMetricsPill,
  });
  state.graph.layoutMode = state.graphLayout;
  state.graph.edgeLabelMode = state.graphEdgeLabels;
  state.graph.showIsolated = state.graphShowIsolated;
  state.graph.setData(nodes, edges);

  if (state.graphSearch) {
    state.graph.setSearchQuery(state.graphSearch);
  }
  if (state.selectedGraphNode) {
    const stillHere = nodes.find((n) => n.id === state.selectedGraphNode.id);
    if (stillHere) {
      state.graph.selectedNode = state.graph.byId.get(stillHere.id) || null;
      renderInspector(state.graph.selectedNode);
      state.graph.render();
    }
  }

  // Circle filter pills
  el.content.querySelectorAll("[data-gc]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const c = btn.dataset.gc;
      if (c === "all") state.graphCircles.clear();
      else if (state.graphCircles.has(c)) state.graphCircles.delete(c);
      else state.graphCircles.add(c);
      renderGraph();
    });
  });

  // Layout mode switcher
  document.getElementById("layoutSeg").querySelectorAll("[data-layout]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.graphLayout = btn.dataset.layout;
      document.getElementById("layoutSeg").querySelectorAll("[data-layout]").forEach((b) => {
        b.classList.toggle("active", b.dataset.layout === state.graphLayout);
      });
      state.graph.setLayoutMode(state.graphLayout);
    });
  });

  // Edge label density
  document.getElementById("edgeLabelMode").addEventListener("change", (e) => {
    state.graphEdgeLabels = e.target.value;
    state.graph.setEdgeLabelMode(state.graphEdgeLabels);
  });

  // Show isolated toggle
  document.getElementById("showIsolatedToggle").addEventListener("change", (e) => {
    state.graphShowIsolated = e.target.checked;
    state.graph.setShowIsolated(state.graphShowIsolated);
  });

  // In-graph search
  document.getElementById("graphSearchInput").addEventListener("input", (e) => {
    state.graphSearch = e.target.value;
    state.graph.setSearchQuery(state.graphSearch);
  });

  // Canvas HUD buttons
  document.getElementById("zoomInBtn").addEventListener("click", () => state.graph.zoomBy(1.22));
  document.getElementById("zoomOutBtn").addEventListener("click", () => state.graph.zoomBy(0.82));
  document.getElementById("fitGraphBtn").addEventListener("click", () => state.graph.fitToView());
  document.getElementById("relayoutBtn").addEventListener("click", () => state.graph.relayout());
  document.getElementById("legendToggleBtn").addEventListener("click", () => {
    state.graphLegendOpen = !state.graphLegendOpen;
    document.getElementById("legendPanel").classList.toggle("hidden", !state.graphLegendOpen);
  });
  document.getElementById("expandGraphBtn").addEventListener("click", () => {
    state.graphExpanded = !state.graphExpanded;
    document.getElementById("graphLayoutWrap").classList.toggle("expanded", state.graphExpanded);
    document.getElementById("expandGraphBtn").textContent = state.graphExpanded ? "Side panel" : "Expand";
    state.graph._resize();
    state.graph.fitToView();
  });

  document.getElementById("addEntityBtn").addEventListener("click", () => openEntityModal());
  document.getElementById("addRelBtn").addEventListener("click", () => openRelationModal(data.nodes));
}

const MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"];
const WEEKDAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];

function sensBadgeClass(sens) {
  return sens === "sensitive" ? "badge-sensitive" : sens === "secret" ? "badge-secret" : "";
}

async function renderTimeline() {
  const { items } = await api("/api/episodes?limit=300");
  // Group by calendar month of occurred_at (date part only, no timezone shift).
  const groups = [];
  for (const ep of items) {
    const day = (ep.occurred_at || ep.recorded_at || "").slice(0, 10);
    const key = day.slice(0, 7) || "undated";
    let g = groups[groups.length - 1];
    if (!g || g.key !== key) {
      g = { key, items: [] };
      groups.push(g);
    }
    g.items.push({ ep, day });
  }
  const monthLabel = (key) => {
    const [y, m] = key.split("-").map(Number);
    return y && m ? `${MONTHS[m - 1]} ${y}` : "Undated";
  };
  const dayParts = (day) => {
    const [y, m, d] = day.split("-").map(Number);
    if (!y || !m || !d) return { num: "?", wd: "" };
    return { num: String(d), wd: WEEKDAYS[new Date(Date.UTC(y, m - 1, d)).getUTCDay()] };
  };

  el.content.innerHTML = `
    <div class="explorer-bar">
      <div class="explorer-bar-left">
        <strong>Journal Timeline</strong>
        <span class="mono" style="color:var(--muted);">${items.length} entr${items.length === 1 ? "y" : "ies"} · ${groups.length} month${groups.length === 1 ? "" : "s"}</span>
      </div>
      <button class="btn btn-primary btn-sm" id="newEpisodeBtn">+ New Episode</button>
    </div>
    ${
      items.length
        ? groups
            .map(
              (g) => `
      <section class="tl-month">
        <div class="tl-month-head"><span>${esc(monthLabel(g.key))}</span><span class="mono">${g.items.length} entr${g.items.length === 1 ? "y" : "ies"}</span></div>
        <div class="tl-list">
          ${g.items
            .map(({ ep, day }) => {
              const { num, wd } = dayParts(day);
              return `
            <div class="tl-item">
              <div class="tl-date"><span class="tl-day">${esc(num)}</span><span class="tl-wd">${esc(wd)}</span></div>
              <span class="tl-dot ${esc(ep.sensitivity)}"></span>
              <div class="fact-card tl-card" tabindex="0" role="button" data-epid="${esc(ep.id)}">
                <div class="tl-card-head">
                  <div class="fact-title">${esc(ep.title)}</div>
                  <div class="badges">
                    <span class="badge">${esc(ep.circle)}</span>
                    <span class="badge ${sensBadgeClass(ep.sensitivity)}">${esc(ep.sensitivity)}</span>
                    ${ep.mood ? `<span class="badge badge-core">mood ${esc(ep.mood)}/5</span>` : ""}
                    ${ep.energy ? `<span class="badge">energy ${esc(ep.energy)}/5</span>` : ""}
                  </div>
                </div>
                <div class="fact-body">${esc(ep.content)}</div>
                <div class="fact-foot"><span>${esc(day)}</span><span>${esc(ep.source_agent || "")}</span></div>
              </div>
            </div>`;
            })
            .join("")}
        </div>
      </section>`
            )
            .join("")
        : `<div class="empty">No journal episodes yet. Click "+ New Episode" or run /alfredo-listen to start journaling.</div>`
    }
  `;

  document.getElementById("newEpisodeBtn")?.addEventListener("click", () => openEpisodeEditor());

  const byId = new Map(items.map((x) => [x.id, x]));
  el.content.querySelectorAll("[data-epid]").forEach((card) => {
    const open = () => {
      const ep = byId.get(card.dataset.epid);
      if (ep) openEpisodeReader(ep);
    };
    card.addEventListener("click", open);
    card.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        open();
      }
    });
  });
}

const HITL_BADGES = {
  approved: `<span class="badge badge-approved" title="A human approved this access">Approved</span>`,
  denied: `<span class="badge badge-denied" title="A human denied this access">Denied</span>`,
  none: `<span class="badge badge-none" title="No human approval involved">none</span>`,
};

async function renderAudit() {
  const params = new URLSearchParams({ limit: "200" });
  if (state.auditAgent) params.set("agent", state.auditAgent);
  if (state.auditProfile) params.set("profile", state.auditProfile);
  if (state.auditAction) params.set("action", state.auditAction);
  if (state.auditHitl) params.set("hitl", state.auditHitl);
  const hideSystem = !state.auditShowSystem && !state.systemAgents.includes(state.auditAgent);
  if (hideSystem) params.set("exclude_agents", state.systemAgents.join(","));

  const { items, facets, system_agents: systemAgents } = await api(`/api/audit?${params.toString()}`);
  if (Array.isArray(systemAgents) && systemAgents.length) state.systemAgents = systemAgents;
  if (facets) {
    state.auditOptions.agents = facets.agents || [];
    state.auditOptions.profiles = facets.profiles || [];
    state.auditOptions.actions = facets.actions || [];
  }
  const agentOptions = state.auditOptions.agents.filter(
    (a) => state.auditShowSystem || !state.systemAgents.includes(a) || a === state.auditAgent
  );
  const systemTotal = state.meta?.stats?.system_audit_events || 0;

  const hasAuditFilters = Boolean(state.auditAgent || state.auditProfile || state.auditAction || state.auditHitl);
  const option = (v, selected) => `<option value="${esc(v)}" ${selected === v ? "selected" : ""}>${esc(v)}</option>`;
  const hitlSeg = [
    ["", "All"],
    ["any", "HITL only"],
    ["approved", "Approved"],
    ["denied", "Denied"],
  ];

  el.content.innerHTML = `
    <div class="panel">
      <div class="panel-title">
        <span>Agent Audit Log (${items.length} event${items.length === 1 ? "" : "s"})</span>
        <span class="audit-hint">Newest first. Tamper-evident hash chain, rows are never deleted.</span>
      </div>
      <div class="audit-filters">
        <select class="select" id="auditAgentFilter" aria-label="Filter by agent">
          <option value="">All agents</option>
          ${agentOptions.map((v) => option(v, state.auditAgent)).join("")}
        </select>
        <select class="select" id="auditProfileFilter" aria-label="Filter by profile">
          <option value="">All profiles</option>
          ${state.auditOptions.profiles.map((v) => option(v, state.auditProfile)).join("")}
        </select>
        <select class="select" id="auditActionFilter" aria-label="Filter by action">
          <option value="">All actions</option>
          ${state.auditOptions.actions.map((v) => option(v, state.auditAction)).join("")}
        </select>
        <div class="seg-group" id="auditHitlSeg" role="group" aria-label="Filter by human approval">
          ${hitlSeg
            .map(([v, label]) => `<button class="seg-btn ${state.auditHitl === v ? "active" : ""}" data-hitl="${v}">${label}</button>`)
            .join("")}
        </div>
        <label class="check-label" title="Studio page reads and edits, demo seed: ${esc(state.systemAgents.join(", "))}">
          <input type="checkbox" id="auditSystemToggle" ${state.auditShowSystem ? "checked" : ""} />
          <span>Show system events${systemTotal && !state.auditShowSystem ? ` (${systemTotal} hidden)` : ""}</span>
        </label>
        <span class="spacer"></span>
        ${hasAuditFilters ? `<button class="btn btn-sm" id="clearAuditFiltersBtn">Clear filters</button>` : ""}
      </div>
      ${
        items.length
          ? `<div class="table-wrap">
              <table class="audit-table">
                <thead><tr><th>Time</th><th>Agent</th><th>Profile</th><th>Action</th><th>Scope</th><th>HITL</th><th>Summary</th></tr></thead>
                <tbody>
                  ${items
                    .map((a) => {
                      const hitl = a.hitl_state || (a.approved_hitl ? "approved" : "none");
                      return `
                    <tr class="${hitl === "denied" ? "row-denied" : ""}">
                      <td class="mono nowrap">${esc((a.timestamp || "").slice(0, 16).replace("T", " "))}</td>
                      <td class="mono nowrap">${esc(a.agent_name)}</td>
                      <td class="mono">${esc(a.profile_name)}</td>
                      <td class="mono">${esc(a.action)}</td>
                      <td class="mono nowrap">${esc(a.circle || "-")} / ${esc(a.sensitivity || "-")}</td>
                      <td>${HITL_BADGES[hitl] || HITL_BADGES.none}</td>
                      <td>${esc(a.summary)}</td>
                    </tr>`;
                    })
                    .join("")}
                </tbody>
              </table>
            </div>`
          : `<div class="empty">No matching audit events.</div>`
      }
    </div>
  `;

  document.getElementById("auditAgentFilter")?.addEventListener("change", (e) => {
    state.auditAgent = e.target.value;
    renderAudit();
  });
  document.getElementById("auditProfileFilter")?.addEventListener("change", (e) => {
    state.auditProfile = e.target.value;
    renderAudit();
  });
  document.getElementById("auditActionFilter")?.addEventListener("change", (e) => {
    state.auditAction = e.target.value;
    renderAudit();
  });
  document.getElementById("auditHitlSeg")?.querySelectorAll("[data-hitl]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.auditHitl = btn.dataset.hitl;
      renderAudit();
    });
  });
  document.getElementById("auditSystemToggle")?.addEventListener("change", (e) => {
    state.auditShowSystem = e.target.checked;
    renderAudit();
  });
  document.getElementById("clearAuditFiltersBtn")?.addEventListener("click", () => {
    state.auditAgent = "";
    state.auditProfile = "";
    state.auditAction = "";
    state.auditHitl = "";
    renderAudit();
  });
}

function render() {
  if (state.view !== "graph" && state.graph) {
    state.graph.destroy();
    state.graph = null;
  }
  syncTopbarFilters();
  if (state.view === "overview") renderOverview();
  else if (state.view === "explorer") renderExplorer();
  else if (state.view === "graph") renderGraph();
  else if (state.view === "timeline") renderTimeline();
  else if (state.view === "audit") renderAudit();
}

function switchView(view) {
  state.view = view;
  el.nav.querySelectorAll(".nav-btn").forEach((b) => b.classList.toggle("active", b.dataset.view === view));
  closeSidebar();
  syncTopbarFilters();
  render();
}

el.nav.querySelectorAll(".nav-btn").forEach((b) => b.addEventListener("click", () => switchView(b.dataset.view)));
el.menuBtn.addEventListener("click", toggleSidebar);
el.sidebarBackdrop.addEventListener("click", closeSidebar);

let searchTimer = null;
el.search.addEventListener("input", (e) => {
  state.q = e.target.value;
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => {
    if (state.view !== "explorer" && state.q.trim()) switchView("explorer");
    else if (state.view === "explorer") render();
  }, 260);
});
el.circleFilter.addEventListener("change", (e) => { state.circle = e.target.value; if (state.view === "explorer") render(); });
el.sensFilter.addEventListener("change", (e) => { state.sensitivity = e.target.value; if (state.view === "explorer") render(); });
el.histToggle.addEventListener("change", (e) => { state.includeHistorical = e.target.checked; if (state.view === "explorer") render(); });

const savedTheme = localStorage.getItem("alfredo-theme");
if (savedTheme === "light" || savedTheme === "dark") {
  document.documentElement.setAttribute("data-theme", savedTheme);
}
el.themeBtn.addEventListener("click", () => {
  const next = document.documentElement.getAttribute("data-theme") === "dark" ? "light" : "dark";
  document.documentElement.setAttribute("data-theme", next);
  localStorage.setItem("alfredo-theme", next);
  if (state.graph) state.graph.render();
});
el.newFactBtn.addEventListener("click", () => {
  closeSidebar();
  openFactEditor(null);
});
el.backupBtn.addEventListener("click", () =>
  withLoading(el.backupBtn, async () => {
    const res = await api("/api/backup", { method: "POST" });
    showToast(`Encrypted snapshot saved: ${res.local_backup}`, "ok");
  })
);
el.closeDrawer.addEventListener("click", closeDrawer);
el.backdrop.addEventListener("click", closeDrawer);
window.addEventListener("keydown", (e) => {
  if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") { e.preventDefault(); el.search.focus(); }
  if (e.key === "Escape") {
    closeDrawer();
    closeSidebar();
  }
});

await loadMeta();
render();
