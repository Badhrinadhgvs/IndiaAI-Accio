(() => {
  let activeId = null;

  const chatList = document.getElementById("chatList");
  const chatMessages = document.getElementById("chatMessages");
  const chatTitle = document.getElementById("chatTitle");
  const chatSubtitle = document.getElementById("chatSubtitle");
  const chatState = document.getElementById("chatState");
  const chatForm = document.getElementById("chatForm");
  const chatInput = document.getElementById("chatInput");

  function esc(s) {
    return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  }

  function renderMessages(msgs) {
    if (!msgs.length) {
      chatMessages.innerHTML = `<div class="empty-state">No messages yet.</div>`;
      return;
    }
    chatMessages.innerHTML = msgs.map((m) => {
      const time = m.created_at ? new Date(m.created_at).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }) : "";
      const who = m.sender === "ops" ? "Ops Desk" : m.sender === "customer" ? "You" : "Dellivery Bot";
      return `<div class="bubble ${esc(m.sender)}">${esc(m.text)}<div class="bubble-meta">${who} · ${time}</div></div>`;
    }).join("");
    chatMessages.scrollTop = chatMessages.scrollHeight;
  }

  function renderHeader(conv) {
    chatTitle.textContent = `${conv.brand} · ${conv.awb}`;
    chatSubtitle.textContent = `${conv.reason_code} · ${conv.language.toUpperCase()}${conv.human_takeover ? " · Human agent joined" : ""}`;
    chatState.textContent = conv.state;
    chatState.className = `badge ${conv.state}`;
  }

  async function loadList() {
    const res = await fetch("/api/chat/conversations");
    const data = await res.json();
    if (!data.items.length) {
      chatList.innerHTML = `<div class="empty-state">No conversations yet.</div>`;
      return;
    }
    chatList.innerHTML = data.items.map((c) => `
      <div class="conv-item ${c.conversation_id === activeId ? "selected" : ""}" data-id="${esc(c.conversation_id)}">
        <div class="conv-row1"><span>${esc(c.awb)}</span><span class="badge ${esc(c.state)}">${esc(c.state)}</span></div>
        <div class="conv-row2"><span>${esc(c.brand)}</span>·<span>${esc(c.language)}</span>·<span>${esc(c.reason_code)}</span></div>
      </div>
    `).join("");
    chatList.querySelectorAll(".conv-item").forEach((el) => {
      el.addEventListener("click", () => selectConversation(el.dataset.id));
    });
    if (!activeId && data.items.length) {
      selectConversation(data.items[0].conversation_id);
    }
  }

  async function selectConversation(id) {
    activeId = id;
    const res = await fetch(`/api/chat/conversations/${encodeURIComponent(id)}`);
    if (!res.ok) return;
    const data = await res.json();
    renderHeader(data.conversation);
    renderMessages(data.messages);
    chatList.querySelectorAll(".conv-item").forEach((el) => {
      el.classList.toggle("selected", el.dataset.id === activeId);
    });
  }

  document.getElementById("btnNewChat").addEventListener("click", async () => {
    const reason_code = document.getElementById("newReason").value;
    const language = document.getElementById("newLang").value;
    const brand = document.getElementById("newBrand").value;
    const res = await fetch("/api/chat/conversations", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ reason_code, language, brand }),
    });
    if (!res.ok) return;
    const data = await res.json();
    activeId = data.conversation.conversation_id;
    renderHeader(data.conversation);
    renderMessages(data.messages);
    await loadList();
  });

  chatForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const text = chatInput.value.trim();
    if (!text || !activeId) return;
    chatInput.value = "";
    const res = await fetch(`/api/chat/conversations/${encodeURIComponent(activeId)}/messages`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text }),
    });
    if (!res.ok) return;
    const data = await res.json();
    renderHeader(data.conversation);
    renderMessages(data.messages);
    await loadList();
  });

  document.querySelectorAll(".chip").forEach((btn) => {
    btn.addEventListener("click", () => {
      chatInput.value = btn.dataset.text;
      chatInput.focus();
    });
  });

  loadList();
  setInterval(() => { if (activeId) selectConversation(activeId); }, 4000);
})();
