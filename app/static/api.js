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

const sizeUnitsRu = {B:'Б', KB:'КБ', MB:'МБ', GB:'ГБ', TB:'ТБ', PB:'ПБ'};

function formatSizeRu(bytes) {
  const [value, unit] = formatBytes(bytes).split(' ');
  return `${Number(value).toLocaleString('ru-RU', {maximumFractionDigits: 2})}\u00a0${sizeUnitsRu[unit]}`;
}

/* ==========================================================================
   TAB ROUTING & SWITCHING
   ========================================================================== */
function switchTab(tabId) {
  State.currentTab = tabId;
  window.location.hash = tabId;
  const mobileNav = $('mobileNavSelect');
  if (mobileNav) mobileNav.value = tabId;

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

function updateMobileNavCount(optionId, label, count) {
  const option = $(optionId);
  if (option) option.textContent = `${label} · ${count}`;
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

function onMediaTypeChange(layout) {
  const type = $("mediaType").value;
  const flexible = type === 'anime' || type === 'cartoon';
  $('formatRow').hidden = !flexible;
  $('mediaFormat').value = flexible ? (layout || (type === 'anime' ? 'tv' : 'movie')) : type;
  $('episodeFields').style.display = $('mediaFormat').value === 'tv' ? 'block' : 'none';
}

document.addEventListener('input', event => {
  if (event.target.closest('#episodeFields')) State.episodeEdited = true;
  const bit = {season:1, episode:2, startEpisode:4}[event.target.id];
  if (bit) State.numberLocks = (State.numberLocks || 0) | bit;
  if (event.target.id === 'plexTitle') State.plexEdited = true;
  if (event.target.id === 'magnetInput' && State.analysisSource && State.analysisSource !== event.target.value.trim()) {
    invalidateRelease();
  }
});

function invalidateRelease() {
  State.analysisId++;
  restoreAnalyzeButton();
  State.analysisSource = null;
  State.analysisQuery = '';
  State.selectedTmdbItem = null;
  State.tmdbSnapshot = null;
  State.lastTmdbWarning = '';
  State.episodeEdited = State.plexEdited = State.formatLocked = false;
  State.numberLocks = 0;
  State.currentRecommendation = null;
  $('mediaTypeRecBadge').style.display = 'none';
  $('recognitionSummary').hidden = true;
  for (const key of ['titleFromTmdb','plexTitle','episodeTitle','manualQuery']) $(key).value = '';
  for (const key of ['season','episode','startEpisode']) $(key).value = '1';
  $('seasonPack').checked = $('reviewRequired').checked = false;
  resetYear();
  renderTmdbResults([]);
}

function onFormatChange() {
  State.formatLocked = true;
  onMediaTypeUserChange($('mediaFormat').value);
}

function validateYear(input) {
  const text = input.value.trim();
  const max = new Date().getFullYear() + 2;
  const valid = !text || (/^[0-9]{4}$/.test(text) && Number(text) >= 1888 && Number(text) <= max);
  input.setCustomValidity(valid ? '' : `Укажите год от 1888 до ${max} или оставьте поле пустым`);
  return valid;
}

function editYear() {
  State.yearSource = 'manual';
  validateYear($('year'));
  updateYearHint();
}

function updateYearHint() {
  const labels = {manual:'Введено вручную', tmdb:'TMDB', release:'Название раздачи',
    history:'Из истории импорта', file:'Основной файл', query:'Поисковый запрос', guessit:'GuessIt'};
  const dates = State.dates || {};
  const hints = [labels[State.yearSource]];
  if (dates.season_year) hints.push(`Сезон: ${dates.season_year}`);
  if (dates.edition_year) hints.push(`Переиздание: ${dates.edition_year}`);
  if (dates.season_year && !$('year').value) hints.push('Уточните год премьеры сериала');
  if (dates.year_confidence === 'low' && $('year').value && State.yearSource !== 'manual') hints.push('Проверьте год');
  const hint = $('yearHint');
  hint.textContent = hints.filter(Boolean).join(' · ');
  hint.hidden = !hint.textContent;
}

function resetYear() {
  State.yearSource = '';
  State.dates = {};
  $('year').value = '';
  validateYear($('year'));
  updateYearHint();
}

function showRecognition(data, selection = null) {
  const summary = $('recognitionSummary');
  const confidence = {high:'высокая', medium:'средняя', low:'низкая'};
  const level = confidence[data.confidence];
  summary.hidden = !level && !selection;
  if (summary.hidden) return;
  const format = (selection?.media_type || data.media_format) === 'tv' ? 'Сериал' : 'Фильм';
  $('recognitionTitle').textContent = selection?.title ? `${selection.title} · ${format}` : format;
  const badge = $('recognitionConfidence');
  badge.textContent = selection ? 'Выбрано в TMDB' : `Уверенность: ${level}`;
  badge.dataset.level = selection ? 'selected' : data.confidence;
  summary.classList.toggle('has-warning', Boolean(data.conflict));
  $('recognitionWarning').hidden = !data.conflict;
  const reason = data.recommendation_reason || '';
  $('recognitionReason').textContent = reason;
  $('recognitionDetails').hidden = !reason;
  $('recognitionDetails').open = false;
  if (data.conflict && !selection) $('reviewRequired').checked = true;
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
  resetYear();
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
  State.formatLocked = false;
  State.episodeEdited = false;
  State.numberLocks = 0;
  State.plexEdited = false;
  State.analysisSource = null;
  State.analysisQuery = '';
  $('mediaType').value = 'movie';
  $('recognitionSummary').hidden = true;
  onMediaTypeChange();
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
  let manualQuery = $("manualQuery").value.trim();
  const mediaType = $("mediaType").value;
  const source = (mode === 'file' ? file : magnet) || manualQuery;
  if (State.analysisSource && State.analysisSource !== source) {
    invalidateRelease();
    if (mode === 'file' ? file : magnet) manualQuery = '';
    $('manualQuery').value = manualQuery;
  }
  State.analysisSource = source;
  if (State.analysisQuery !== manualQuery) {
    State.selectedTmdbItem = null;
    State.dates = {};
    if (State.yearSource !== 'manual') resetYear();
    $('titleFromTmdb').value = '';
    if (!State.plexEdited) $('plexTitle').value = '';
    renderTmdbResults([]);
  }
  State.analysisQuery = manualQuery;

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
    if (State.formatLocked) formData.append('media_format', $('mediaFormat').value);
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
          State.currentRecommendation = { ...recInfo, reason, format:data.media_format };

          const badge = $("mediaTypeRecBadge");
          if (badge) {
            badge.textContent = `Применить: ${recInfo.label}`;
            badge.title = "Нажмите, чтобы применить рекомендацию";
            badge.style.display = "inline-flex";
          }

          // Automatically select in dropdown if user hasn't explicitly locked it
          if (!State.mediaTypeLocked) {
            $("mediaType").value = recInfo.value;
          }
          onMediaTypeChange(data.media_format);
        }
      }

      const fallbackTitle = data.cleaned_query || data.raw_name || "";
      if (fallbackTitle) {
        if (!$("plexTitle").value) $("plexTitle").value = fallbackTitle;
        if (!$("titleFromTmdb").value) $("titleFromTmdb").value = fallbackTitle;
      }

      showRecognition(data);
      if (!State.selectedTmdbItem) {
        State.dates = {tmdb_id:data.tmdb_id, season_year:data.season_year,
          edition_year:data.edition_year, year_confidence:data.year_confidence};
        if (State.yearSource !== 'manual') {
          $('year').value = data.year || '';
          State.yearSource = data.year_source || '';
        }
        updateYearHint();
      }
      if (data.season_info && !State.episodeEdited) {
        $("season").value = data.season_info.season ?? 1;
        $("seasonPack").checked = Boolean(data.season_info.season_pack);
        $("episode").value = data.season_info.episode ?? 1;
        $("startEpisode").value = data.season_info.start_episode ?? 1;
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
            <span>${escapeHtml(year)} · ${item.media_type === 'tv' ? 'Сериал' : 'Фильм'}</span>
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
  if (['movie', 'tv'].includes(item.media_type)) {
    if (!State.mediaTypeLocked) {
      const animation = item.japanese ? 'anime' : 'cartoon';
      const suggested = State.currentRecommendation?.value;
      const library = ['anime', 'cartoon'].includes(suggested) ? suggested : item.media_type;
      $('mediaType').value = item.animation ? animation : library;
    }
    onMediaTypeChange(State.formatLocked ? $('mediaFormat').value : item.media_type);
    const hasAnalysis = !$('recognitionSummary').hidden;
    showRecognition({
      conflict: hasAnalysis && !$('recognitionWarning').hidden,
      recommendation_reason: hasAnalysis ? $('recognitionReason').textContent : '',
    }, item);
  }
  $("titleFromTmdb").value = item.title || "";
  if (!State.plexEdited) $("plexTitle").value = item.title || "";
  State.dates = {...State.dates, tmdb_id:item.id, year_confidence:'high'};
  if (State.yearSource !== 'manual') {
    $('year').value = item.year || '';
    State.yearSource = 'tmdb';
  }
  updateYearHint();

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
  if (State.analysisSource && (State.analysisSource !== (mode === 'file' ? file : magnet) ||
      State.analysisQuery !== $('manualQuery').value.trim())) {
    Toast.warn('Источник или запрос изменился. Повторите анализ.');
    return;
  }
  if (State.selectedTmdbItem && State.selectedTmdbItem.media_type !== $('mediaFormat').value) {
    Toast.warn('Формат не совпадает с выбранной карточкой TMDB. Проверьте выбор.');
    return;
  }
  const plexTitle = $("plexTitle").value.trim() || title;

  if (!title && !plexTitle) {
    Toast.error("Укажите название релиза или выберите карточку TMDB");
    return;
  }

  const endpoint = selective ? "/api/add-selective" : "/api/add";
  if (!validateYear($('year'))) return $('year').reportValidity();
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
    formData.append('media_format', $('mediaFormat').value);
    formData.append('auto_recognize', !State.mediaTypeLocked && !State.selectedTmdbItem && !State.episodeEdited);
    formData.append("title", title);
    formData.append("plex_title", plexTitle);
    formData.append("year", $("year").value.trim());
    formData.append('year_source', State.yearSource || '');
    formData.append('tmdb_id', State.dates?.tmdb_id || 0);
    formData.append('season_year', State.dates?.season_year || '');
    formData.append('edition_year', State.dates?.edition_year || '');
    formData.append("season", $("season").value || '1');
    formData.append('number_locks', State.numberLocks || 0);
    formData.append('episode', $('episode').value || '1');
    formData.append('start_episode', $('startEpisode').value || '1');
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
