/* Frontend controller for Discord Conversation Catalog */

const state = {
  view: "overview",
  readOnly: false,
  authRequired: false,
  selectedUserId: null,
  selectedChannelId: null,
  scanPollTimer: null,
};

function esc(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function fmtDate(iso) {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString();
}

function showToast(msg) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.classList.remove("hidden");
  clearTimeout(el._timer);
  el._timer = setTimeout(() => el.classList.add("hidden"), 3200);
}

async function api(url, options = {}) {
  const resp = await fetch(url, {
    credentials: "same-origin",
    ...options,
    headers: {
      ...(options.body && typeof options.body === "string"
        ? { "Content-Type": "application/json" }
        : {}),
      ...(options.headers || {}),
    },
  });
  if (resp.status === 401) {
    document.getElementById("auth-overlay").classList.remove("hidden");
    throw new Error("Authentication required");
  }
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    throw new Error(data.error || `Request failed (${resp.status})`);
  }
  return data;
}

// ------------------------------------------------------------------
// Navigation & Auth
// ------------------------------------------------------------------

function switchView(viewName) {
  state.view = viewName;
  document.querySelectorAll(".nav-btn").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.view === viewName);
  });
  document.querySelectorAll(".view").forEach((sec) => {
    sec.classList.toggle("active", sec.id === `view-${viewName}`);
  });

  if (viewName === "overview") loadOverview();
  if (viewName === "users") loadUsers();
  if (viewName === "conversations") loadConversations();
  if (viewName === "scanner") loadScannerView();
}

async function initAuthAndBoot() {
  try {
    const auth = await fetch("/api/auth/status", { credentials: "same-origin" }).then((r) =>
      r.json()
    );
    state.authRequired = auth.auth_required;
    state.readOnly = auth.read_only;
    if (auth.auth_required) {
      document.getElementById("logout-btn").classList.remove("hidden");
    }
    if (auth.auth_required && !auth.authenticated) {
      document.getElementById("auth-overlay").classList.remove("hidden");
      return;
    }
    document.getElementById("auth-overlay").classList.add("hidden");
    await Promise.all([loadNetworkInfo(), loadOverview()]);
  } catch (err) {
    showToast(err.message);
  }
}

document.getElementById("auth-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const passcode = document.getElementById("auth-passcode").value;
  const errEl = document.getElementById("auth-error");
  errEl.classList.add("hidden");
  try {
    await api("/api/auth/login", {
      method: "POST",
      body: JSON.stringify({ passcode }),
    });
    document.getElementById("auth-passcode").value = "";
    document.getElementById("auth-overlay").classList.add("hidden");
    await Promise.all([loadNetworkInfo(), loadOverview()]);
  } catch (err) {
    errEl.textContent = err.message;
    errEl.classList.remove("hidden");
  }
});

document.getElementById("logout-btn").addEventListener("click", async () => {
  await fetch("/api/auth/logout", { method: "POST", credentials: "same-origin" });
  document.getElementById("auth-overlay").classList.remove("hidden");
});

document.querySelectorAll(".nav-btn").forEach((btn) => {
  btn.addEventListener("click", () => switchView(btn.dataset.view));
});

document.querySelectorAll("[data-jump]").forEach((btn) => {
  btn.addEventListener("click", () => switchView(btn.dataset.jump));
});

// ------------------------------------------------------------------
// Network Info
// ------------------------------------------------------------------

async function loadNetworkInfo() {
  try {
    const net = await api("/api/network");
    const primaryUrl = net.lan_urls[0] || net.local_url;
    document.getElementById("lan-pill-text").textContent = primaryUrl.replace(/^https?:\/\//, "");

    const rows = [
      { label: "This PC", url: net.local_url },
      ...net.lan_urls.map((u) => ({ label: "Other Computers (LAN)", url: u })),
    ];
    const html = rows
      .map(
        (r) => `
        <div class="url-copy-row">
          <div><span class="muted">${esc(r.label)}:</span> <strong>${esc(r.url)}</strong></div>
          <button class="btn secondary small" onclick="copyText('${esc(r.url)}')">Copy</button>
        </div>`
      )
      .join("");
    const securityBadge = net.auth_enabled
      ? `<span class="chip green">Passcode Protected</span>`
      : `<span class="chip amber">Open on LAN (start with --passcode to lock)</span>`;
    const modeBadge = net.read_only ? `<span class="chip">Read-Only Mode</span>` : "";

    const content = `${html}<div class="chip-row">${securityBadge}${modeBadge}</div>`;
    document.getElementById("overview-network-box").innerHTML = content;
    document.getElementById("scanner-network-box").innerHTML = content;
  } catch {
    // ignore if unauthenticated
  }
}

window.copyText = async (text) => {
  try {
    await navigator.clipboard.writeText(text);
    showToast(`Copied: ${text}`);
  } catch {
    showToast(text);
  }
};

// ------------------------------------------------------------------
// Overview
// ------------------------------------------------------------------

async function loadOverview() {
  try {
    const data = await api("/api/overview");
    const t = data.totals;
    document.getElementById("kpi-users").textContent = (t.total_users || 0).toLocaleString();
    document.getElementById("kpi-convos").textContent = (t.total_conversations || 0).toLocaleString();
    document.getElementById("kpi-messages").textContent = (t.total_messages || 0).toLocaleString();
    document.getElementById("kpi-starred").textContent = (t.starred_conversations || 0).toLocaleString();

    const topUsersEl = document.getElementById("overview-top-users");
    if (!data.top_users.length) {
      topUsersEl.innerHTML = `<div class="empty-state">No users indexed yet. Go to <strong>Scanner &amp; LAN</strong> or click <strong>Load Sample Data</strong>.</div>`;
    } else {
      topUsersEl.innerHTML = data.top_users
        .map(
          (u) => `
          <div class="list-item" onclick="openUserFromAnywhere('${esc(u.user_id)}')">
            <div class="item-top">
              <span class="item-title">${esc(u.display_name || u.username)}</span>
              <span class="chip accent">${u.message_count.toLocaleString()} msgs</span>
            </div>
            <div class="item-sub">@${esc(u.username)} &middot; ${u.conversation_count} conversations</div>
          </div>`
        )
        .join("");
    }

    const recentEl = document.getElementById("overview-recent-convos");
    if (!data.recent_conversations.length) {
      recentEl.innerHTML = `<div class="empty-state">No conversations indexed yet.</div>`;
    } else {
      recentEl.innerHTML = data.recent_conversations
        .map(
          (c) => `
          <div class="list-item" onclick="openConversationFromAnywhere('${esc(c.channel_id)}')">
            <div class="item-top">
              <span class="item-title">${c.starred ? "&#9733; " : ""}${esc(c.name)}</span>
              <span class="chip">${esc(c.channel_type)}</span>
            </div>
            <div class="item-sub">${c.guild_name ? esc(c.guild_name) + " &middot; " : ""}${c.message_count.toLocaleString()} msgs &middot; ${fmtDate(c.last_message_at)}</div>
          </div>`
        )
        .join("");
    }
  } catch (err) {
    if (err.message !== "Authentication required") showToast(err.message);
  }
}

document.getElementById("btn-load-demo").addEventListener("click", async () => {
  try {
    const res = await api("/api/demo", { method: "POST" });
    showToast(`Loaded demo data: +${res.stats.messages_added} messages`);
    await loadOverview();
  } catch (err) {
    showToast(err.message);
  }
});

document.getElementById("btn-quick-scan").addEventListener("click", async () => {
  try {
    await api("/api/scan", { method: "POST", body: JSON.stringify({}) });
    showToast("Background scan started!");
    switchView("scanner");
    startScanPolling();
  } catch (err) {
    showToast(err.message);
  }
});

window.openUserFromAnywhere = (userId) => {
  state.selectedUserId = userId;
  switchView("users");
  loadUserDetail(userId);
};

window.openConversationFromAnywhere = (channelId) => {
  state.selectedChannelId = channelId;
  switchView("conversations");
  loadConversationDetail(channelId);
};

// ------------------------------------------------------------------
// Users View
// ------------------------------------------------------------------

async function loadUsers() {
  const search = document.getElementById("users-search").value.trim();
  const sort = document.getElementById("users-sort").value;
  const params = new URLSearchParams({ search, sort, limit: "200" });
  const data = await api(`/api/users?${params}`);
  const listEl = document.getElementById("users-list");

  if (!data.items.length) {
    listEl.innerHTML = `<div class="empty-state">No matching users found.</div>`;
    return;
  }

  listEl.innerHTML = data.items
    .map(
      (u) => `
      <div class="list-item ${state.selectedUserId === u.user_id ? "selected" : ""}" onclick="selectUser('${esc(u.user_id)}')">
        <div class="item-top">
          <span class="item-title">${esc(u.display_name || u.username)} ${u.is_bot ? '<span class="chip">BOT</span>' : ""}</span>
          <span class="chip accent">${u.message_count.toLocaleString()}</span>
        </div>
        <div class="item-sub">@${esc(u.username)} &middot; ${u.conversation_count} convos</div>
        ${
          u.tags.length
            ? `<div class="chip-row">${u.tags.map((t) => `<span class="chip green">${esc(t)}</span>`).join("")}</div>`
            : ""
        }
      </div>`
    )
    .join("");
}

window.selectUser = (userId) => {
  state.selectedUserId = userId;
  loadUsers();
  loadUserDetail(userId);
};

async function loadUserDetail(userId) {
  const pane = document.getElementById("user-detail-pane");
  pane.innerHTML = `<div class="empty-state">Loading user profile...</div>`;
  try {
    const data = await api(`/api/users/${encodeURIComponent(userId)}`);
    const u = data.user;
    pane.innerHTML = `
      <div class="panel-header">
        <div>
          <h2>${esc(u.display_name || u.username)} ${u.is_bot ? '<span class="chip">BOT</span>' : ""}</h2>
          <div class="muted small-text">@${esc(u.username)} &middot; ID: <code>${esc(u.user_id)}</code></div>
        </div>
        <div class="chip-row">
          <span class="chip accent">${u.message_count.toLocaleString()} messages</span>
          <span class="chip">${u.conversation_count} conversations</span>
        </div>
      </div>

      <div class="meta-editor">
        <div class="small-text muted">Catalog Metadata (Tags &amp; Notes)</div>
        <div class="meta-row">
          <input id="edit-user-tags" type="text" value="${esc(u.tags.join(", "))}" placeholder="Comma-separated tags (e.g. client, friend, team)" />
          <button class="btn primary small" onclick="saveUserMeta('${esc(u.user_id)}')">Save</button>
        </div>
        <textarea id="edit-user-notes" rows="2" placeholder="Notes about this user...">${esc(u.notes)}</textarea>
      </div>

      <h3>Conversations (${data.conversations.length})</h3>
      <div class="list-stack" style="margin-bottom:16px;">
        ${data.conversations
          .map(
            (c) => `
            <div class="list-item" onclick="openConversationFromAnywhere('${esc(c.channel_id)}')">
              <div class="item-top">
                <span class="item-title">${c.starred ? "&#9733; " : ""}${esc(c.name)}</span>
                <span class="chip accent">${c.user_messages} / ${c.total_messages} msgs</span>
              </div>
              <div class="item-sub">${c.guild_name ? esc(c.guild_name) + " &middot; " : ""}${esc(c.channel_type)} &middot; Last active ${fmtDate(c.last_seen)}</div>
            </div>`
          )
          .join("")}
      </div>

      <h3>Recent Messages</h3>
      <div class="message-list">
        ${data.recent_messages
          .map(
            (m) => `
            <div class="msg-row">
              <div class="msg-head">
                <span class="msg-author" onclick="openConversationFromAnywhere('${esc(m.channel_id)}')">#${esc(m.channel_name)}</span>
                <span class="msg-time">${fmtDate(m.timestamp)}</span>
              </div>
              <div class="msg-body">${esc(m.content || "(no text)")}</div>
            </div>`
          )
          .join("")}
      </div>
    `;
  } catch (err) {
    pane.innerHTML = `<div class="empty-state">${esc(err.message)}</div>`;
  }
}

window.saveUserMeta = async (userId) => {
  const tagsRaw = document.getElementById("edit-user-tags").value;
  const notes = document.getElementById("edit-user-notes").value;
  const tags = tagsRaw.split(",").map((s) => s.trim()).filter(Boolean);
  try {
    await api(`/api/users/${encodeURIComponent(userId)}`, {
      method: "PATCH",
      body: JSON.stringify({ tags, notes }),
    });
    showToast("User catalog metadata saved");
    loadUsers();
  } catch (err) {
    showToast(err.message);
  }
};

document.getElementById("users-search").addEventListener("input", loadUsers);
document.getElementById("users-sort").addEventListener("change", loadUsers);

// ------------------------------------------------------------------
// Conversations View
// ------------------------------------------------------------------

async function loadConversations() {
  const search = document.getElementById("convos-search").value.trim();
  const channelType = document.getElementById("convos-type").value;
  const sort = document.getElementById("convos-sort").value;
  const starred = document.getElementById("convos-starred").checked ? "1" : "";
  const params = new URLSearchParams({ search, channel_type: channelType, sort, starred, limit: "200" });

  const data = await api(`/api/conversations?${params}`);
  const listEl = document.getElementById("convos-list");
  if (!data.items.length) {
    listEl.innerHTML = `<div class="empty-state">No matching conversations found.</div>`;
    return;
  }

  listEl.innerHTML = data.items
    .map(
      (c) => `
      <div class="list-item ${state.selectedChannelId === c.channel_id ? "selected" : ""}" onclick="selectConversation('${esc(c.channel_id)}')">
        <div class="item-top">
          <span class="item-title">${c.starred ? "&#9733; " : ""}${esc(c.name)}</span>
          <span class="chip">${c.message_count.toLocaleString()}</span>
        </div>
        <div class="item-sub">${c.guild_name ? esc(c.guild_name) + " &middot; " : ""}${esc(c.channel_type)}</div>
        <div class="chip-row">
          ${c.category ? `<span class="chip accent">${esc(c.category)}</span>` : ""}
          ${c.tags.map((t) => `<span class="chip green">${esc(t)}</span>`).join("")}
        </div>
      </div>`
    )
    .join("");
}

window.selectConversation = (channelId) => {
  state.selectedChannelId = channelId;
  loadConversations();
  loadConversationDetail(channelId);
};

async function loadConversationDetail(channelId, authorId = "", q = "") {
  const pane = document.getElementById("convo-detail-pane");
  pane.innerHTML = `<div class="empty-state">Loading conversation...</div>`;
  try {
    const params = new URLSearchParams({ author_id: authorId, q, limit: "300" });
    const data = await api(`/api/conversations/${encodeURIComponent(channelId)}?${params}`);
    const c = data.conversation;

    pane.innerHTML = `
      <div class="panel-header">
        <div>
          <h2>${c.starred ? "&#9733; " : ""}${esc(c.name)}</h2>
          <div class="muted small-text">
            ${c.guild_name ? esc(c.guild_name) + " &middot; " : ""}${esc(c.channel_type)} &middot; ${c.message_count.toLocaleString()} messages
          </div>
        </div>
        <div class="header-actions">
          <button class="btn secondary small" onclick="toggleStar('${esc(c.channel_id)}', ${!c.starred})">${c.starred ? "Unstar" : "&#9733; Star"}</button>
          <a class="btn secondary small" href="/api/conversations/${encodeURIComponent(c.channel_id)}/export?format=json">Export JSON</a>
          <a class="btn secondary small" href="/api/conversations/${encodeURIComponent(c.channel_id)}/export?format=csv">Export CSV</a>
        </div>
      </div>

      <div class="meta-editor">
        <div class="meta-row">
          <input id="edit-convo-category" type="text" value="${esc(c.category)}" placeholder="Category (e.g. Work, Friends, Support)" />
          <input id="edit-convo-tags" type="text" value="${esc(c.tags.join(", "))}" placeholder="Comma-separated tags" />
          <button class="btn primary small" onclick="saveConvoMeta('${esc(c.channel_id)}')">Save</button>
        </div>
        <textarea id="edit-convo-notes" rows="2" placeholder="Catalog notes for this conversation...">${esc(c.notes)}</textarea>
      </div>

      <div class="toolbar" style="margin-bottom:8px;">
        <input id="in-convo-search" type="search" value="${esc(q)}" placeholder="Filter messages in this conversation..." />
        <select id="in-convo-author">
          <option value="">All Participants (${data.participants.length})</option>
          ${data.participants
            .map(
              (p) => `<option value="${esc(p.user_id)}" ${authorId === p.user_id ? "selected" : ""}>${esc(p.display_name || p.username)} (${p.message_count})</option>`
            )
            .join("")}
        </select>
        <button class="btn secondary small" onclick="applyConvoFilter('${esc(c.channel_id)}')">Filter</button>
      </div>

      <div class="muted small-text">Showing ${data.messages.length} of ${data.total_messages} matching messages</div>
      <div class="message-list">
        ${
          data.messages.length
            ? data.messages
                .map(
                  (m) => `
                  <div class="msg-row ${m.is_pinned ? "pinned" : ""}">
                    <div class="msg-head">
                      <span class="msg-author" onclick="openUserFromAnywhere('${esc(m.author_id)}')">${esc(m.author_name)}</span>
                      <span class="msg-time">${m.is_pinned ? "&#128204; " : ""}${fmtDate(m.timestamp)}</span>
                    </div>
                    <div class="msg-body">${esc(m.content || "")}</div>
                    ${
                      m.attachments.length
                        ? `<div class="chip-row">${m.attachments.map((a) => `<span class="chip">&#128206; ${esc(a)}</span>`).join("")}</div>`
                        : ""
                    }
                  </div>`
                )
                .join("")
            : `<div class="empty-state">No messages match this filter.</div>`
        }
      </div>
    `;
  } catch (err) {
    pane.innerHTML = `<div class="empty-state">${esc(err.message)}</div>`;
  }
}

window.applyConvoFilter = (channelId) => {
  const q = document.getElementById("in-convo-search").value.trim();
  const authorId = document.getElementById("in-convo-author").value;
  loadConversationDetail(channelId, authorId, q);
};

window.toggleStar = async (channelId, nextStar) => {
  try {
    await api(`/api/conversations/${encodeURIComponent(channelId)}`, {
      method: "PATCH",
      body: JSON.stringify({ starred: nextStar }),
    });
    loadConversations();
    loadConversationDetail(channelId);
  } catch (err) {
    showToast(err.message);
  }
};

window.saveConvoMeta = async (channelId) => {
  const category = document.getElementById("edit-convo-category").value;
  const tags = document
    .getElementById("edit-convo-tags")
    .value.split(",")
    .map((s) => s.trim())
    .filter(Boolean);
  const notes = document.getElementById("edit-convo-notes").value;
  try {
    await api(`/api/conversations/${encodeURIComponent(channelId)}`, {
      method: "PATCH",
      body: JSON.stringify({ category, tags, notes }),
    });
    showToast("Conversation metadata saved");
    loadConversations();
  } catch (err) {
    showToast(err.message);
  }
};

document.getElementById("convos-search").addEventListener("input", loadConversations);
document.getElementById("convos-type").addEventListener("change", loadConversations);
document.getElementById("convos-sort").addEventListener("change", loadConversations);
document.getElementById("convos-starred").addEventListener("change", loadConversations);

// ------------------------------------------------------------------
// Global Search View
// ------------------------------------------------------------------

document.getElementById("global-search-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const q = document.getElementById("global-search-input").value.trim();
  const dateFrom = document.getElementById("global-search-from").value;
  const dateTo = document.getElementById("global-search-to").value;
  const params = new URLSearchParams({ q, date_from: dateFrom, date_to: dateTo, limit: "100" });

  try {
    const data = await api(`/api/search?${params}`);
    document.getElementById("search-meta").textContent = `Found ${data.total.toLocaleString()} matching messages`;
    const resEl = document.getElementById("search-results");
    if (!data.items.length) {
      resEl.innerHTML = `<div class="empty-state">No messages matched "${esc(q)}".</div>`;
      return;
    }
    resEl.innerHTML = data.items
      .map(
        (m) => `
        <div class="msg-row" style="cursor:pointer" onclick="openConversationFromAnywhere('${esc(m.channel_id)}')">
          <div class="msg-head">
            <span><strong class="msg-author">${esc(m.author_name)}</strong> in <strong>#${esc(m.channel_name)}</strong>${m.guild_name ? " (" + esc(m.guild_name) + ")" : ""}</span>
            <span class="msg-time">${fmtDate(m.timestamp)}</span>
          </div>
          <div class="msg-body">${m.snippet || esc(m.content)}</div>
        </div>`
      )
      .join("");
  } catch (err) {
    showToast(err.message);
  }
});

// ------------------------------------------------------------------
// Scanner & Sources View
// ------------------------------------------------------------------

async function loadScannerView() {
  await Promise.all([loadSources(), refreshScanStatus(), loadNetworkInfo()]);
}

async function loadSources() {
  const data = await api("/api/sources");
  const el = document.getElementById("sources-list");
  if (!data.items.length) {
    el.innerHTML = `<div class="empty-state">No local folders or zip files added yet.</div>`;
    return;
  }
  el.innerHTML = data.items
    .map(
      (s) => `
      <div class="list-item">
        <div class="item-top">
          <div>
            <div class="item-title">${esc(s.label)}</div>
            <div class="item-sub"><code>${esc(s.path)}</code></div>
            <div class="item-sub">Status: ${esc(s.last_status)} ${s.last_summary ? "&middot; " + esc(s.last_summary) : ""}</div>
          </div>
          <div class="header-actions">
            <button class="btn secondary small" onclick="scanSingleSource('${esc(s.path.replace(/\\/g, "\\\\"))}')">Scan Now</button>
            <button class="btn danger small" onclick="deleteSource(${s.id})">Remove</button>
          </div>
        </div>
      </div>`
    )
    .join("");
}

window.scanSingleSource = async (path) => {
  try {
    await api("/api/scan", { method: "POST", body: JSON.stringify({ path }) });
    showToast("Scan started");
    startScanPolling();
  } catch (err) {
    showToast(err.message);
  }
};

window.deleteSource = async (id) => {
  try {
    await api(`/api/sources/${id}`, { method: "DELETE" });
    showToast("Source removed");
    loadSources();
  } catch (err) {
    showToast(err.message);
  }
};

document.getElementById("add-source-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const path = document.getElementById("source-path-input").value.trim();
  const label = document.getElementById("source-label-input").value.trim();
  try {
    await api("/api/sources", { method: "POST", body: JSON.stringify({ path, label }) });
    document.getElementById("source-path-input").value = "";
    document.getElementById("source-label-input").value = "";
    showToast("Scan source saved");
    await loadSources();
  } catch (err) {
    showToast(err.message);
  }
});

document.getElementById("btn-scan-all").addEventListener("click", async () => {
  try {
    await api("/api/scan", { method: "POST", body: JSON.stringify({}) });
    showToast("Scanning all saved sources...");
    startScanPolling();
  } catch (err) {
    showToast(err.message);
  }
});

document.getElementById("btn-upload-file").addEventListener("click", async () => {
  const input = document.getElementById("upload-file-input");
  const file = input.files[0];
  if (!file) {
    showToast("Choose a .zip, .json, .csv, or .txt file first");
    return;
  }
  try {
    showToast(`Uploading ${file.name}...`);
    const res = await api("/api/upload", {
      method: "POST",
      headers: { "X-Filename": encodeURIComponent(file.name) },
      body: file,
    });
    input.value = "";
    showToast(`Uploaded & scanned: +${res.stats.messages_added} messages`);
    await loadScannerView();
  } catch (err) {
    showToast(err.message);
  }
});

async function refreshScanStatus() {
  const status = await api("/api/scan/status");
  const banner = document.getElementById("scan-progress-banner");
  const progressText = document.getElementById("scan-progress-text");

  if (status.running) {
    banner.classList.remove("hidden");
    const p = status.progress || {};
    progressText.textContent = `${p.current_file || "Working..."} — ${p.files_scanned || 0} files, +${p.messages_added || 0} new messages`;
  } else {
    banner.classList.add("hidden");
    if (state.scanPollTimer) {
      clearInterval(state.scanPollTimer);
      state.scanPollTimer = null;
      loadSources();
    }
  }

  const histEl = document.getElementById("scan-history-list");
  if (!status.history.length) {
    histEl.innerHTML = `<div class="empty-state">No scans recorded yet.</div>`;
  } else {
    histEl.innerHTML = status.history
      .map(
        (h) => `
        <div class="list-item">
          <div class="item-top">
            <span class="item-title"><code>${esc(h.source_path)}</code></span>
            <span class="chip ${h.status === "completed" ? "green" : "amber"}">${esc(h.status)}</span>
          </div>
          <div class="item-sub">
            ${fmtDate(h.started_at)} &middot; ${h.files_scanned} files &middot; ${h.conversations_found} convos &middot; +${h.messages_added} new (${h.messages_skipped} duplicate)
            ${h.error_message ? " &middot; " + esc(h.error_message) : ""}
          </div>
        </div>`
      )
      .join("");
  }
}

function startScanPolling() {
  refreshScanStatus();
  if (state.scanPollTimer) clearInterval(state.scanPollTimer);
  state.scanPollTimer = setInterval(refreshScanStatus, 1200);
}

// Boot app
initAuthAndBoot();
