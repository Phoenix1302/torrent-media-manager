async function fetchTorrents(notify = false) {
  try {
    const data = await apiRequest("/api/torrents", {}, true);
    if (data.status === "ok") {
      State.torrents = data.items || [];
      renderTorrents();
      if (notify) Toast.success("Раздачи обновлены");
    }
  } catch (err) {}
}

function renderTorrents() {
  const root = $("torrentsListContainer");
  const countEl = $("navTorrentsCount");
  const items = State.torrents;
  if (countEl) countEl.textContent = items.length;
  updateMobileNavCount("mobileNavTorrents", "⬇️ Раздачи qBit", items.length);

  if (!items.length) {
    root.innerHTML = `<div style="text-align: center; color: var(--muted); padding: 40px;">Активных раздач нет.</div>`;
    $("btnDeleteTorrent").style.display = "none";
    return;
  }

  root.innerHTML = items.map(t => {
    const isSelected = t.hash === State.selectedTorrentHash;
    const progress = Math.min(Math.max(Number(t.progress || 0), 0), 100);
    const speed = t.dlspeed ? `↓ ${formatBytes(t.dlspeed)}/s` : "";
    const upspeed = t.upspeed ? `↑ ${formatBytes(t.upspeed)}/s` : "";

    return `
      <div class="torrent-card ${isSelected ? "selected" : ""}" role="button" tabindex="0"
        onclick="selectTorrentCard('${escapeHtml(t.hash)}')"
        onkeydown="if(event.key==='Enter'||event.key===' '){event.preventDefault();selectTorrentCard('${escapeHtml(t.hash)}')}">
        <div class="torrent-title">${escapeHtml(t.name)}</div>
        <div class="torrent-meta">
          <span class="badge badge-purple">${escapeHtml(t.state || "unknown")}</span>
          ${t.category ? `<span class="badge badge-info">🏷️ ${escapeHtml(t.category)}</span>` : ""}
          <span>${progress.toFixed(1)}%</span>
          <span>${formatBytes(t.size)}</span>
          ${speed ? `<span style="color: #6ee7b7;">${speed}</span>` : ""}
          ${upspeed ? `<span style="color: #93c5fd;">${upspeed}</span>` : ""}
          ${t.eta_text ? `<span>ETA: ${escapeHtml(t.eta_text)}</span>` : ""}
          <span>Hash: <code>${(t.hash || "").slice(0, 8)}</code></span>
        </div>
        <div class="progress-track">
          <div class="progress-fill" style="width: ${progress}%"></div>
        </div>
      </div>
    `;
  }).join("");

  const hasSelection = Boolean(State.selectedTorrentHash);
  const btnDelete = $("btnDeleteTorrent");
  const btnCreate = $("btnCreateJobFromTorrent");
  if (btnDelete) btnDelete.style.display = hasSelection ? "inline-flex" : "none";
  if (btnCreate) btnCreate.style.display = hasSelection ? "inline-flex" : "none";
}

function selectTorrentCard(hash) {
  State.selectedTorrentHash = State.selectedTorrentHash === hash ? null : hash;
  renderTorrents();
}

async function handleCreateJobFromTorrent() {
  const hash = State.selectedTorrentHash;
  if (!hash) return;
  const torrent = State.torrents.find(t => t.hash === hash);
  if (!torrent) return;

  const rawName = torrent.name || "";
  const qbitRawCategory = torrent.category || "";
  let qbitMappedType = null;

  let cleanTitle = rawName;
  let detectedType = "movie";
  let analysis = {};

  try {
    const cleanRes = await apiRequest(`/api/clean-title?title=${encodeURIComponent(rawName)}&category=${encodeURIComponent(qbitRawCategory)}&torrent_hash=${encodeURIComponent(hash)}`, {}, true);
    if (cleanRes.status === "ok") {
      analysis = cleanRes;
      qbitMappedType = cleanRes.category_type;
      cleanTitle = cleanRes.cleaned_title || cleanTitle;
      detectedType = cleanRes.recommended_media_type || "movie";
    }
  } catch (_) {
    Toast.warn('Не удалось проверить файлы. Повторите создание задачи после подключения qBittorrent.');
    return;
  }

  // Interactive modal with category selector pre-selected from qBittorrent category!
  const userChoice = await Modal.createJob({
    cleanTitle: cleanTitle,
    qbitCategory: qbitMappedType,
    detectedCategory: detectedType,
    hash: hash, analysis
  });

  if (!userChoice) return;

  const fd = new FormData();
  fd.append("torrent_hash", hash);
  fd.append("media_type", userChoice.mediaType);
  fd.append("title", userChoice.title || cleanTitle);
  fd.append("plex_title", userChoice.title || cleanTitle);
  fd.append("year", userChoice.year);
  fd.append('year_source', userChoice.year === analysis.year ? analysis.year_source || '' : 'manual');
  fd.append('season_year', analysis.season_year || '');
  fd.append('edition_year', analysis.edition_year || '');
  fd.append('media_format', userChoice.format);
  fd.append("season", userChoice.season);
  fd.append("episode", userChoice.episode);
  fd.append("start_episode", userChoice.episode);
  fd.append('number_locks', userChoice.locks);
  fd.append("episode_title", "");
  fd.append("season_pack", userChoice.pack);
  fd.append('review_required', userChoice.review);

  const res = await apiRequest("/api/jobs", { method: "POST", body: fd });
  if (res.status === "ok") {
    Toast.success(`Задача импорта создана: ${userChoice.title} (${userChoice.mediaType})`);
    fetchJobs();
    switchTab("tab-jobs");
  }
}
window.handleCreateJobFromTorrent = handleCreateJobFromTorrent;

async function handleDeleteTorrent(targetHash) {
  const hash = targetHash || State.selectedTorrentHash;
  if (!hash) return;
  const torrent = State.torrents.find(t => t.hash === hash);
  const name = torrent ? (torrent.name || hash) : hash;

  const choice = await Modal.deleteTorrent({ name, hash });
  if (choice === "cancel") return;

  const deleteFiles = (choice === "both");
  const options = {method:'DELETE'};
  if (deleteFiles) {
    const {files} = await apiRequest(`/api/torrents/${hash}/files`);
    const names = files.map(item => item.name);
    if (!names.length || !window.confirm(`Удалить файлы раздачи (${names.length})?\n${names.join('\n')}`)) return;
    options.headers = {'Content-Type':'application/json'};
    options.body = JSON.stringify(names);
  }
  await apiRequest(`/api/torrents/${hash}?delete_files=${deleteFiles}`, options);
  Toast.success(deleteFiles ? "Раздача и скачанные файлы удалены" : "Раздача удалена из клиента");
  if (State.selectedTorrentHash === hash) {
    State.selectedTorrentHash = null;
  }
  fetchTorrents();
}
window.handleDeleteTorrent = handleDeleteTorrent;

/* ==========================================================================
   IMPORT HISTORY (TAB 5)
   ========================================================================== */
async function fetchHistory(notify = false) {
  try {
    const data = await apiRequest("/api/history?limit=100", {}, true);
    if (data.status === "ok") {
      State.history = data.items || [];
      renderHistory();
      if (notify) Toast.success("История обновлена");
    }
  } catch (err) {}
}

function renderHistory() {
  const tbody = $("historyTableBody");
  const items = State.history;
  const countEl = $("navHistoryCount");
  if (countEl) countEl.textContent = items.length;
  updateMobileNavCount("mobileNavHistory", "📜 История", items.length);

  if (!items.length) {
    tbody.innerHTML = `
      <tr>
        <td colspan="7" style="text-align: center; color: var(--muted); padding: 30px;">
          История импортов пуста.
        </td>
      </tr>`;
    return;
  }

  tbody.innerHTML = items.map(h => {
    const title = escapeHtml(h.plex_title || h.title || "—");
    const date = h.imported_at ? new Date(h.imported_at).toLocaleString() : "—";
    const mode = h.details?.mode || "normal";
    const modeBadges = {
      normal_auto_import: '<span class="badge badge-ok">Автоимпорт</span>',
      selective_staging: '<span class="badge badge-ok">Выборочный</span>',
      confirm_mux: '<span class="badge badge-purple">Muxed</span>',
      skip_mux: '<span class="badge badge-info">Skip Mux</span>',
      normal: '<span class="badge badge-ok">Normal</span>'
    };

    const episodic = h.details?.media_format ? h.details.media_format === 'tv' : ['tv', 'anime'].includes(h.media_type);
    const seasonText = episodic
      ? `S${String(h.season ?? 1).padStart(2, "0")}E${String(h.episode ?? 1).padStart(2, "0")}`
      : "—";

    return `
      <tr>
        <td style="white-space: nowrap; font-variant-numeric: tabular-nums;">${date}</td>
        <td style="font-weight: 700; color: var(--text-bright);">${title}</td>
        <td><span class="badge">${escapeHtml(h.media_type || "")}</span></td>
        <td>${seasonText}</td>
        <td>${modeBadges[mode] || `<span class="badge">${escapeHtml(mode)}</span>`}</td>
        <td><code style="font-size: 11px;">${escapeHtml((h.torrent_hash || "").slice(0, 8))}</code></td>
        <td style="color: var(--muted); font-size: 11px;">
          ${h.details?.result?.imported_items?.length ? `<details><summary>Файлов: ${h.details.result.imported_items.length}</summary>${h.details.result.imported_items.map(item => escapeHtml(item.target)).join('<br>')}</details>` : 'Готово'}
        </td>
      </tr>
    `;
  }).join("");
}

/* ==========================================================================
   DISK USAGE STATS
   ========================================================================== */
async function fetchDisk() {
  try {
    const data = await apiRequest("/api/disk", {}, true);
    if (data.status === "ok") {
      updateDiskDisplay(data);
    }
  } catch (err) {}
}

function updateDiskDisplay(d) {
  if (!d) return;
  State.disk = d;
  renderDiskWidget($('downloadDisk'), d.downloads);
  renderDiskWidget($('mediaDisk'), d);
}

function renderDiskWidget(widget, disk) {
  const available = !disk?.error && disk?.status !== 'error' && Number.isFinite(disk?.free);
  const free = widget.querySelector('.disk-widget-free');
  const total = widget.querySelector('.disk-widget-total');
  const reserve = widget.querySelector('.disk-widget-reserve');
  const bar = widget.querySelector('.disk-mini-bar');
  widget.classList.toggle('unavailable', !available);
  free.textContent = available ? `${formatSizeRu(disk.free)} свободно` : 'Недоступен';
  total.hidden = !available || !Number.isFinite(disk.total);
  total.textContent = total.hidden ? '' : `Всего: ${formatSizeRu(disk.total)}`;
  reserve.hidden = !available || !Number.isFinite(disk.reserve);
  reserve.textContent = reserve.hidden ? '' : `Резерв: ${formatSizeRu(disk.reserve)}`;
  bar.hidden = !available;
  const used = available && disk.total > 0 && Number.isFinite(disk.used) ? 100 * disk.used / disk.total : 0;
  bar.firstElementChild.style.width = `${Math.min(Math.max(used, 0), 100)}%`;
}

/* ==========================================================================
   SERVER-SENT EVENTS (SSE) /api/events REAL-TIME STREAM
   ========================================================================== */
function initSSE() {
  if (!window.EventSource) {
    setInterval(fetchTorrents, 10000);
    setInterval(fetchJobs, 10000);
    setInterval(fetchDisk, 30000);
    return;
  }

  if (State.sseEventSource) {
    State.sseEventSource.close();
  }

  const sse = new EventSource("/api/events");
  State.sseEventSource = sse;

  sse.onopen = () => {
    setRealtimeStatus("connected");
  };

  sse.onmessage = (e) => {
    try {
      const payload = JSON.parse(e.data);
      if (payload.type === "tick") {
        handleSSETick(payload);
      }
    } catch (err) {}
  };

  sse.onerror = () => {
    setRealtimeStatus("reconnecting");
    $('qbitStatusPill').textContent = 'qBit: данные устарели';
    $('qbitStatusPill').className = 'status-pill pending';
    $('jobsStale').textContent = 'Связь прервана. Список задач может быть устаревшим.';
  };
}

function setRealtimeStatus(status) {
  const pill = $("realtimeStatus");
  const txt = $("realtimeText");
  if (!pill || !txt) return;

  const states = {
    connected: ['online', 'Автообновление'],
    reconnecting: ['pending', 'Переподключение…'],
    disconnected: ['offline', 'Нет связи'],
  };
  const [tone, label] = states[status] || states.disconnected;
  pill.className = `status-pill ${tone}`;
  txt.textContent = label;
}

function handleSSETick(tick) {
  // 1. Disk
  if (tick.disk) updateDiskDisplay(tick.disk);

  // 2. Torrents
  if (Array.isArray(tick.torrents)) {
    State.torrents = tick.torrents;
    $("qbitStatusPill").className = "status-pill online";
    $("qbitStatusPill").textContent = "qBit: онлайн";

    const countEl = $("navTorrentsCount");
    if (countEl) countEl.textContent = tick.torrents.length;
    updateMobileNavCount("mobileNavTorrents", "⬇️ Раздачи qBit", tick.torrents.length);

    if (State.currentTab === "tab-torrents" && !State.selectedTorrentHash) {
      renderTorrents();
    }
  } else {
    $("qbitStatusPill").className = "status-pill offline";
    $("qbitStatusPill").textContent = "qBit: офлайн";
  }

  if (tick.torrents_updated) {
    $('qbitStatusPill').title = `Последние данные: ${new Date(tick.torrents_updated * 1000).toLocaleString()}`;
  }
  // 3. Jobs
  const lastUpdate = tick.jobs_updated ? new Date(tick.jobs_updated * 1000).toLocaleString() : 'нет данных';
  $('jobsStale').textContent = Array.isArray(tick.jobs) ? '' : `Задачи недоступны. Последнее обновление: ${lastUpdate}`;
  if (Array.isArray(tick.jobs) && JSON.stringify(State.jobs) !== JSON.stringify(tick.jobs)) {
    const prevCount = State.jobs.length;
    State.jobs = tick.jobs;
      const countEl = $("navJobsCount");
      if (countEl) countEl.textContent = tick.jobs.length;
      updateMobileNavCount("mobileNavJobs", "📋 Задачи импорта", tick.jobs.length);

    if (prevCount > 0 && tick.jobs.length < prevCount) {
      fetchHistory();
    }

    updateMuxJobsList();

    if (State.currentTab === "tab-jobs") {
      const isActivelySelecting = document.querySelector(".job-file-chk:focus");
      if (!isActivelySelecting) {
        renderJobs();
      }
    }
  }

  // 4. Active Muxing Progress & Status Sync
  if (State.activeMuxJobId) {
    const activeJob = State.jobs.find(j => j.id === State.activeMuxJobId);
    if (activeJob) {
      syncMuxControls(activeJob);
      $("muxStatusBadge").textContent = activeJob.status;
      $("muxReviewNotice").style.display = activeJob.status === "mux_review" ? "block" : "none";
      $("btnConfirmMux").style.display = activeJob.status === "mux_review" ? "inline-flex" : "none";
      $("btnStartMux").style.display = ["needs_mux","mux_review"].includes(activeJob.status) ? "inline-flex" : "none";
    }

    if (tick.active_mux && tick.active_mux[State.activeMuxJobId]) {
      const prog = tick.active_mux[State.activeMuxJobId];
      updateActiveMuxProgressUI(prog);
    }
  }
}

function updateActiveMuxProgressUI(prog) {
  if (!prog) return;

  const pBox = $("muxProgressBox");
  if (pBox) pBox.style.display = prog.status === "muxing" ? "block" : "none";

  const overall = Number(prog.overall_percent || 0).toFixed(1);
  const curr = Number(prog.current_percent || 0).toFixed(1);

  $("muxProgressPercent").textContent = `${overall}%`;
  $("muxBarFill").style.width = `${overall}%`;

  const fIdx = prog.current_file_index || 1;
  const fTot = prog.total_files || 1;
  $("muxProgressText").textContent = `Склейка контейнеров: ${overall}% (Файл ${fIdx} из ${fTot})`;
  $("muxCurrentFileName").textContent = prog.current_file_name ? `Текущий: ${prog.current_file_name} (${curr}%)` : "";

  if (prog.log && prog.log.length) {
    const consoleEl = $("muxLogConsole");
    consoleEl.textContent = prog.log.slice(-100).join("\n");
    consoleEl.scrollTop = consoleEl.scrollHeight;
  }

  if (prog.status === "completed") {
    fetchJobs();
  }
}

/* ==========================================================================
   EVENT DELEGATION & LISTENERS
   ========================================================================== */
document.addEventListener("change", (e) => {
  if (e.target.classList.contains("job-file-chk")) {
    const jobId = e.target.dataset.jobId;
    const fileIdx = Number(e.target.dataset.fileIdx);
    const draft = State.fileDrafts[String(jobId)];
    if (draft) {
      if (!draft.selectedIds) draft.selectedIds = [];
      if (e.target.checked) {
        if (!draft.selectedIds.includes(fileIdx)) draft.selectedIds.push(fileIdx);
      } else {
        draft.selectedIds = draft.selectedIds.filter(id => id !== fileIdx);
      }
    }
  }
});

/* ==========================================================================
   INITIALIZATION
   ========================================================================== */
document.addEventListener("DOMContentLoaded", () => {
  const footerHost = document.getElementById("footerHostDisplay");
  if (footerHost) {
    footerHost.textContent = window.location.host || "Host mode";
  }

  setupDropzone();
  onMediaTypeChange();

  const initialTab = window.location.hash ? window.location.hash.replace("#", "") : "tab-add";
  switchTab(initialTab);

  fetchDisk();
  fetchJobs();
  fetchTorrents();
  fetchHistory();

  initSSE();
});
