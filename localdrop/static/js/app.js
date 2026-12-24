/* LocalDrop dashboard — vanilla JS, no build step.
   Security notes:
   - All server data is rendered with textContent / DOM APIs, never innerHTML.
   - The session cookie is HttpOnly, so nothing here can read or leak it. */

(() => {
  "use strict";

  const MAX_NAME_LENGTH = 32;
  const FALLBACK_HEARTBEAT_MS = 10_000;
  const MAX_RECONNECT_DELAY_MS = 15_000;
  const RELATIVE_TIME_REFRESH_MS = 15_000;

  const els = {
    connection: document.getElementById("connection"),
    connectionLabel: document.getElementById("connection-label"),
    version: document.getElementById("version"),
    selfAvatar: document.getElementById("self-avatar"),
    selfId: document.getElementById("self-id"),
    nameInput: document.getElementById("name-input"),
    nameCount: document.getElementById("name-count"),
    nameSave: document.getElementById("name-save"),
    nameError: document.getElementById("name-error"),
    grid: document.getElementById("device-grid"),
    empty: document.getElementById("empty-state"),
    count: document.getElementById("device-count"),
    lan: document.getElementById("lan"),
    lanList: document.getElementById("lan-list"),
    toastStack: document.getElementById("toast-stack"),
    cardTemplate: document.getElementById("device-card-template"),
    transferDevice: document.getElementById("transfer-device"),
    transferFile: document.getElementById("transfer-file"),
    fileSummary: document.getElementById("file-summary"),
    sendForm: document.getElementById("send-form"),
    sendButton: document.getElementById("send-button"),
    transferList: document.getElementById("transfer-list"),
    transferEmpty: document.getElementById("transfer-empty"),
    transferError: document.getElementById("transfer-error"),
    transferStatus: document.getElementById("transfer-status"),
  };

  const state = {
    devices: [],
    selfId: null,
    selfName: "",
    csrfToken: null,
    heartbeatMs: FALLBACK_HEARTBEAT_MS,
    socket: null,
    reconnectAttempt: 0,
    reconnectTimer: null,
    pingTimer: null,
    dirty: false,
    recovering: false,
    transfers: [],
    polling: false,
    pendingFiles: new Map(),
    uploadStarted: new Set(),
    activeUploads: new Set(),
    transferSignature: "",
    pollQueued: false,
  };

  const cards = new Map();

  /* ---------- small helpers ---------- */

  function setConnection(status, label) {
    els.connection.dataset.state = status;
    els.connectionLabel.textContent = label;
  }

  function hashString(value) {
    let hash = 0;
    for (let i = 0; i < value.length; i += 1) {
      hash = (hash * 31 + value.charCodeAt(i)) >>> 0;
    }
    return hash;
  }

  function initials(name) {
    const chars = Array.from(String(name || "").trim());
    if (chars.length === 0) return "?";
    return chars.slice(0, 2).join("").toUpperCase();
  }

  function avatarClass(id) {
    return `avatar avatar--${hashString(id) % 6}`;
  }

  function relativeTime(iso) {
    const then = Date.parse(iso);
    if (Number.isNaN(then)) return "";
    const seconds = Math.max(0, Math.round((Date.now() - then) / 1000));
    if (seconds < 5) return "just now";
    if (seconds < 60) return `${seconds}s ago`;
    const minutes = Math.floor(seconds / 60);
    if (minutes < 60) return `${minutes}m ago`;
    const hours = Math.floor(minutes / 60);
    if (hours < 24) return `${hours}h ago`;
    return `${Math.floor(hours / 24)}d ago`;
  }

  function toast(message, kind = "info") {
    const node = document.createElement("div");
    node.className = `toast toast--${kind}`;
    node.textContent = message;
    els.toastStack.append(node);
    window.setTimeout(() => node.remove(), 4500);
  }

  /* ---------- rendering ---------- */

  function createCard() {
    const fragment = els.cardTemplate.content.cloneNode(true);
    const root = fragment.querySelector(".device");
    const refs = {
      root,
      avatar: root.querySelector("[data-avatar]"),
      self: root.querySelector("[data-self]"),
      name: root.querySelector("[data-name]"),
      state: root.querySelector("[data-state]"),
      dot: root.querySelector("[data-dot]"),
      stateLabel: root.querySelector("[data-state-label]"),
      seen: root.querySelector("[data-seen]"),
    };
    return refs;
  }

  function updateCard(refs, device) {
    const online = device.status === "online";
    refs.root.dataset.status = device.status;
    refs.root.dataset.deviceId = device.id;

    refs.avatar.className = avatarClass(device.id);
    refs.avatar.textContent = initials(device.name);

    refs.self.hidden = !device.is_self;
    refs.name.textContent = device.name;
    refs.name.title = device.name;

    refs.state.dataset.status = device.status;
    refs.dot.className = online ? "dot dot--online" : "dot";
    refs.stateLabel.textContent = online ? "Online" : "Offline";
    refs.seen.textContent = online ? "Active now" : `Last seen ${relativeTime(device.last_seen)}`;
  }

  function renderDevices() {
    const list = Array.isArray(state.devices) ? state.devices : [];
    const seen = new Set();

    list.forEach((device, index) => {
      if (!device || typeof device.id !== "string") return;
      seen.add(device.id);
      let refs = cards.get(device.id);
      if (!refs) {
        refs = createCard();
        cards.set(device.id, refs);
      }
      updateCard(refs, device);

      const current = els.grid.children[index];
      if (current !== refs.root) {
        els.grid.insertBefore(refs.root, current || null);
      }
    });

    for (const [id, refs] of cards) {
      if (!seen.has(id)) {
        refs.root.remove();
        cards.delete(id);
      }
    }

    const online = list.filter((device) => device.status === "online").length;
    const total = list.length;

    if (total === 0) {
      els.count.textContent = "No devices yet";
    } else if (online === total) {
      els.count.textContent = `${online} online`;
    } else {
      els.count.textContent = `${online} online · ${total} total`;
    }

    els.empty.hidden = total > 0;
    const selected = els.transferDevice.value;
    els.transferDevice.replaceChildren(new Option("Choose an online device", ""));
    list.filter((device) => device.status === "online" && device.id !== state.selfId).forEach((device) => {
      els.transferDevice.add(new Option(device.name, device.id));
    });
    els.transferDevice.value = selected;
    updateSendButton();
  }

  function formatSize(size) {
    if (!Number.isFinite(size) || size < 0) return "Unknown size";
    if (size < 1024) return `${size} B`;
    const units = ["KB", "MB", "GB", "TB"];
    let value = size;
    let index = -1;
    do { value /= 1024; index += 1; } while (value >= 1024 && index < units.length - 1);
    return `${value.toFixed(value < 10 ? 1 : 0)} ${units[index]}`;
  }

  function updateSendButton() {
    els.sendButton.disabled = !state.csrfToken || !els.transferDevice.value || !els.transferFile.files.length;
  }

  async function transferRequest(url, method = "GET", body = null) {
    const options = { method, cache: "no-store", credentials: "same-origin" };
    if (method !== "GET") {
      options.headers = { "X-CSRF-Token": state.csrfToken };
      if (body !== null && !(body instanceof Blob)) {
        options.headers["Content-Type"] = "application/json";
        options.body = JSON.stringify(body);
      } else if (body !== null) options.body = body;
    }
    const response = await fetch(url, options);
    const data = await response.json().catch(() => ({}));
    if (response.status === 409 && data.error?.code === "no_session") {
      state.csrfToken = null;
      resetTransfers();
      recoverSession();
    }
    if (!response.ok) {
      const error = new Error(data.error?.message || "Transfer request failed.");
      error.code = data.error?.code || "request_failed";
      error.status = response.status;
      throw error;
    }
    return data;
  }

  function transferStatusLabel(transfer) {
    if (state.activeUploads.has(transfer.id)) return "Uploading";
    if (transfer.status === "pending") {
      return transfer.direction === "incoming" ? "Waiting for your approval" : "Waiting for approval";
    }
    if (transfer.status === "approved") {
      if (transfer.direction === "incoming") return "Approved · waiting for sender";
      return state.pendingFiles.has(transfer.id)
        ? "Approved"
        : "Approved · file selection lost on reload";
    }
    if (transfer.status === "completed") return "Completed";
    if (transfer.status === "rejected") return "Rejected";
    if (transfer.status === "cancelled") return "Cancelled";
    return String(transfer.status || "Unknown");
  }

  function renderTransfers() {
    const signature = JSON.stringify({
      transfers: state.transfers,
      activeUploads: Array.from(state.activeUploads),
      pendingFiles: state.transfers.filter((transfer) => state.pendingFiles.has(transfer.id)).map((transfer) => transfer.id),
    });
    if (signature === state.transferSignature) return;
    state.transferSignature = signature;

    els.transferList.replaceChildren();
    els.transferEmpty.hidden = state.transfers.length > 0;
    for (const transfer of state.transfers) {
      const row = document.createElement("article");
      row.className = "transfer-row";
      const title = document.createElement("strong");
      title.textContent = transfer.filename;
      const detail = document.createElement("span");
      detail.textContent = `${transfer.direction === "incoming" ? "From" : "To"} ${transfer.peer.name} · ${formatSize(transfer.size_bytes)} · ${transferStatusLabel(transfer)}`;
      const actions = document.createElement("div");
      actions.className = "transfer-actions";
      row.append(title, detail, actions);
      const button = (label, action, keepEnabled = false) => {
        const node = document.createElement("button");
        node.className = "button";
        node.type = "button";
        node.textContent = label;
        node.addEventListener("click", async () => {
          node.disabled = true;
          try {
            await action();
            showTransferError("");
            await pollTransfers();
            if (keepEnabled && node.isConnected) node.disabled = false;
          } catch (error) {
            reportTransferError(error);
            node.disabled = false;
          }
        });
        actions.append(node);
      };
      if (transfer.direction === "incoming" && transfer.status === "pending") {
        button("Accept", () => transferRequest(`/api/transfers/${encodeURIComponent(transfer.id)}/approve`, "POST"));
        button("Reject", () => transferRequest(`/api/transfers/${encodeURIComponent(transfer.id)}/reject`, "POST"));
      } else if (
        transfer.direction === "outgoing" &&
        ["pending", "approved"].includes(transfer.status) &&
        !state.activeUploads.has(transfer.id)
      ) {
        button("Cancel", () => transferRequest(`/api/transfers/${encodeURIComponent(transfer.id)}/cancel`, "POST"));
      } else if (transfer.direction === "incoming" && transfer.status === "completed") {
        button("Download", () => { window.location.assign(`/api/transfers/${encodeURIComponent(transfer.id)}/download`); }, true);
      }
      els.transferList.append(row);
    }
  }

  function showTransferError(message) { els.transferError.textContent = message || "Transfer failed."; }

  function reportTransferError(error) {
    if (error && error.code === "no_session") return;
    showTransferError((error && error.message) || "Transfer failed.");
  }

  function resetTransfers() {
    state.transfers = [];
    state.pendingFiles.clear();
    state.uploadStarted.clear();
    state.activeUploads.clear();
    state.transferSignature = "";
    els.transferStatus.textContent = "Ready";
    renderTransfers();
  }

  function finishUpload(transferId) {
    state.activeUploads.delete(transferId);
    els.transferStatus.textContent = state.activeUploads.size > 0 ? "Uploading…" : "Ready";
    renderTransfers();
  }

  async function uploadApproved(transfer) {
    const transferId = transfer.id;
    if (
      transfer.direction !== "outgoing" ||
      transfer.status !== "approved" ||
      state.uploadStarted.has(transferId)
    ) {
      return;
    }
    const file = state.pendingFiles.get(transferId);
    if (!file) return;

    state.uploadStarted.add(transferId);
    state.activeUploads.add(transferId);
    els.transferStatus.textContent = "Uploading 0%";
    renderTransfers();

    const xhr = new XMLHttpRequest();
    let settled = false;
    let result = {};
    const cleanup = () => {
      if (settled) return;
      settled = true;
      state.pendingFiles.delete(transferId);
      finishUpload(transferId);
    };

    try {
      xhr.open("PUT", `/api/transfers/${encodeURIComponent(transferId)}/upload`);
      xhr.withCredentials = true;
      xhr.setRequestHeader("X-CSRF-Token", state.csrfToken);
      xhr.upload.addEventListener("progress", (event) => {
        if (event.lengthComputable && event.total > 0) {
          els.transferStatus.textContent = `Uploading ${Math.round((event.loaded / event.total) * 100)}%`;
        }
      });
      xhr.addEventListener("load", () => {
        try { result = JSON.parse(xhr.responseText); } catch { result = {}; }
        const succeeded = xhr.status >= 200 && xhr.status < 300;
        if (succeeded && result.transfer && typeof result.transfer.id === "string") {
          state.transfers = state.transfers.map((entry) =>
            entry.id === transferId ? { ...entry, ...result.transfer } : entry
          );
        }
        cleanup();
        if (xhr.status === 409 && result.error?.code === "no_session") {
          state.csrfToken = null;
          resetTransfers();
          recoverSession();
          return;
        }
        if (!succeeded) {
          showTransferError(result.error?.message || "Upload failed. Create a new offer to retry.");
          return;
        }
        pollTransfers();
      });
      xhr.addEventListener("error", () => {
        cleanup();
        showTransferError("Upload interrupted. Create a new offer to retry.");
      });
      xhr.addEventListener("abort", () => {
        cleanup();
        showTransferError("Upload cancelled. Create a new offer to retry.");
      });
      xhr.send(file);
    } catch {
      cleanup();
      showTransferError("Could not start the upload. Create a new offer to retry.");
    }
  }

  async function pollTransfers() {
    if (state.polling) {
      state.pollQueued = true;
      return;
    }
    if (document.visibilityState !== "visible" || !state.csrfToken) return;
    state.polling = true;
    try {
      const data = await transferRequest("/api/transfers");
      state.transfers = Array.isArray(data.transfers) ? data.transfers : [];
      renderTransfers();
      for (const transfer of state.transfers) await uploadApproved(transfer);
    } catch (error) {
      reportTransferError(error);
    } finally {
      state.polling = false;
      if (state.pollQueued) {
        state.pollQueued = false;
        pollTransfers();
      }
    }
  }

  async function createOffer(event) {
    event.preventDefault();
    const file = els.transferFile.files[0];
    if (!file || !els.transferDevice.value) return;
    els.sendButton.disabled = true;
    showTransferError("");
    try {
      const result = await transferRequest("/api/transfers", "POST", { receiver_id: els.transferDevice.value, filename: file.name, size_bytes: file.size });
      state.pendingFiles.set(result.transfer.id, file);
      els.transferFile.value = "";
      els.fileSummary.textContent = "Choose a file to see its size.";
      await pollTransfers();
    } catch (error) { reportTransferError(error); }
    finally { updateSendButton(); }
  }

  function renderSelf() {
    if (!state.selfId) {
      els.selfAvatar.textContent = "?";
      els.selfId.hidden = true;
      return;
    }
    const self = state.devices.find((device) => device.id === state.selfId);
    const displayName = state.selfName || (self ? self.name : "");
    els.selfAvatar.className = `${avatarClass(state.selfId)} avatar--self`;
    els.selfAvatar.textContent = initials(displayName);
    els.selfId.hidden = false;
    els.selfId.textContent = state.selfId;
  }

  function updateNameControls() {
    const value = els.nameInput.value;
    els.nameCount.textContent = `${Array.from(value).length}/${MAX_NAME_LENGTH}`;
    els.nameSave.disabled = !state.dirty || value.trim().length === 0;
  }

  /* ---------- identity ---------- */

  function applySelf(device) {
    if (!device) return;
    state.selfId = device.id;
    state.selfName = device.name;
    if (!state.dirty) {
      els.nameInput.value = device.name;
    }
    renderSelf();
    updateNameControls();
  }

  function applyRenamed(device) {
    if (!device) return;
    if (device.is_self) {
      state.dirty = false;
      showNameError("");
      state.selfName = device.name;
      els.nameInput.value = device.name;
      updateNameControls();
    }
    state.devices = state.devices.map((entry) =>
      entry.id === device.id ? { ...entry, name: device.name } : entry
    );
    renderDevices();
    renderSelf();
  }

  async function saveName() {
    const value = els.nameInput.value.trim().replace(/\s+/g, " ");
    if (!value) {
      showNameError("Enter a name first.");
      return;
    }
    if (value.length > MAX_NAME_LENGTH) {
      showNameError(`Names are limited to ${MAX_NAME_LENGTH} characters.`);
      return;
    }
    const token = state.csrfToken;
    if (!token) {
      toast("Session is not ready. Reconnecting…", "error");
      scheduleReconnect();
      return;
    }
    showNameError("");
    els.nameSave.disabled = true;
    try {
      const response = await fetch("/api/device/name", {
        method: "POST",
        cache: "no-store",
        credentials: "same-origin",
        headers: {
          "Content-Type": "application/json",
          "X-CSRF-Token": token,
        },
        body: JSON.stringify({ name: value }),
      });
      let data = null;
      try {
        data = await response.json();
      } catch {
        data = null;
      }
      if (!response.ok) {
        const message =
          (data && data.error && data.error.message) || "Could not save your name.";
        if (response.status === 409) {
          state.csrfToken = null;
          resetTransfers();
          toast("Session expired. Reconnecting…", "error");
          recoverSession();
        } else {
          showNameError(message.charAt(0).toUpperCase() + message.slice(1) + ".");
        }
        els.nameSave.disabled = false;
        return;
      }
      if (data && data.device) {
        applyRenamed(data.device);
      }
    } catch {
      showNameError("Could not reach LocalDrop. Try again.");
      els.nameSave.disabled = false;
    }
  }

  function showNameError(message) {
    els.nameError.textContent = message || "";
  }

  /* ---------- websocket ---------- */

  function send(payload) {
    const socket = state.socket;
    if (!socket || socket.readyState !== WebSocket.OPEN) return false;
    socket.send(JSON.stringify(payload));
    return true;
  }

  function startPing() {
    stopPing();
    state.pingTimer = window.setInterval(() => send({ type: "ping" }), state.heartbeatMs);
  }

  function stopPing() {
    if (state.pingTimer !== null) {
      window.clearInterval(state.pingTimer);
      state.pingTimer = null;
    }
  }

  function handleMessage(payload) {
    if (!payload || typeof payload !== "object") return;

    switch (payload.type) {
      case "welcome": {
        const server = payload.server || {};
        if (typeof server.version === "string") {
          els.version.textContent = `v${server.version}`;
        }
        const interval = Number(server.heartbeat_interval_seconds);
        state.heartbeatMs = Number.isFinite(interval) && interval > 0
          ? Math.min(Math.max(interval * 1000, 1000), 60_000)
          : FALLBACK_HEARTBEAT_MS;
        state.reconnectAttempt = 0;
        setConnection("online", "Connected");
        applySelf(payload.device);
        state.devices = Array.isArray(payload.devices) ? payload.devices : [];
        renderDevices();
        renderSelf();
        startPing();
        pollTransfers();
        break;
      }

      case "devices": {
        state.devices = Array.isArray(payload.devices) ? payload.devices : [];
        const self = state.devices.find((device) => device.is_self);
        if (self && self.name !== state.selfName && !state.dirty) {
          state.selfName = self.name;
          els.nameInput.value = self.name;
          updateNameControls();
        }
        renderDevices();
        renderSelf();
        break;
      }

      case "renamed": {
        applyRenamed(payload.device);
        break;
      }

      case "ping": {
        send({ type: "pong" });
        break;
      }

      case "pong":
        break;

      case "error": {
        const message = typeof payload.message === "string" ? payload.message : "Request failed.";
        if (payload.code === "invalid_name") {
          showNameError(message.charAt(0).toUpperCase() + message.slice(1) + ".");
          els.nameSave.disabled = false;
        } else {
          toast(message, "error");
        }
        break;
      }

      default:
        break;
    }
  }

  function scheduleReconnect() {
    if (state.reconnectTimer !== null) return;
    const delay = Math.min(1000 * 2 ** state.reconnectAttempt, MAX_RECONNECT_DELAY_MS);
    state.reconnectAttempt += 1;
    state.reconnectTimer = window.setTimeout(() => {
      state.reconnectTimer = null;
      reconnect();
    }, delay);
  }

  async function reconnect() {
    if (!state.csrfToken) {
      try {
        await bootstrapSession();
      } catch (error) {
        if (error && error.status === 503) {
          setConnection("offline", "Device limit reached");
          toast(error.message || "Device limit reached.", "error");
          return;
        }
        scheduleReconnect();
        return;
      }
    }
    connect();
  }

  async function recoverSession() {
    if (state.recovering) return;
    state.recovering = true;
    try {
      await bootstrapSession();
      state.reconnectAttempt = 0;
      connect();
      pollTransfers();
    } catch (error) {
      if (error && error.status === 503) {
        setConnection("offline", "Device limit reached");
        toast(error.message || "Device limit reached.", "error");
        return;
      }
      scheduleReconnect();
    } finally {
      state.recovering = false;
    }
  }

  function handleClose(event) {
    state.socket = null;
    stopPing();
    els.nameSave.disabled = true;

    if (event && event.code === 4401) {
      // The session cookie is unknown to this server (usually after a restart).
      // Bootstrap a fresh explicit session instead of looping with the stale one.
      state.csrfToken = null;
      resetTransfers();
      setConnection("offline", "Session expired");
      recoverSession();
      return;
    }

    setConnection("offline", "Reconnecting");
    scheduleReconnect();
  }

  function connect() {
    if (state.socket && state.socket.readyState <= WebSocket.OPEN) return;

    setConnection("connecting", state.reconnectAttempt > 0 ? "Reconnecting" : "Connecting");
    const scheme = window.location.protocol === "https:" ? "wss:" : "ws:";
    let socket;
    try {
      socket = new WebSocket(`${scheme}//${window.location.host}/ws`);
    } catch {
      scheduleReconnect();
      return;
    }
    state.socket = socket;

    socket.addEventListener("message", (event) => {
      if (state.socket !== socket) return;
      let payload;
      try {
        payload = JSON.parse(event.data);
      } catch {
        return;
      }
      handleMessage(payload);
    });

    socket.addEventListener("close", (event) => {
      if (state.socket !== socket) return;
      handleClose(event);
    });

    socket.addEventListener("error", () => {
      // A close event always follows; reconnect logic lives there.
    });
  }

  /* ---------- initial data ---------- */

  async function bootstrapSession() {
    const response = await fetch("/api/session", {
      method: "POST",
      cache: "no-store",
      credentials: "same-origin",
    });
    let data = null;
    try {
      data = await response.json();
    } catch {
      data = null;
    }
    if (!response.ok) {
      const message =
        (data && data.error && data.error.message) || "Could not start a session.";
      const error = new Error(message);
      error.code = (data && data.error && data.error.code) || "session_failed";
      error.status = response.status;
      throw error;
    }
    if (!data || typeof data.csrf_token !== "string" || !data.device) {
      throw new Error("Invalid session response from server.");
    }
    if (state.selfId !== null && state.selfId !== data.device.id) resetTransfers();
    state.csrfToken = data.csrf_token;
    applySelf(data.device);
    return data;
  }

  async function loadInitial() {
    try {
      const response = await fetch("/api/devices", { cache: "no-store" });
      if (response.ok) {
        const data = await response.json();
        state.devices = Array.isArray(data.devices) ? data.devices : [];
        state.selfId = (state.devices.find((device) => device.is_self) || {}).id || null;
        state.selfName = (state.devices.find((device) => device.is_self) || {}).name || "";
        renderDevices();
        renderSelf();
      }
    } catch {
      // WebSocket welcome will repaint; nothing to do here.
    }
  }

  async function loadLanAddresses() {
    try {
      const response = await fetch("/api/lan", { cache: "no-store" });
      if (!response.ok) return;
      const data = await response.json();
      if (!Array.isArray(data.addresses) || data.addresses.length === 0) return;

      els.lanList.replaceChildren();
      for (const address of data.addresses) {
        const item = document.createElement("li");
        const link = document.createElement("a");
        link.className = "lan__link";
        link.href = address;
        link.textContent = address.replace(/^https?:\/\//, "");
        link.rel = "noreferrer";
        link.target = "_blank";
        item.append(link);
        els.lanList.append(item);
      }
      els.lan.hidden = false;
    } catch {
      // Purely informational.
    }
  }

  /* ---------- wiring ---------- */

  els.nameInput.addEventListener("input", () => {
    const current = els.nameInput.value.trim().replace(/\s+/g, " ");
    state.dirty = current !== state.selfName;
    showNameError("");
    updateNameControls();
    renderSelf();
  });

  els.nameInput.addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      event.preventDefault();
      saveName();
    } else if (event.key === "Escape") {
      els.nameInput.value = state.selfName;
      state.dirty = false;
      showNameError("");
      updateNameControls();
      renderSelf();
    }
  });

  els.nameSave.addEventListener("click", () => saveName());

  els.transferFile.addEventListener("change", () => {
    const file = els.transferFile.files[0];
    els.fileSummary.textContent = file ? `${file.name} · ${formatSize(file.size)}` : "Choose a file to see its size.";
    updateSendButton();
  });
  els.transferDevice.addEventListener("change", updateSendButton);
  els.sendForm.addEventListener("submit", createOffer);
  window.setInterval(() => pollTransfers(), 3000);

  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible") {
      send({ type: "ping" });
      pollTransfers();
    }
  });

  window.setInterval(() => {
    if (state.devices.some((device) => device.status === "offline")) {
      renderDevices();
    }
  }, RELATIVE_TIME_REFRESH_MS);

  async function initialize() {
    setConnection("connecting", "Connecting");
    try {
      await bootstrapSession();
    } catch (error) {
      setConnection("offline", "Session unavailable");
      toast((error && error.message) || "Could not start a session.", "error");
      return;
    }
    await loadInitial();
    connect();
    pollTransfers();
  }

  loadLanAddresses();
  initialize();
})();
