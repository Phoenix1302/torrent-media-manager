async function fetchJobs(notify = false) {
  try {
    if (notify) {
      try {
        await apiRequest("/api/jobs/trigger-check", { method: "POST" }, true);
        await new Promise(r => setTimeout(r, 500));
      } catch (_) {}
    }
    const data = await apiRequest("/api/jobs", {}, true);
    if (data.status === "ok") {
      State.jobs = data.items || [];
      renderJobs();
      updateMuxJobsList();
      if (notify) Toast.success("Список задач обновлен");
    }
  } catch (err) {}
}

function filterJobs(status) {
  State.filterJobsStatus = status;
  document.querySelectorAll("#jobsFilterBar .filter-btn").forEach(b => {
    b.classList.toggle("active", b.dataset.filter === status);
  });
  renderJobs();
}

function renderJobs() {
  const root = $("jobsListContainer");
  const countEl = $("navJobsCount");
  const allJobs = State.jobs;
  if (countEl) countEl.textContent = allJobs.length;
  updateMobileNavCount("mobileNavJobs", "📋 Задачи импорта", allJobs.length);

  let filtered = allJobs;
  if (State.filterJobsStatus !== "all") {
    filtered = allJobs.filter(j => j.status === State.filterJobsStatus);
  }

  if (!filtered.length) {
    root.innerHTML = `
      <div style="text-align: center; color: var(--muted); padding: 40px; line-height: 1.6;">
        ${allJobs.length ? "Нет задач с выбранным статусом." : 'Очередь активных задач пуста.<br><span style="font-size: 13px;">Все выполненные релизы перенесены в <a href="javascript:void(0)" onclick="switchTab(\'tab-history\')" style="color: var(--accent); text-decoration: underline; font-weight: 600;">«Историю импорта»</a>.</span>'}
      </div>`;
    return;
  }

  const statusBadges = {
    adding: {class:'badge-info',label:'Добавление раздачи'},
    selecting: {class:'badge-info',label:'Проверка выбора'},
    checking: {class:'badge-info',label:'Проверка раздачи'},
    starting: {class:'badge-info',label:'Запуск загрузки'},
    retry_pending: {class:'badge-warn',label:'Ожидает повтора'},
    copying_stage: {class:'badge-info',label:'Копирование рабочих файлов'},
    resume_import: {class:'badge-info',label:'Продолжение импорта'},
    import_review: {class:'badge-warn',label:'Проверка назначений'},
    metadata: { class: 'badge-info', label: 'Получение метаданных' },
    queued_media: { class: 'badge-warn', label: 'Ожидание места в медиатеке' },
    waiting: { class: "badge-info", label: "⏳ Ожидание" },
    waiting_files: { class: "badge-warn", label: "🎯 Выбор файлов" },
    queued_space: { class: "badge-warn", label: "💾 Ждет свободного места" },
    staging: { class: "badge-info", label: "📂 Подготовка (Staging)" },
    importing: { class: "badge-info", label: "🚀 Импорт в медиатеку" },
    imported: { class: "badge-ok", label: "✅ Завершено" },
    error: { class: "badge-err", label: "❌ Ошибка" },
    needs_mux: { class: "badge-purple", label: "🎛️ Mux Studio (Выбор дорожек)" },
    muxing: { class: "badge-info", label: "⚙️ Идет склейка mkvmerge" },
    mux_review: { class: "badge-ok", label: "🔍 Проверка Result" }
  };

  const openDetails = new Set([...root.querySelectorAll('.job-note details[open]')].map(
    details => details.closest('.job-card').dataset.jobId
  ));
  root.innerHTML = filtered.map(job => {
    const badge = statusBadges[job.status] || { class: "badge", label: job.status };
    const title = escapeHtml(job.plex_title || job.title);
    const hashSnippet = escapeHtml((job.torrent_hash || "").slice(0, 8));

    return `
      <div class="job-card" data-job-id="${job.id}">
        <div class="job-header">
          <div>
            <div class="job-title">${title}</div>
            <div class="job-meta-row">
              <span class="badge ${badge.class}">${escapeHtml(badge.label)}</span>
              <span>Категория: ${escapeHtml(job.media_type || "")} · ${job.media_format === 'tv' ? 'Сериал' : 'Фильм'}</span>
              ${job.year ? `<span>Год: ${escapeHtml(job.year)}</span>` : ""}
              <span>Hash: <code>${hashSnippet}</code></span>
            </div>
          </div>

          <div class="job-actions">
            ${job.status === "needs_mux" || job.status === "mux_review" || job.status === "muxing"
              ? `<button class="btn btn-sm" onclick="openJobInMuxStudio(${job.id})">🎛️ Mux Studio</button>`
              : ""}
            ${['retry_pending','error'].includes(job.status) ? `<button class="btn btn-sm" onclick="jobAction(${job.id},'retry')">Повторить</button>` : ''}
            <button class="btn-secondary btn-sm" onclick="handleDeleteJob(${job.id})">Удалить</button>
          </div>
        </div>

        ${renderJobNote(job, openDetails.has(String(job.id)))}

        ${job.progress ? `<div class="job-progress">
          <span>Импорт файлов: ${job.progress.done_files} из ${job.progress.total_files}</span>
          <span>${formatSizeRu(job.progress.done_bytes)} из ${formatSizeRu(job.progress.total_bytes)}</span>
        </div>` : ''}
        ${job.status === 'import_review' ? `<button class="btn" onclick="openImportPlan(${job.id})">План импорта</button>` : ''}
        ${job.status === 'importing' ? `<button class="btn" onclick="jobAction(${job.id},'cancel-import')">Остановить после файла</button>` : ''}
        ${renderJobContextControls(job)}
      </div>
    `;
  }).join("");
}

function renderJobNote(job, expanded) {
  if (!job.error) return '';
  const failed = ['error', 'retry_pending'].includes(job.status);
  const missingPath = job.error.startsWith('[Errno 2] No such file or directory:');
  const missingSource =
    job.error.startsWith('Исходный файл импорта недоступен:') ||
    job.error.startsWith('Путь qBittorrent недоступен:');
  if (!failed || (!missingPath && !missingSource)) {
    return `<p class="job-note${failed ? ' job-note-error' : ''}">${escapeHtml(job.error)}</p>`;
  }
  return `<div class="job-note job-note-error">
    <strong>${missingSource ? 'Исходный файл недоступен' : 'Файл или папка недоступны'}</strong>
    <p>${missingSource ? 'Проверьте путь к файлу в qBittorrent, затем нажмите «Повторить».' : 'Проверьте доступность указанного пути, затем нажмите «Повторить».'}</p>
    <details${expanded ? ' open' : ''}><summary>Технические детали</summary><code>${escapeHtml(job.error)}</code></details>
  </div>`;
}

async function jobAction(id, action) {
  await apiRequest(`/api/jobs/${id}/${action}`, {method:'POST'});
  await fetchJobs();
}

async function openImportPlan(id) {
  const url = `/api/jobs/${id}/plan`;
  const plan = await apiRequest(url);
  const dlg = $('importPlan');
  dlg.innerHTML = `<h3>План импорта · до ${formatBytes(plan.required_bytes)}</h3>
    <table><thead><tr><th>Включить</th><th>Исходник</th><th>Сезон</th><th>Серия</th><th>Название</th><th>Назначение</th></tr></thead>
    <tbody>${plan.items.map(i => `<tr>
      <td><input type="checkbox" ${i.included ? 'checked' : ''}></td><td>${escapeHtml(i.source)}</td>
      <td><input type="number" min="0" value="${i.season ?? 1}" ${i.season === null ? 'disabled' : ''}></td>
      <td><input type="number" min="0" value="${i.episode ?? 1}" ${i.season === null ? 'disabled' : ''}></td>
      <td><input value="${escapeHtml(i.episode_title)}" placeholder="${i.season === null ? 'Название фильма' : 'Название серии'}"></td>
      <td>${escapeHtml(i.target)} ${i.exists ? ' • уже существует' : ''}</td></tr>`).join('')}</tbody></table>
    <p role="alert" id="planError"></p>
    <button class="btn" id="savePlan">Сохранить и пересчитать</button>
    <button class="btn btn-success" id="confirmPlan">Подтвердить импорт</button>
    <button class="btn" onclick="$('importPlan').close()">Закрыть</button>`;
  if (!dlg.open) dlg.showModal();
  dlg.oninput = () => { $('confirmPlan').disabled = true; };
  async function save(confirm) {
    const items = [...dlg.querySelectorAll('tbody tr')].map(row => {
      const [include, season, episode, title] = row.querySelectorAll('input');
      return {included:include.checked, season:Number(season.value), episode:Number(episode.value), episode_title:title.value};
    });
    await apiRequest(url, {method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({revision:plan.revision, items, confirm})});
    if (!confirm) return openImportPlan(id);
    dlg.close();
    await fetchJobs();
  }
  const showError = err => { $('planError').textContent = err.message; };
  $('savePlan').onclick = () => save(false).catch(showError);
  $('confirmPlan').onclick = () => save(true).catch(showError);
}

function renderJobContextControls(job) {
  if (job.status === "waiting_files") {
    const draft = State.fileDrafts[String(job.id)];
    const files = draft?.files || [];

    if (!files.length) {
      loadTorrentFilesForJob(job.id, job.torrent_hash);
      return `
        <div class="job-subbox">
          <div class="job-subbox-title">
            <span>Выбор файлов из раздачи</span>
            <button class="btn-secondary btn-sm" onclick="loadTorrentFilesForJob(${job.id}, '${escapeHtml(job.torrent_hash)}', true)">
              🔄 Обновить список
            </button>
          </div>
          <div style="font-size: 12px; color: var(--muted);">
            Ожидание загрузки метаданных от qBittorrent...
          </div>
        </div>`;
    }

    const rows = files.map(f => {
      const isChecked = draft.selectedIds?.includes(f.index);
      return `
        <div class="file-select-item">
          <input type="checkbox" class="job-file-chk" data-job-id="${job.id}" data-file-idx="${f.index}" ${isChecked ? "checked" : ""}>
          <div class="file-info-col">
            <div class="file-name-text">${escapeHtml(f.name)}</div>
            <div class="file-details-text">${f.size_text || formatBytes(f.size)} &bull; Прогресс: ${f.progress}%</div>
          </div>
        </div>
      `;
    }).join("");

    return `
      <div class="job-subbox">
        <div class="job-subbox-title">
          <span>Выбор файлов для загрузки (найдено ${files.length})</span>
          <div style="display: flex; gap: 6px;">
            <button class="btn-secondary btn-sm" onclick="toggleAllJobFiles(${job.id}, true)">Выбрать все</button>
            <button class="btn-secondary btn-sm" onclick="toggleAllJobFiles(${job.id}, false)">Снять все</button>
          </div>
        </div>
        <div style="max-height: 260px; overflow-y: auto; padding-right: 4px; margin-bottom: 12px;">
          ${rows}
        </div>
        <div style="display: flex; justify-content: flex-end; gap: 8px;">
          <button class="btn btn-success btn-sm" onclick="submitSelectedFilesForJob(${job.id})">
            💾 Скачать выбранные файлы
          </button>
        </div>
      </div>
    `;
  }

  if (job.status === "mux_review") {
    return `
      <div class="job-subbox">
        <div class="job-subbox-title">
          <span>Релиз собран в папку Result</span>
          <button class="btn btn-success btn-sm" onclick="confirmMuxImport(${job.id})">
            ✅ Подтвердить и перенести в медиатеку
          </button>
        </div>
        <div style="font-family: monospace; font-size: 11px; color: var(--muted); word-break: break-all;">
          ${escapeHtml(job.mux_result_path || "")}
        </div>
      </div>
    `;
  }

  return "";
}

async function loadTorrentFilesForJob(jobId, torrentHash, notify = false) {
  if (!torrentHash) return;
  try {
    const data = await apiRequest(`/api/torrents/${torrentHash}/files`, {}, !notify);
    if (data.status === "ok" && data.files && data.files.length) {
      const existing = State.fileDrafts[String(jobId)];
      State.fileDrafts[String(jobId)] = {
        files: data.files,
        selectedIds: existing ? existing.selectedIds : data.files.map(f => f.index)
      };
      renderJobs();
      if (notify) Toast.success("Файлы получены");
    }
  } catch (err) {}
}

function toggleAllJobFiles(jobId, select) {
  const draft = State.fileDrafts[String(jobId)];
  if (draft && draft.files) {
    draft.selectedIds = select ? draft.files.map(f => f.index) : [];
    renderJobs();
  }
}

async function submitSelectedFilesForJob(jobId) {
  const draft = State.fileDrafts[String(jobId)];
  const selected = draft?.selectedIds || [];
  if (!selected.length) {
    Toast.warn("Отметьте хотя бы один файл для скачивания");
    return;
  }

  const formData = new FormData();
  formData.append("selected_file_ids_json", JSON.stringify(selected));

  await apiRequest(`/api/jobs/${jobId}/select-files`, { method: "POST", body: formData });
  Toast.success("Выбор сохранён. Загрузка начнётся после проверки места.");
  delete State.fileDrafts[String(jobId)];
  fetchJobs();
}

async function deleteJob(jobId) {
  return handleDeleteJob(jobId);
}
window.deleteJob = deleteJob;

async function handleDeleteJob(jobId) {
  const ok = await Modal.confirm({
    title: "Удаление задачи импорта",
    message: "Вы действительно хотите удалить задачу автоимпорта?",
    confirmText: "Удалить задачу",
    cancelText: "Отмена",
    danger: true,
  });
  if (!ok) return;

  await apiRequest(`/api/jobs/${jobId}`, { method: "DELETE" });
  Toast.success("Задача удалена");
  fetchJobs();
}
window.handleDeleteJob = handleDeleteJob;

/* ==========================================================================
   TAB 3: MUX STUDIO (INTERACTIVE TRACKS, SUBTITLES & REORDERING)
   ========================================================================== */
