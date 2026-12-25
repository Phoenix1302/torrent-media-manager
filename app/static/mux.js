function updateMuxJobsList() {
  const muxJobs = State.jobs.filter(j =>
    j.status === "needs_mux" || j.status === "mux_review" || j.status === "muxing"
  );

  const badge = $("navMuxCount");
  if (badge) badge.textContent = muxJobs.length;
  updateMobileNavCount("mobileNavMux", "🎛️ Mux Studio", muxJobs.length);
  if (!muxJobs.some(j => j.id === State.activeMuxJobId)) {
    State.activeMuxJobId = null;
    $('muxActiveWorkspace').style.display = 'none';
    $('muxEmptyPlaceholder').style.display = 'block';
  }

  const container = $("muxJobsList");
  if (!container) return;

  if (!muxJobs.length) {
    container.innerHTML = `
      <div style="color: var(--muted); font-size: 13px; text-align: center; padding: 20px;">
        Нет релизов, требующих склейки.
      </div>`;
    return;
  }

  container.innerHTML = muxJobs.map(job => {
    const isSelected = job.id === State.activeMuxJobId;
    const statusMap = {
      needs_mux: { class: "badge-purple", text: "Выбор дорожек" },
      muxing: { class: "badge-info", text: "Склейка..." },
      mux_review: { class: "badge-ok", text: "Проверка Result" }
    };
    const s = statusMap[job.status] || { class: "badge", text: job.status };

    return `
      <div class="mux-job-item ${isSelected ? "selected" : ""}" role="button" tabindex="0"
        onclick="openJobInMuxStudio(${job.id})"
        onkeydown="if(event.key==='Enter'||event.key===' '){event.preventDefault();openJobInMuxStudio(${job.id})}">
        <div style="font-weight: 700; font-size: 13px; color: var(--text-bright); margin-bottom: 4px;">
          ${escapeHtml(job.plex_title || job.title)}
        </div>
        <div style="display: flex; justify-content: space-between; align-items: center;">
          <span class="badge ${s.class}">${s.text}</span>
          <span style="font-size: 11px; color: var(--muted);">${escapeHtml(job.media_type || "")}</span>
        </div>
      </div>
    `;
  }).join("");

  // Auto-select first job if none selected
  if (State.currentTab === 'tab-mux' && !State.activeMuxJobId && muxJobs.length) {
    openJobInMuxStudio(muxJobs[0].id);
  }
}

async function openJobInMuxStudio(jobId) {
  State.activeMuxJobId = jobId;
  updateMuxJobsList();
  switchTab("tab-mux");

  const job = State.jobs.find(j => j.id === jobId);
  if (!job) return;

  $("muxEmptyPlaceholder").style.display = "none";
  $("muxActiveWorkspace").style.display = "block";

  $("muxReleaseTitle").textContent = job.plex_title || job.title;
  $("muxReleaseSubtitle").textContent = `ID: #${job.id} • ${job.media_type} • Сезон: ${job.season || 1} • Папка: ${job.staging_path || "—"}`;
  syncMuxControls(job);
  $("muxStatusBadge").textContent = job.status;

  // Check if job is in review
  $("muxReviewNotice").style.display = job.status === "mux_review" ? "block" : "none";
  $("muxResultPath").textContent = `Каталог Result: ${job.mux_result_path || ""}`;
  $("btnConfirmMux").style.display = job.status === "mux_review" ? "inline-flex" : "none";
  $("btnStartMux").style.display = ["needs_mux","mux_review"].includes(job.status) ? "inline-flex" : "none";

  // Check if job is actively muxing
  $("muxProgressBox").style.display = job.status === "muxing" ? "block" : "none";

  // Load track schema
  try {
    const data = await apiRequest(`/api/jobs/${jobId}/tracks`);
    if (data.status === "ok" && State.activeMuxJobId === jobId) {
      initMuxDraftState(jobId, data);
      renderMuxTracks(jobId);
    }
  } catch (err) {}
}

function initMuxDraftState(jobId, data) {
  if (State.muxTrackDrafts[jobId]) return;

  const internal = data.internal_tracks || {};
  const external = data.external_tracks || {};

  const saved = data.selected_tracks?.draft;
  if (saved) {
    State.muxTrackDrafts[jobId] = saved;
    return;
  }
  const draft = {
    videos: external.videos || [],
    videoIDs: (internal.video_tracks || []).map(t => t.id),
    differences: external.differences || [],
    internalAudio: (internal.audio_tracks || []).map(t => ({
      ...t,
      keep: true,
      isDefault: Boolean(t.default_track)
    })),
    internalSubs: (internal.subtitle_tracks || []).map(t => ({
      ...t,
      keep: true,
      isDefault: Boolean(t.default_track),
      isForced: Boolean(t.forced_track)
    })),
    externalAudio: (external.audio_groups || []).map(g => ({
      ...g,
      selected: true,
      customName: g.name || "RUS Dub",
      language: "rus",
      delayMs: 0,
      isDefault: false
    })),
    externalSubs: (external.subtitle_groups || []).map(g => ({
      ...g,
      selected: true,
      customName: g.name || "RUS Sub",
      language: "rus",
      delayMs: 0,
      isDefault: false,
      isForced: false
    }))
  };

  State.muxTrackDrafts[jobId] = draft;
}

function renderMuxTracks(jobId) {
  const draft = State.muxTrackDrafts[jobId];
  if (!draft) return;

  // 1. Render Internal Tracks
  const internalContainer = $("internalTracksContainer");
  let details = $('muxMapping');
  if (!details) {
    details = document.createElement('details');
    details.id = 'muxMapping';
    internalContainer.before(details);
  }
  details.innerHTML = '<summary>Сопоставление по сериям</summary>';
  for (const diff of draft.differences) {
    const warning = document.createElement('p');
    warning.textContent = `Отличается состав дорожек ${diff.video}: ${JSON.stringify(diff.tracks)}`;
    details.append(warning);
    details.open = true;
  }
  for (const group of [...draft.externalAudio, ...draft.externalSubs]) {
    group.mapping ||= {};
    for (const video of draft.videos) {
      const row = document.createElement('label');
      row.className = 'mux-mapping-row';
      row.textContent = `${group.name}: ${video.relative_path}`;
      const select = document.createElement('select');
      select.add(new Option('Автоматически', ''));
      for (const file of group.files) select.add(new Option(file.relative_path, file.relative_path));
      select.value = group.mapping[video.relative_path] || '';
      select.onchange = () => { group.mapping[video.relative_path] = select.value; };
      row.append(select);
      details.append(row);
    }
  }
  let internalHtml = "";

  if (!draft.internalAudio.length && !draft.internalSubs.length) {
    internalHtml = `<div style="color: var(--muted); font-size: 12px;">Внутренние аудио и субтитры не обнаружены.</div>`;
  } else {
    draft.internalAudio.forEach((t, i) => {
      internalHtml += `
        <div class="track-row-item ${t.keep ? "" : "excluded"}">
          <div class="track-drag-handle">
            <button class="reorder-btn" title="Поднять дорожку" onclick="moveTrack(${jobId}, 'internalAudio', ${i}, -1)">▲</button>
            <button class="reorder-btn" title="Опустить дорожку" onclick="moveTrack(${jobId}, 'internalAudio', ${i}, 1)">▼</button>
          </div>
          <div class="track-details">
            <div class="track-title-row">
              <span class="badge badge-purple">Audio #${t.id}</span>
              <span class="track-main-name">${escapeHtml(t.name || "Track " + t.id)}</span>
              <span class="badge">${escapeHtml(t.codec || "audio")}</span>
              <span class="badge">${escapeHtml(t.channel_layout || t.channels + " ch")}</span>
              <span class="badge">${escapeHtml(t.language || "und")}</span>
            </div>
          </div>
          <div class="track-controls-col">
            <label class="checkbox-row" style="margin: 0;">
              <input type="checkbox" ${t.keep ? "checked" : ""} onchange="updateTrackFlag(${jobId}, 'internalAudio', ${i}, 'keep', this.checked)">
              <span>Оставить</span>
            </label>
            <label class="checkbox-row" style="margin: 0;">
              <input type="radio" name="defaultAudio" ${t.isDefault ? "checked" : ""} onchange="setDefaultAudio(${jobId}, 'internal', ${i})">
              <span>По умолчанию</span>
            </label>
          </div>
        </div>
      `;
    });

    draft.internalSubs.forEach((t, i) => {
      internalHtml += `
        <div class="track-row-item ${t.keep ? "" : "excluded"}">
          <div class="track-drag-handle">
            <button class="reorder-btn" title="Поднять дорожку" onclick="moveTrack(${jobId}, 'internalSubs', ${i}, -1)">▲</button>
            <button class="reorder-btn" title="Опустить дорожку" onclick="moveTrack(${jobId}, 'internalSubs', ${i}, 1)">▼</button>
          </div>
          <div class="track-details">
            <div class="track-title-row">
              <span class="badge badge-info">Sub #${t.id}</span>
              <span class="track-main-name">${escapeHtml(t.name || "Subtitle " + t.id)}</span>
              <span class="badge">${escapeHtml(t.codec || "sub")}</span>
              <span class="badge">${escapeHtml(t.language || "und")}</span>
            </div>
          </div>
          <div class="track-controls-col">
            <label class="checkbox-row" style="margin: 0;">
              <input type="checkbox" ${t.keep ? "checked" : ""} onchange="updateTrackFlag(${jobId}, 'internalSubs', ${i}, 'keep', this.checked)">
              <span>Оставить</span>
            </label>
            <label class="checkbox-row" style="margin: 0;">
              <input type="radio" name="defaultSub" ${t.isDefault ? "checked" : ""} onchange="setDefaultSub(${jobId}, 'internal', ${i})">
              <span>По умолчанию</span>
            </label>
            <label class="checkbox-row" style="margin: 0;">
              <input type="checkbox" ${t.isForced ? "checked" : ""} onchange="updateTrackFlag(${jobId}, 'internalSubs', ${i}, 'isForced', this.checked)">
              <span>Forced</span>
            </label>
          </div>
        </div>
      `;
    });
  }
  internalContainer.innerHTML = internalHtml;

  // 2. Render External Tracks
  const externalContainer = $("externalTracksContainer");
  let externalHtml = "";

  if (!draft.externalAudio.length && !draft.externalSubs.length) {
    externalHtml = `<div style="color: var(--muted); font-size: 12px;">Внешние файлы дорожек в релизе не найдены.</div>`;
  } else {
    draft.externalAudio.forEach((g, i) => {
      externalHtml += `
        <div class="track-row-item ${g.selected ? "" : "excluded"}">
          <div class="track-drag-handle">
            <button class="reorder-btn" title="Поднять дорожку" onclick="moveTrack(${jobId}, 'externalAudio', ${i}, -1)">▲</button>
            <button class="reorder-btn" title="Опустить дорожку" onclick="moveTrack(${jobId}, 'externalAudio', ${i}, 1)">▼</button>
          </div>
          <div class="track-details">
            <div class="track-title-row">
              <span class="badge badge-ok">Внешнее Аудио</span>
              <span class="track-main-name">${escapeHtml(g.name || "External Audio")} (${g.file_count || 1} ф.)</span>
            </div>
            <div class="track-custom-fields">
              <input type="text" style="max-width: 180px; margin: 0; padding: 6px 10px; font-size: 12px;"
                value="${escapeHtml(g.customName)}" placeholder="Имя дорожки"
                oninput="updateTrackProp(${jobId}, 'externalAudio', ${i}, 'customName', this.value)">
              <select style="max-width: 140px; margin: 0; padding: 6px 10px; font-size: 12px;"
                onchange="updateTrackProp(${jobId}, 'externalAudio', ${i}, 'language', this.value)">
                <option value="rus" ${g.language === "rus" ? "selected" : ""}>Русский (rus)</option>
                <option value="eng" ${g.language === "eng" ? "selected" : ""}>English (eng)</option>
                <option value="ukr" ${g.language === "ukr" ? "selected" : ""}>Українська (ukr)</option>
                <option value="jpn" ${g.language === "jpn" ? "selected" : ""}>日本語 (jpn)</option>
                <option value="ger" ${g.language === "ger" ? "selected" : ""}>Deutsch (ger)</option>
                <option value="fre" ${g.language === "fre" ? "selected" : ""}>Français (fre)</option>
                <option value="und" ${g.language === "und" ? "selected" : ""}>Другой (und)</option>
              </select>
              <input type="number" style="max-width: 100px; margin: 0; padding: 6px 10px; font-size: 12px;"
                value="${g.delayMs || 0}" placeholder="Delay ms" title="Задержка звука (--sync) в мс"
                oninput="updateTrackProp(${jobId}, 'externalAudio', ${i}, 'delayMs', Number(this.value))">
              <span style="font-size: 11px; color: var(--muted);">ms</span>
            </div>
          </div>
          <div class="track-controls-col">
            <label class="checkbox-row" style="margin: 0;">
              <input type="checkbox" ${g.selected ? "checked" : ""} onchange="updateTrackFlag(${jobId}, 'externalAudio', ${i}, 'selected', this.checked)">
              <span>Включить</span>
            </label>
            <label class="checkbox-row" style="margin: 0;">
              <input type="radio" name="defaultAudio" ${g.isDefault ? "checked" : ""} onchange="setDefaultAudio(${jobId}, 'external', ${i})">
              <span>По умолчанию</span>
            </label>
          </div>
        </div>
      `;
    });

    draft.externalSubs.forEach((g, i) => {
      externalHtml += `
        <div class="track-row-item ${g.selected ? "" : "excluded"}">
          <div class="track-drag-handle">
            <button class="reorder-btn" title="Поднять дорожку" onclick="moveTrack(${jobId}, 'externalSubs', ${i}, -1)">▲</button>
            <button class="reorder-btn" title="Опустить дорожку" onclick="moveTrack(${jobId}, 'externalSubs', ${i}, 1)">▼</button>
          </div>
          <div class="track-details">
            <div class="track-title-row">
              <span class="badge badge-info">Внешние Субтитры</span>
              <span class="track-main-name">${escapeHtml(g.name || "External Subtitles")} (${g.file_count || 1} ф.)</span>
            </div>
            <div class="track-custom-fields">
              <input type="text" style="max-width: 180px; margin: 0; padding: 6px 10px; font-size: 12px;"
                value="${escapeHtml(g.customName)}" placeholder="Имя дорожки"
                oninput="updateTrackProp(${jobId}, 'externalSubs', ${i}, 'customName', this.value)">
              <select style="max-width: 140px; margin: 0; padding: 6px 10px; font-size: 12px;"
                onchange="updateTrackProp(${jobId}, 'externalSubs', ${i}, 'language', this.value)">
                <option value="rus" ${g.language === "rus" ? "selected" : ""}>Русский (rus)</option>
                <option value="eng" ${g.language === "eng" ? "selected" : ""}>English (eng)</option>
                <option value="ukr" ${g.language === "ukr" ? "selected" : ""}>Українська (ukr)</option>
                <option value="jpn" ${g.language === "jpn" ? "selected" : ""}>日本語 (jpn)</option>
                <option value="und" ${g.language === "und" ? "selected" : ""}>Другой (und)</option>
              </select>
              <input type="number" style="max-width: 100px; margin: 0; padding: 6px 10px; font-size: 12px;"
                value="${g.delayMs || 0}" placeholder="Delay ms" title="Смещение субтитров (--sync) в мс"
                oninput="updateTrackProp(${jobId}, 'externalSubs', ${i}, 'delayMs', Number(this.value))">
              <span style="font-size: 11px; color: var(--muted);">ms</span>
            </div>
          </div>
          <div class="track-controls-col">
            <label class="checkbox-row" style="margin: 0;">
              <input type="checkbox" ${g.selected ? "checked" : ""} onchange="updateTrackFlag(${jobId}, 'externalSubs', ${i}, 'selected', this.checked)">
              <span>Включить</span>
            </label>
            <label class="checkbox-row" style="margin: 0;">
              <input type="radio" name="defaultSub" ${g.isDefault ? "checked" : ""} onchange="setDefaultSub(${jobId}, 'external', ${i})">
              <span>По умолчанию</span>
            </label>
            <label class="checkbox-row" style="margin: 0;">
              <input type="checkbox" ${g.isForced ? "checked" : ""} onchange="updateTrackFlag(${jobId}, 'externalSubs', ${i}, 'isForced', this.checked)">
              <span>Forced</span>
            </label>
          </div>
        </div>
      `;
    });
  }
  externalContainer.innerHTML = externalHtml;
}

function moveTrack(jobId, arrayKey, index, delta) {
  const draft = State.muxTrackDrafts[jobId];
  if (!draft || !draft[arrayKey]) return;
  const arr = draft[arrayKey];
  const newIndex = index + delta;
  if (newIndex < 0 || newIndex >= arr.length) return;
  const [item] = arr.splice(index, 1);
  arr.splice(newIndex, 0, item);
  renderMuxTracks(jobId);
}

function updateTrackFlag(jobId, arrayKey, index, propKey, value) {
  const draft = State.muxTrackDrafts[jobId];
  if (draft && draft[arrayKey] && draft[arrayKey][index]) {
    draft[arrayKey][index][propKey] = value;
    renderMuxTracks(jobId);
  }
}

function updateTrackProp(jobId, arrayKey, index, propKey, value) {
  const draft = State.muxTrackDrafts[jobId];
  if (draft && draft[arrayKey] && draft[arrayKey][index]) {
    draft[arrayKey][index][propKey] = value;
  }
}

function setDefaultAudio(jobId, sourceKind, index) {
  const draft = State.muxTrackDrafts[jobId];
  if (!draft) return;
  draft.internalAudio.forEach((t, i) => t.isDefault = (sourceKind === 'internal' && i === index));
  draft.externalAudio.forEach((g, i) => g.isDefault = (sourceKind === 'external' && i === index));
  renderMuxTracks(jobId);
}

function setDefaultSub(jobId, sourceKind, index) {
  const draft = State.muxTrackDrafts[jobId];
  if (!draft) return;
  draft.internalSubs.forEach((t, i) => t.isDefault = (sourceKind === 'internal' && i === index));
  draft.externalSubs.forEach((g, i) => g.isDefault = (sourceKind === 'external' && i === index));
  renderMuxTracks(jobId);
}

async function cancelCurrentMux() {
  await apiRequest(`/api/jobs/${State.activeMuxJobId}/cancel-mux`, { method: 'POST' });
  await fetchJobs();
}

function syncMuxControls(job) {
  $('muxWarning').textContent = job.error || '';
  $('cancelMux').style.display = job.status === 'muxing' ? 'inline-flex' : 'none';
  $('skipMux').style.display = job.status === 'needs_mux' ? 'inline-flex' : 'none';
  $('muxProgressBox').style.display = job.status === 'muxing' ? 'block' : 'none';
  $('muxResultPath').textContent = `Каталог Result: ${job.mux_result_path || ''}`;
}

async function handleStartMux() {
  const jobId = State.activeMuxJobId;
  if (!jobId) return;
  const draft = State.muxTrackDrafts[jobId];
  if (!draft) return;

  const payload = {
    draft,
    keep_internal_audio_ids: draft.internalAudio.filter(t => t.keep).map(t => t.id),
    forced_internal_subtitle_ids: draft.internalSubs.filter(t => t.keep && t.isForced).map(t => t.id),
    keep_internal_subtitle_ids: draft.internalSubs.filter(t => t.keep).map(t => t.id),
    audio: draft.externalAudio.filter(g => g.selected).map(g => ({
      group_id: g.id,
      mapping: g.mapping || {},
      track_name: g.customName || "RUS Dub",
      language: g.language || "rus",
      is_default: Boolean(g.isDefault),
      sync_ms: g.delayMs || 0
    })),
    subtitles: draft.externalSubs.filter(g => g.selected).map(g => ({
      group_id: g.id,
      mapping: g.mapping || {},
      track_name: g.customName || "RUS Sub",
      language: g.language || "rus",
      is_default: Boolean(g.isDefault),
      is_forced: Boolean(g.isForced),
      sync_ms: g.delayMs || 0
    }))
  };

  // Set default track specs
  const defAudioInt = draft.internalAudio.findIndex(t => t.isDefault && t.keep);
  if (defAudioInt >= 0) {
    payload.default_audio_track_spec = [0, draft.internalAudio[defAudioInt].id];
  }

  const defSubInt = draft.internalSubs.findIndex(t => t.isDefault && t.keep);
  if (defSubInt >= 0) {
    payload.default_subtitle_track_spec = [0, draft.internalSubs[defSubInt].id];
  }

  // Compute track ordering
  const trackOrder = draft.videoIDs.map(id => `0:${id}`);
  draft.internalAudio.forEach(t => {
    if (t.keep) trackOrder.push(`0:${t.id}`);
  });

  let extSourceIdx = 1;
  draft.externalAudio.forEach(g => {
    if (g.selected) {
      trackOrder.push(`${extSourceIdx}:0`);
      if (g.isDefault) payload.default_audio_track_spec = [extSourceIdx, 0];
      extSourceIdx++;
    }
  });

  draft.internalSubs.forEach(t => {
    if (t.keep) trackOrder.push(`0:${t.id}`);
  });

  draft.externalSubs.forEach(g => {
    if (g.selected) {
      trackOrder.push(`${extSourceIdx}:0`);
      if (g.isDefault) payload.default_subtitle_track_spec = [extSourceIdx, 0];
      extSourceIdx++;
    }
  });

  payload.track_order = trackOrder;

  const formData = new FormData();
  formData.append("selected_tracks_json", JSON.stringify(payload));

  await apiRequest(`/api/jobs/${jobId}/start-mux`, { method: "POST", body: formData });
  Toast.success("Склейка mkvmerge запущена в фоне");

  $("muxProgressBox").style.display = "block";
  $("btnStartMux").style.display = "none";
  fetchJobs();
}

function showImportResult(result) {
  if (result.status === 'ok') Toast.success('Релиз в медиатеке');
  else Toast.warn(result.status === 'import_review' ? 'Проверьте план импорта' : 'Импорт ожидает в очереди');
}

async function skipMuxing(jobId) {
  if (!jobId) return;
  const ok = await Modal.confirm({
    title: "Пропуск склейки дорожек",
    message: "Оставить исходные файлы без склейки дорожек и перенести в библиотеку?",
    confirmText: "Импортировать без склейки",
    cancelText: "Отмена",
    danger: false,
  });
  if (!ok) return;

  const result = await apiRequest(`/api/jobs/${jobId}/skip-mux`, { method: "POST" });
  showImportResult(result);
  fetchJobs();
  switchTab("tab-jobs");
}
window.skipMuxing = skipMuxing;

async function handleSkipMux() {
  const jobId = State.activeMuxJobId;
  if (!jobId) return;
  await skipMuxing(jobId);
}
window.handleSkipMux = handleSkipMux;

async function handleConfirmMux() {
  const jobId = State.activeMuxJobId;
  if (!jobId) return;
  await confirmMuxImport(jobId);
}
window.handleConfirmMux = handleConfirmMux;

async function confirmMuxImport(jobId) {
  if (!jobId) return;
  const ok = await Modal.confirm({
    title: "Подтверждение импорта",
    message: "Импортировать результат склейки в библиотеку?",
    confirmText: "Импортировать в медиатеку",
    cancelText: "Отмена",
    danger: false,
  });
  if (!ok) return;

  const result = await apiRequest(`/api/jobs/${jobId}/confirm-mux`, { method: "POST" });
  showImportResult(result);
  fetchJobs();
  switchTab("tab-jobs");
}
window.confirmMuxImport = confirmMuxImport;

/* ==========================================================================
   TORRENTS MANAGEMENT (TAB 4)
   ========================================================================== */
