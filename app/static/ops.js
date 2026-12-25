(() => {
  let selectedId = null;

  const el = (id) => document.getElementById(id);
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

  function fmtDur(sec) {
    if (!sec) return "0s";
    if (sec < 60) return `${Math.round(sec)}s`;
    if (sec < 3600) return `${(sec / 60).toFixed(1)}m`;
    return `${(sec / 3600).toFixed(1)}h`;
  }

  async function loadMetrics() {
    const res = await fetch("/api/ops/metrics");
    if (!res.ok) return;
    const m = await res.json();
    el("kContacted").textContent = m.contacted;
    el("kResolved").textContent = m.resolved;
    el("kRescuedPct").textContent = `${m.rescued_pct}%`;
    el("kMedianTTR").textContent = fmtDur(m.median_time_to_resolve_seconds);
    el("kHandoff").textContent = m.handed_to_ops;
    el("kOptOuts").textContent = m.opted_out;
    el("kCost").textContent = `₹${Number(m.llm_cost_inr_per_rescue || 0).toFixed(2)}`;
  }

  async function loadList() {
    const params = new URLSearchParams();
    if (el("fSearch").value.trim()) params.set("q", el("fSearch").value.trim());
    if (el("fState").value) params.set("state", el("fState").value);
    if (el("fBrand").value) params.set("brand", el("fBrand").value);
    if (el("fLang").value) params.set("language", el("fLang").value);
    if (el("fReason").value) params.set("reason_code", el("fReason").value);
    if (el("fTakeover").checked) params.set("human_takeover", "true");

    const res = await fetch(`/api/ops/conversations?${params.toString()}`);
    if (!res.ok) return;
    const data = await res.json();

    const curBrand = el("fBrand").value;
    el("fBrand").innerHTML = `<option value="">All brands</option>` +
      data.brands.map((b) => `<option value="${esc(b)}" ${b === curBrand ? "selected" : ""}>${esc(b)}</option>`).join("");

    el("listCount").textContent = data.items.length;
    if (!data.items.length) {
      el("convList").innerHTML = `<div class="empty-state">No matching conversations.</div>`;
      return;
    }

    el("convList").innerHTML = data.items.map((c) => `
      <div class="conv-item ${c.conversation_id === selectedId ? "selected" : ""}" data-id="${esc(c.conversation_id)}">
        <div class="conv-row1">
          <span>${esc(c.awb)}</span>
          <span class="badge ${c.human_takeover ? "takeover" : esc(c.state)}">${c.human_takeover ? "takeover" : esc(c.state)}</span>
        </div>
        <div class="conv-row2">
          <span>${esc(c.brand)}</span>·<span>${esc(c.language)}</span>·<span>${esc(c.reason_code)}</span>
        </div>
      </div>
    `).join("");

    el("convList").querySelectorAll(".conv-item").forEach((node) => {
      node.addEventListener("click", () => selectConv(node.dataset.id));
    });

    if (!selectedId && data.items.length) {
      selectConv(data.items[0].conversation_id);
    }
  }

  async function selectConv(id) {
    selectedId = id;
    el("opsError").style.display = "none";
    const res = await fetch(`/api/ops/conversations/${encodeURIComponent(id)}`);
    if (!res.ok) return;
    const data = await res.json();
    const c = data.conversation;

    el("detailHeader").textContent = `${c.awb} · ${c.brand} · ${c.customer_label} (${c.state})`;
    el("btnTakeover").style.display = c.human_takeover ? "none" : "inline-block";
    el("btnRelease").style.display = c.human_takeover ? "inline-block" : "none";
    el("traceCost").textContent = `₹${Number(data.llm_cost_inr || 0).toFixed(4)}`;

    el("detailMessages").innerHTML = data.messages.map((m) => {
      const t = m.created_at ? new Date(m.created_at).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }) : "";
      return `<div class="bubble ${esc(m.sender)}">${esc(m.text)}<div class="bubble-meta">${esc(m.sender)} · ${t}</div></div>`;
    }).join("") || `<div class="empty-state">No messages yet.</div>`;

    el("traceList").innerHTML = data.timeline.map((ev) => `
      <div class="trace-item ${esc(ev.event_type)}">
        <div class="trace-type">${esc(ev.event_type)}</div>
        <div>${esc(ev.summary)}</div>
        ${ev.details && Object.keys(ev.details).length ? `<div class="trace-details">${esc(JSON.stringify(ev.details))}</div>` : ""}
      </div>
    `).join("") || `<div class="empty-state">No timeline events.</div>`;

    if (data.write_attempts.length) {
      el("writesArea").innerHTML = `<table><thead><tr><th>Action</th><th>Key</th><th>Status</th><th>Tries</th></tr></thead><tbody>` +
        data.write_attempts.map((w) => {
          const label = w.status === "pending" ? "pending write" : w.status;
          return `
          <tr>
            <td>${esc(w.action)}</td>
            <td><code>${esc(w.idempotency_key_prefix)}</code></td>
            <td><span class="badge ${w.status === "pending" ? "handed_to_ops" : esc(w.status)}">${esc(label)}</span> (${w.http_status ?? "-"})</td>
            <td>${w.attempts}</td>
          </tr>`;
        }).join("") + `</tbody></table>`;
    } else {
      el("writesArea").innerHTML = `<span style="color:var(--muted);">No TMS writes for this shipment.</span>`;
    }

    el("convList").querySelectorAll(".conv-item").forEach((n) => {
      n.classList.toggle("selected", n.dataset.id === selectedId);
    });
  }

  function showError(msg) {
    el("opsError").textContent = msg;
    el("opsError").style.display = "block";
  }

  el("btnTakeover").addEventListener("click", async () => {
    if (!selectedId) return;
    await fetch(`/api/ops/conversations/${encodeURIComponent(selectedId)}/takeover`, { method: "POST" });
    await Promise.all([selectConv(selectedId), loadList(), loadMetrics()]);
  });

  el("btnRelease").addEventListener("click", async () => {
    if (!selectedId) return;
    await fetch(`/api/ops/conversations/${encodeURIComponent(selectedId)}/release`, { method: "POST" });
    await Promise.all([selectConv(selectedId), loadList(), loadMetrics()]);
  });

  el("opsReplyForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const text = el("opsReplyInput").value.trim();
    if (!text || !selectedId) return;
    const res = await fetch(`/api/ops/conversations/${encodeURIComponent(selectedId)}/reply`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text }),
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: "Failed to send reply" }));
      showError(err.detail || "Failed to send reply");
      return;
    }
    el("opsReplyInput").value = "";
    await Promise.all([selectConv(selectedId), loadList(), loadMetrics()]);
  });

  el("btnSeed").addEventListener("click", async () => {
    await fetch("/api/ops/seed-demo", { method: "POST" });
    selectedId = null;
    await Promise.all([loadMetrics(), loadList()]);
  });

  el("btnRefresh").addEventListener("click", () => { loadMetrics(); loadList(); if (selectedId) selectConv(selectedId); });
  ["fSearch", "fState", "fBrand", "fLang", "fReason", "fTakeover"].forEach((id) => {
    el(id).addEventListener("input", loadList);
    el(id).addEventListener("change", loadList);
  });

  loadMetrics();
  loadList();
  setInterval(() => { loadMetrics(); loadList(); }, 5000);
})();
