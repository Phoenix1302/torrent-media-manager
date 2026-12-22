async function apiRequest(url, options = {}, silent = false) {
  try {
    const res = await fetch(url, options);
    const contentType = res.headers.get("content-type");
    let data;

    if (contentType && contentType.includes("application/json")) {
      data = await res.json();
    } else {
      data = { status: res.ok ? "ok" : "error", message: await res.text() };
    }

    if (!res.ok || data.status === "error" || data.status === "added_but_job_not_created") {
      throw new Error(data.message || data.detail?.[0]?.msg || `HTTP ${res.status}`);
    }
    return data;
  } catch (err) {
    if (!silent) {
      Toast.error(err.message);
    }
    throw err;
  }
}

function escapeHtml(str) {
  if (str === null || str === undefined) return "";
  return String(str)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#039;");
}

function formatBytes(bytes) {
  const n = Number(bytes || 0);
  if (n <= 0) return "0 B";
  const units = ["B", "KB", "MB", "GB", "TB", "PB"];
  const i = Math.floor(Math.log(n) / Math.log(1024));
  return `${(n / Math.pow(1024, i)).toFixed(2)} ${units[i]}`;
}

/* ==========================================================================
   TAB ROUTING & SWITCHING
   ========================================================================== */
function switchTab(tabId) {
  State.currentTab = tabId;
  window.location.hash = tabId;

  document.querySelectorAll(".nav-tab-btn").forEach(btn => {
    btn.classList.toggle("active", btn.dataset.tab === tabId);
  });

  document.querySelectorAll(".tab-panel").forEach(panel => {
    panel.classList.toggle("active", panel.id === tabId);
  });

  if (tabId === "tab-jobs") fetchJobs();
  if (tabId === "tab-torrents") fetchTorrents();
  if (tabId === "tab-history") fetchHistory();
  if (tabId === "tab-mux") updateMuxJobsList();
}

/* ==========================================================================
   MODE SWITCHER: MAGNET vs .TORRENT FILE
   ========================================================================== */
function setAddMode(mode) {
  State.addMode = mode;
  $("btnModeMagnet").classList.toggle("active", mode === "magnet");
  $("btnModeFile").classList.toggle("active", mode === "file");

  $("paneMagnet").style.display = mode === "magnet" ? "block" : "none";
  $("paneFile").style.display = mode === "file" ? "block" : "none";
}

async function pasteFromClipboard() {
  try {
    const text = await navigator.clipboard.readText();
    if (text && text.trim().startsWith("magnet:")) {
      $("magnetInput").value = text.trim();
      Toast.success("Magnet-ссылка вставлена");
      handleAnalyze();
    } else if (text) {
      $("magnetInput").value = text.trim();
      Toast.info("Текст вставлен");
    }
  } catch (err) {
    Toast.warn("Разрешите доступ к буферу обмена или вставьте вручную (Ctrl+V)");
  }
}

function setupDropzone() {
  const dropzone = $("torrentDropzone");
  const fileInput = $("torrentFileInput");
  const titleEl = $("dropzoneTitle");

  ["dragenter", "dragover"].forEach(name => {
    dropzone.addEventListener(name, (e) => {
      e.preventDefault();
      e.stopPropagation();
      dropzone.classList.add("dragover");
      if (titleEl) titleEl.textContent = "Отпустите .torrent файл для анализа";
    });
  });

  ["dragleave", "drop"].forEach(name => {
    dropzone.addEventListener(name, (e) => {
      e.preventDefault();
      e.stopPropagation();
      dropzone.classList.remove("dragover");
      if (titleEl) titleEl.textContent = "Перетащите .torrent файл сюда";
    });
  });

  dropzone.addEventListener("drop", (e) => {
    const files = e.dataTransfer.files;
    if (files && files.length) {
      handleTorrentFileSelected(files[0]);
    }
  });

  fileInput.addEventListener("change", (e) => {
    if (e.target.files && e.target.files.length) {
      handleTorrentFileSelected(e.target.files[0]);
    }
  });
}

function handleTorrentFileSelected(file) {
  if (!file.name.toLowerCase().endsWith(".torrent")) {
    Toast.error("Пожалуйста, выберите файл с расширением .torrent");
    return;
  }

  State.selectedTorrentFile = file;
  $("selectedTorrentName").textContent = file.name;
  $("selectedTorrentSize").textContent = formatBytes(file.size);
  $("selectedTorrentHashBadge").textContent = "Анализ...";
  $("selectedTorrentCard").classList.add("show");

  Toast.success(`Файл ${file.name} выбран`);
  handleAnalyze();
}

function clearSelectedTorrentFile() {
  State.selectedTorrentFile = null;
  $("torrentFileInput").value = "";
  $("selectedTorrentCard").classList.remove("show");
  Toast.info(".torrent файл удален из формы");
}

function onMediaTypeChange() {
  const type = $("mediaType").value;
  const isEpisodic = (type === "tv" || type === "anime");
  $("episodeFields").style.display = isEpisodic ? "block" : "none";
}

function resetAddForm() {
  State.analysisId++;
  State.tmdbSnapshot = null;
  State.tmdbResults = [];
  State.lastTmdbWarning = '';
  restoreAnalyzeButton();
  $('reviewRequired').checked = false;
  $('seasonPack').checked = false;
  $("magnetInput").value = "";
  clearSelectedTorrentFile();
  $("manualQuery").value = "";
  $("plexTitle").value = "";
  $("titleFromTmdb").value = "";
  $("year").value = "";
  $("season").value = "1";
  $("episode").value = "1";
  $("startEpisode").value = "1";
  $("episodeTitle").value = "";
  $("postersGrid").innerHTML = `
    <div style="grid-column: 1/-1; text-align: center; color: var(--muted); padding: 40px 20px;">
      Вставьте magnet-ссылку, перетащите .torrent файл или введите название фильма для поиска метаданных.
    </div>`;
  $("tmdbCountBadge").textContent = "0 результатов";
  State.selectedTmdbItem = null;
  State.mediaTypeLocked = false;
  State.currentRecommendation = null;
  updateMediaTypeLockUi();
  const badge = $("mediaTypeRecBadge");
  if (badge) {
    badge.style.display = "none";
    badge.textContent = "";
  }
  Toast.info("Форма сброшена");
}

/* ==========================================================================
   ANALYZE & TMDB METADATA SEARCH
   ========================================================================== */
function restoreAnalyzeButton() {
  const btn = $('btnAnalyze');
  btn.disabled = false;
  if (btn.dataset.label) btn.innerHTML = btn.dataset.label;
}

async function handleAnalyze() {
  const mode = State.addMode;
  const magnet = $("magnetInput").value.trim();
  const file = State.selectedTorrentFile;
  const manualQuery = $("manualQuery").value.trim();
  const mediaType = $("mediaType").value;

  if (mode === "magnet" && !magnet && !manualQuery) {
    Toast.warn("Введите magnet-ссылку или название для поиска");
    return;
  }
  if (mode === "file" && !file && !manualQuery) {
    Toast.warn("Загрузите .torrent файл или введите название для поиска");
    return;
  }

  const btn = $("btnAnalyze");
  const requestId = ++State.analysisId;
  btn.dataset.label ||= btn.innerHTML;
  btn.disabled = true;
  btn.innerHTML = `<span>⏳ Поиск метаданных...</span>`;

  try {
    const formData = new FormData();
    formData.append("media_type", mediaType);
    formData.append("manual_query", manualQuery);

    if (mode === "file" && file) {
      formData.append("torrent_file", file);
    } else if (mode === 'magnet' && magnet) {
      formData.append("magnet", magnet);
    }

    formData.append("auto_type", !State.mediaTypeLocked);
    const data = await apiRequest("/api/analyze", { method: "POST", body: formData });
    if (requestId !== State.analysisId || mode !== State.addMode ||
        manualQuery !== $('manualQuery').value.trim() ||
        (mode === 'file' ? file !== State.selectedTorrentFile : magnet !== $('magnetInput').value.trim())) return;
    if (data.status === "ok") {
      if (State.mediaTypeLocked && data.media_type !== $('mediaType').value) {
        Toast.warn('Категория изменилась. Выполните поиск ещё раз.');
        return;
      }
      const queryKey = JSON.stringify([data.query, data.raw_name, data.tmdb_type]);
      const previous = State.tmdbSnapshot;
      State.lastTmdbWarning = data.tmdb_warning || "";
      if (data.tmdb_state === 'unavailable' && previous?.key === queryKey) {
        renderTmdbResults(previous.items);
        $('tmdbCountBadge').textContent = `Устарело · ${previous.time}`;
      } else {
        renderTmdbResults(data.results || []);
        State.tmdbSnapshot = data.tmdb_state === 'ok' ? {
          key: queryKey, items: State.tmdbResults, time: new Date().toLocaleString()
        } : null;
      }

      if (data.info_hash && mode === "file") {
        $("selectedTorrentHashBadge").textContent = `Hash: ${data.info_hash.slice(0, 8)}...`;
      }

      // Handle recommended media type & auto-select
      const recRaw = data.recommended_media_type;
      if (recRaw) {
        const map = {
          films: { value: "movie", label: "Фильм" },
          movie: { value: "movie", label: "Фильм" },
          serials: { value: "tv", label: "Сериал" },
          tv: { value: "tv", label: "Сериал" },
          anime: { value: "anime", label: "Аниме" },
          mults: { value: "cartoon", label: "Мультфильм" },
          cartoon: { value: "cartoon", label: "Мультфильм" }
        };
        const recInfo = map[String(recRaw).toLowerCase()];
        if (recInfo) {
          const reason = data.recommendation_reason || (
            recInfo.value === "anime" ? "найдены теги релиза" :
            recInfo.value === "tv" ? "определены сезоны/эпизоды" :
            recInfo.value === "cartoon" ? "найдены теги анимации" :
            "полнометражный релиз"
          );
          State.currentRecommendation = { ...recInfo, reason };

          const badge = $("mediaTypeRecBadge");
          if (badge) {
            badge.innerHTML = `💡 Рекомендовано: ${recInfo.label} <span class="rec-reason">(${escapeHtml(reason)})</span>`;
            badge.title = "Нажмите, чтобы применить рекомендацию";
            badge.style.display = "inline-flex";
          }

          // Automatically select in dropdown if user hasn't explicitly locked it
          if (!State.mediaTypeLocked) {
            $("mediaType").value = recInfo.value;
            onMediaTypeChange();
          }
        }
      }

      const fallbackTitle = data.cleaned_query || data.raw_name || "";
      if (fallbackTitle) {
        if (!$("plexTitle").value) $("plexTitle").value = fallbackTitle;
        if (!$("titleFromTmdb").value) $("titleFromTmdb").value = fallbackTitle;
      }

      if (data.season_info) {
        if (data.season_info.season != null) $("season").value = data.season_info.season;
        $("seasonPack").checked = Boolean(data.season_info.season_pack);
        if (data.season_info.episode) $("episode").value = data.season_info.episode;
        if (data.season_info.start_episode) $("startEpisode").value = data.season_info.start_episode;
      }

      if (data.tmdb_warning) {
        Toast.warn(data.tmdb_warning);
      } else {
        Toast.success("Анализ завершен");
      }
    }
  } catch (err) {
    // apiRequest already toasted
  } finally {
    if (requestId === State.analysisId) restoreAnalyzeButton();
  }
}

function renderTmdbResults(items) {
  State.tmdbResults = items;
  const grid = $("postersGrid");
  $("tmdbCountBadge").textContent = `${items.length} результатов`;

  if (!items || !items.length) {
    const warningHtml = State.lastTmdbWarning ? `<div style="color: var(--warning); margin-bottom: 8px;">⚠️ ${escapeHtml(State.lastTmdbWarning)}</div>` : "";
    grid.innerHTML = `
      <div style="grid-column: 1/-1; text-align: center; color: var(--muted); padding: 40px 20px;">
        ${warningHtml}
        <div>Название релиза можно ввести вручную.</div>
      </div>`;
    return;
  }

  grid.innerHTML = items.map((item, idx) => {
    const rating = item.vote_average ? Number(item.vote_average).toFixed(1) : "—";
    const year = item.year || "—";
    const title = escapeHtml(item.title || "Без названия");

    return `
      <div class="poster-card" data-index="${idx}" onclick="selectTmdbCard(${idx})">
        <div class="poster-media">
          ${item.poster_url
            ? `<img class="poster-img" src="${escapeHtml(item.poster_url)}" alt="${title}" loading="lazy">`
            : `<div class="poster-placeholder">${title}</div>`}
        </div>
        <div class="poster-body">
          <div class="poster-title" title="${title}">${title}</div>
          <div class="poster-meta">
            <span>${escapeHtml(year)}</span>
            <span class="poster-rating">★ ${rating}</span>
          </div>
        </div>
      </div>
    `;
  }).join("");
}

function selectTmdbCard(index) {
  const item = State.tmdbResults[index];
  if (!item) return;

  document.querySelectorAll(".poster-card").forEach((card, idx) => {
    card.classList.toggle("selected", idx === index);
  });

  State.selectedTmdbItem = item;
  $("titleFromTmdb").value = item.title || "";
  $("plexTitle").value = item.title || "";
  $("year").value = item.year || "";

  Toast.info(`Выбрано: ${item.title}`);
}

/* ==========================================================================
   ADD TORRENT (FULL OR SELECTIVE)
   ========================================================================== */
async function handleAddTorrent(selective = false) {
  const mode = State.addMode;
  const magnet = $("magnetInput").value.trim();
  const file = State.selectedTorrentFile;

  if (mode === "magnet" && !magnet) {
    Toast.error("Введите magnet-ссылку");
    return;
  }
  if (mode === "file" && !file) {
    Toast.error("Загрузите .torrent файл");
    return;
  }

  const title = $("titleFromTmdb").value.trim() || $("plexTitle").value.trim();
  const plexTitle = $("plexTitle").value.trim() || title;

  if (!title && !plexTitle) {
    Toast.error("Укажите название релиза или выберите карточку TMDB");
    return;
  }

  const endpoint = selective ? "/api/add-selective" : "/api/add";
  const btn = selective ? $("btnAddSelective") : $("btnAddFull");
  const origText = btn.innerHTML;
  btn.disabled = true;
  btn.innerHTML = `<span>⏳ Отправка...</span>`;

  try {
    const formData = new FormData();
    if (mode === "file" && file) {
      formData.append("torrent_file", file);
    } else {
      formData.append("magnet", magnet);
    }

    formData.append("media_type", $("mediaType").value);
    formData.append("title", title);
    formData.append("plex_title", plexTitle);
    formData.append("year", $("year").value.trim());
    formData.append("season", $("season").value || '1');
    formData.append("episode", Number($("episode").value) || 1);
    formData.append("start_episode", Number($("startEpisode").value) || 1);
    formData.append("episode_title", $("episodeTitle").value.trim());
    formData.append("season_pack", $("seasonPack").checked);
    formData.append('review_required', $('reviewRequired').checked);

    await apiRequest(endpoint, { method: "POST", body: formData });
    Toast.success(selective
      ? "Раздача добавлена. Дождитесь списка файлов."
      : "Релиз успешно добавлен в qBittorrent и очередь автоимпорта!");

    resetAddForm();
    switchTab("tab-jobs");
  } catch (err) {
    // Toast already handled
  } finally {
    btn.disabled = false;
    btn.innerHTML = origText;
  }
}

/* ==========================================================================
   JOBS MANAGEMENT (TAB 2)
   ========================================================================== */
